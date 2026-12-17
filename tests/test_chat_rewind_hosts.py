"""Host wiring for chat rewind / edit / delete.

* status-site ``/api/chat/history-op`` (owns ``.chat.jsonl``)
* status-site chat SSE emits ``chat.reset`` when the log is replaced
* alice-console ``/api/chat/mutate`` in both chat modes
* viewer-chat ``/api/viewer-chat/context`` route plumbing

Daemon calls are faked; nothing reaches a live Alice or LLM.
"""

from __future__ import annotations

import importlib
import io
import json
import sys
import threading
import time
from pathlib import Path

import pytest

from status_site import server as ss
from status_site.sources import chat_shim

KEY = "k-123"


@pytest.fixture
def cfg(tmp_path):
    status = tmp_path / "status"
    status.mkdir()
    return ss.Config(
        status_dir=status,
        surface_dir=tmp_path / "surface",
        upload_dir=tmp_path / "uploads",
        key=KEY,
        port=0,
        host="127.0.0.1",
        upload_dir_alias="/x",
        max_upload=1024,
    )


def _seed(cfg, n=4):
    rows = []
    for i in range(n):
        rows.append({"id": f"r{i}", "from": "jason" if i % 2 == 0 else "alice",
                     "at": f"2026-12-17T01:0{i}:00-0500", "text": f"m{i}"})
    cfg.chat_log.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return rows


def test_history_op_requires_key(cfg):
    with pytest.raises(ss.ReplyError) as e:
        ss.handle_chat_history_op(cfg, {"key": "nope", "op": "window"})
    assert e.value.code == 403


def test_history_op_window_apply_restore(cfg):
    _seed(cfg)
    w = ss.handle_chat_history_op(cfg, {"key": KEY, "op": "window", "target": {"id": "r1"}})
    assert w["index"] == 1 and w["count"] == 4 and len(w["rows"]) == 4
    assert set(w["rows"][0]) == {"from", "at", "text"}
    out = ss.handle_chat_history_op(cfg, {"key": KEY, "op": "apply", "plan": {"display_drop_from": 2},
                                          "offset": 0, "index": 1, "count": 4})
    assert out["display_rows_after"] == 2
    assert (cfg.status_dir / ".chat.jsonl.pre-mutate").is_file()
    assert [m["text"] for m in ss.read_chat(cfg)] == ["m0", "m1"]
    with pytest.raises(ss.ReplyError) as e:
        ss.handle_chat_history_op(cfg, {"key": KEY, "op": "apply", "plan": {}, "offset": 0,
                                        "index": 0, "count": 99})
    assert e.value.code == 409
    assert ss.handle_chat_history_op(cfg, {"key": KEY, "op": "restore"})["restored"]
    assert len(ss.read_chat(cfg)) == 4


def test_new_chat_rows_get_ids(cfg):
    ss.handle_chat(cfg, {"key": KEY, "text": "hello"})
    assert len(ss.read_chat(cfg)[-1]["id"]) == 32


def test_stream_emits_reset_when_log_replaced(cfg):
    _seed(cfg)
    buf = io.BytesIO()

    def rewrite():
        time.sleep(0.3)
        tmp = cfg.chat_log.with_name("x.tmp")
        tmp.write_text(json.dumps({"from": "jason", "at": "a", "text": "only"}) + "\n")
        tmp.replace(cfg.chat_log)

    t = threading.Thread(target=rewrite)
    t.start()
    chat_shim.stream_chat(buf, cfg, heartbeat=60, poll_interval=0.05, max_seconds=1.0)
    t.join()
    out = buf.getvalue()
    assert b'"chat.reset"' in out
    assert b'"only"' not in out  # no replay of the rewritten file


# ─── alice-console ──────────────────────────────────────────────

_CONSOLE_DIR = Path(__file__).resolve().parents[1] / "apps" / "alice-console"


@pytest.fixture
def console(monkeypatch, tmp_path):
    sys.path.insert(0, str(_CONSOLE_DIR))
    try:
        main = importlib.import_module("backend.main")
    except ImportError as e:  # pragma: no cover
        pytest.skip(f"alice-console deps missing: {e}")
    from fastapi.testclient import TestClient

    calls: list[dict] = []

    def fake_daemon(payload):
        calls.append(payload)
        if payload["action"] == "restore":
            return 200, {"ok": True}
        return 200, {"ok": True, "busy": False,
                     "plan": {"display_drop_from": payload["target"] + 1},
                     "session_before": "s0", "session_after": "s1",
                     "message_count_before": 9, "message_count_after": 5}

    real_call = main._daemon_context_call
    monkeypatch.setattr(main, "_daemon_context_call", fake_daemon)
    main.app.dependency_overrides[main.require_session] = lambda: {"u": "t", "exp": 9999}
    try:
        with TestClient(main.app) as c:
            c.main, c.calls, c.real_call = main, calls, real_call
            yield c
    finally:
        main.app.dependency_overrides.pop(main.require_session, None)


def test_console_mutate_podman_mode(console, monkeypatch, tmp_path):
    main = console.main
    log = tmp_path / "chat-podman.jsonl"
    monkeypatch.setattr(main, "CHAT_MODE", "podman-exec")
    monkeypatch.setattr(main, "CHAT_PODMAN_LOG", log)
    log.write_text("".join(json.dumps({"id": f"r{i}", "from": "jason" if i % 2 == 0 else "alice",
                                       "at": f"2026-12-17T0{i}:00:00+00:00", "text": f"m{i}"}) + "\n"
                           for i in range(4)))
    r = console.post("/api/chat/mutate", json={"action": "rewind", "target": {"id": "r1"}})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["display_rows_after"] == 2 and body["message_count_after"] == 5
    assert len(log.read_text().splitlines()) == 2
    assert (tmp_path / "chat-podman.jsonl.pre-mutate").is_file()


def test_console_mutate_refused_while_sending(console, monkeypatch, tmp_path):
    monkeypatch.setattr(console.main, "CHAT_MODE", "podman-exec")
    monkeypatch.setattr(console.main, "_CHAT_INFLIGHT", 1)
    r = console.post("/api/chat/mutate", json={"action": "delete", "target": {"id": "x"}})
    assert r.status_code == 409 and not console.calls


def test_console_mutate_statussite_mode_goes_through_status_site(console, monkeypatch, cfg):
    main = console.main
    _seed(cfg)
    monkeypatch.setattr(main, "CHAT_MODE", "statussite")
    monkeypatch.setattr(main, "_status_key", lambda: KEY)
    seen = []

    class R:
        def __init__(self, status, data):
            self.status_code, self._d = status, data

        def json(self):
            return self._d

    def fake_post(url, json=None, timeout=None):
        seen.append(json["op"])
        try:
            return R(200, ss.handle_chat_history_op(cfg, json))
        except ss.ReplyError as e:
            return R(e.code, {"error": e.msg})

    monkeypatch.setattr(main.httpx, "post", fake_post)
    r = console.post("/api/chat/mutate", json={"action": "rewind", "target": {"id": "r2"}})
    assert r.status_code == 200, r.text
    assert seen == ["window", "apply"]
    assert [m["text"] for m in ss.read_chat(cfg)] == ["m0", "m1", "m2"]


def test_daemon_call_execs_into_container(console, monkeypatch):
    """The daemon is reached via ``<runtime> exec`` into ALICE_CONTAINER and
    the snippet targets the in-container loopback viewer-chat ingress."""
    main = console.main
    got = {}

    class P:
        returncode = 0
        stdout = json.dumps({"status": 409, "body": {"error": "busy"}}).encode()

    def fake_run(cmd, input=None, capture_output=None, timeout=None):
        got["cmd"], got["input"] = cmd, input
        return P()

    monkeypatch.setattr(main.subprocess, "run", fake_run)
    monkeypatch.setattr(main, "CONTAINER_CMD", ["sudo", "-n", "docker"])
    monkeypatch.setattr(main, "ALICE_CONTAINER", "alice")
    status, body = console.real_call({"action": "info"})
    assert (status, body) == (409, {"error": "busy"})
    assert got["cmd"][:4] == ["sudo", "-n", "docker", "exec"]
    assert "alice" in got["cmd"] and got["cmd"][-3:-1] == ["python3", "-c"]
    assert "/api/viewer-chat/context" in got["cmd"][-1]
    assert json.loads(got["input"]) == {"action": "info"}


# ─── viewer-chat route ──────────────────────────────────────────


def test_viewer_chat_context_route():
    from starlette.testclient import TestClient

    from alice_speaking.transports.viewer_chat import ViewerChatTransport

    t = ViewerChatTransport()
    app = t._build_app()
    with TestClient(app) as c:
        assert c.get("/api/viewer-chat/context").status_code == 503
        seen = []

        async def handler(payload):
            seen.append(payload)
            return 409, {"error": "busy"}

        t.set_context_handler(handler)
        assert c.get("/api/viewer-chat/context").json() == {"error": "busy"}
        r = c.post("/api/viewer-chat/context", json={"action": "rewind", "rows": [], "target": 0})
        assert r.status_code == 409
        assert seen == [{"action": "info"}, {"action": "rewind", "rows": [], "target": 0}]
        assert c.post("/api/viewer-chat/context", content=b"[1]").status_code == 400
