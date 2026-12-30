"""Status-site perf guards: tail cache, quiet SSE ticks, gzip + 304s."""

from __future__ import annotations

import gzip
import http.client
import json
import os
import threading

import pytest

from status_site import jsonl_tail
from status_site._sse import SectionBroadcaster, stable_form
from status_site.chat_status import read_status_rows
from status_site.server import Config, make_server, read_chat


@pytest.fixture(autouse=True)
def _fresh_cache():
    jsonl_tail.clear()
    yield
    jsonl_tail.clear()


def _rows(n, start=0):
    return "".join(json.dumps({"i": i}) + "\n" for i in range(start, start + n))


# ─── jsonl_tail ──────────────────────────────────────────────────────


def test_tail_rows_appends_parse_only_new_bytes(tmp_path, monkeypatch):
    p = tmp_path / "log.jsonl"
    p.write_text(_rows(3))
    assert [r["i"] for r in jsonl_tail.tail_rows(p)] == [0, 1, 2]

    parsed = []
    real = jsonl_tail._parse
    monkeypatch.setattr(jsonl_tail, "_parse", lambda b: parsed.append(b) or real(b))
    assert len(jsonl_tail.tail_rows(p)) == 3  # unchanged: no read at all
    assert parsed == []
    with open(p, "a") as f:
        f.write(_rows(2, 3))
    assert [r["i"] for r in jsonl_tail.tail_rows(p)] == [0, 1, 2, 3, 4]
    assert parsed == [_rows(2, 3).encode()]


def test_tail_rows_waits_for_partial_line(tmp_path):
    p = tmp_path / "log.jsonl"
    p.write_text(_rows(1) + '{"i": 1')
    assert [r["i"] for r in jsonl_tail.tail_rows(p)] == [0]
    with open(p, "a") as f:
        f.write("}\n")
    assert [r["i"] for r in jsonl_tail.tail_rows(p)] == [0, 1]


def test_tail_rows_rereads_replaced_file(tmp_path):
    p = tmp_path / "log.jsonl"
    p.write_text(_rows(5))
    assert len(jsonl_tail.tail_rows(p)) == 5
    tmp = tmp_path / "log.tmp"
    tmp.write_text(_rows(2, 100))
    os.replace(tmp, p)  # rewind / compaction: new inode
    assert [r["i"] for r in jsonl_tail.tail_rows(p)] == [100, 101]


def test_tail_rows_keep_reads_only_the_tail(tmp_path, monkeypatch):
    monkeypatch.setattr(jsonl_tail, "INITIAL_TAIL_BYTES", 64)
    p = tmp_path / "log.jsonl"
    p.write_text(_rows(500))
    got = jsonl_tail.tail_rows(p, keep=20)
    assert [r["i"] for r in got] == list(range(480, 500))
    # A caller wanting everything isn't served the short cached tail.
    assert len(jsonl_tail.tail_rows(p)) == 500


def test_tail_rows_missing_file(tmp_path):
    assert jsonl_tail.tail_rows(tmp_path / "nope.jsonl") == []


def test_read_status_rows_follows_appends(tmp_path):
    p = tmp_path / ".chat-status.jsonl"
    p.write_text(json.dumps({"turn_id": "a", "kind": "turn_start"}) + "\n")
    assert len(read_status_rows(tmp_path)) == 1
    with open(p, "a") as f:
        f.write("junk\n" + json.dumps({"turn_id": "a", "kind": "turn_end"}) + "\n")
    assert [r["kind"] for r in read_status_rows(tmp_path)] == ["turn_start", "turn_end"]


def _cfg(tmp_path):
    status = tmp_path / "status"
    (status / "threads").mkdir(parents=True)
    (status / "index.md").write_text("# Overview\n")
    (status / "pages.json").write_text(json.dumps([{"slug": f"p{i}", "title": "Page " * 20} for i in range(30)]))
    return Config(
        status_dir=status,
        surface_dir=tmp_path / "surface",
        upload_dir=tmp_path / "uploads",
        key="k",
        port=0,
        host="127.0.0.1",
        upload_dir_alias="/x/status-uploads",
    )


def test_read_chat_never_mutates_the_cache(tmp_path):
    cfg = _cfg(tmp_path)
    cfg.chat_log.write_text(
        json.dumps({
            "from": "alice", "at": "2026-12-21T10:00:00-05:00", "text": "pic",
            "attachments": [{"name": "a.png", "path": "/x/chat/2026-12-21/a.png"}],
        }) + "\n"
    )
    first = read_chat(cfg)
    first[0]["text"] = "changed"
    first[0]["attachments"][0]["url"] = "bogus"
    again = read_chat(cfg)
    assert again[0]["text"] == "pic"
    assert again[0]["attachments"][0]["url"] == "/chat-upload/2026-12-21/a.png"


# ─── SSE: wall-clock noise doesn't re-broadcast ──────────────────────


def test_stable_form_masks_ages_and_render_stamps():
    a = {"markdown": "x\n*last_rendered: 2026-12-21T21:59:31-05:00 · source: s*",
         "rows": [{"age_seconds": 1.5, "title": "t"}]}
    b = {"markdown": "x\n*last_rendered: 2026-12-21T21:59:33-05:00 · source: s*",
         "rows": [{"age_seconds": 3.9, "title": "t"}]}
    assert stable_form(a) == stable_form(b)
    assert stable_form(a) != stable_form({**b, "rows": [{"age_seconds": 1, "title": "u"}]})


def test_tick_holds_volatile_only_changes_until_refresh_floor():
    now = [1000.0]
    state = {"age": 0.0, "title": "t"}

    def render():
        return {"rows": [{"age_seconds": state["age"], "title": state["title"]}]}

    b = SectionBroadcaster({"s": render}, clock=lambda: now[0], volatile_refresh_seconds=60)
    b.snapshot()
    b._sent_at["s"] = now[0]
    for _ in range(10):  # ages tick, nothing happened
        now[0] += 2
        state["age"] += 2
        assert b.tick() == []
    state["title"] = "u"  # a real change goes out at once
    now[0] += 2
    assert [e["data"]["rows"][0]["title"] for e in b.tick()] == ["u"]
    now[0] += 2
    state["age"] += 2
    assert b.tick() == []
    now[0] += 61  # floor passed: refresh the ages once
    state["age"] += 61
    assert len(b.tick()) == 1
    assert b.tick() == []


# ─── HTTP: gzip + ETag revalidation ──────────────────────────────────


@pytest.fixture
def site(tmp_path):
    cfg = _cfg(tmp_path)
    cfg.chat_log.write_text(
        "".join(
            json.dumps({"from": "alice", "at": f"2026-12-21T10:{i:02d}:00-05:00", "text": "hi " * 40}) + "\n"
            for i in range(30)
        )
    )
    srv = make_server(cfg)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield cfg, srv.server_address[1]
    srv.shutdown()
    srv.server_close()


def _get(port, path, headers=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    c.request("GET", path, headers=headers or {})
    r = c.getresponse()
    body = r.read()
    c.close()
    return r.status, {k.lower(): v for k, v in r.getheaders()}, body


@pytest.mark.parametrize("path", ["/api/chat?k=k", "/", "/pages.json?k=k"])
def test_gzip_and_304(site, path):
    _cfg_, port = site
    status, h, plain = _get(port, path)
    assert status == 200 and "content-encoding" not in h
    etag = h["etag"]
    assert h["cache-control"] == "no-cache"

    status, hz, body = _get(port, path, {"Accept-Encoding": "gzip, deflate"})
    assert status == 200 and hz["content-encoding"] == "gzip"
    assert gzip.decompress(body) == plain
    assert len(body) < len(plain)

    status, h3, body = _get(port, path, {"If-None-Match": etag})
    assert status == 304 and body == b"" and h3["etag"] == etag


def test_chat_etag_changes_when_chat_does(site):
    cfg, port = site
    _, h, _ = _get(port, "/api/chat?k=k")
    with open(cfg.chat_log, "a") as f:
        f.write(json.dumps({"from": "jason", "at": "2026-12-21T11:00:00-05:00", "text": "new"}) + "\n")
    status, h2, body = _get(port, "/api/chat?k=k", {"If-None-Match": h["etag"]})
    assert status == 200 and h2["etag"] != h["etag"]
    assert json.loads(body)["messages"][-1]["text"] == "new"


def test_api_errors_stay_uncached(site):
    _cfg_, port = site
    status, h, _ = _get(port, "/api/note?slug=missing&k=k")
    assert status == 404 and h["cache-control"] == "no-store" and "etag" not in h
