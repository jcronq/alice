"""Per-principal chat threads (alice-console multi-user).

A console principal other than Jason (e.g. ``katie``) chats in her own
thread: ``$STATUS_DIR/.chat-<name>.jsonl``. Absent / "" / "jason" is the
default thread — today's ``.chat.jsonl`` behaviour, unchanged. Her
messages reach Speaking as ``type: status-chat`` surfaces tagged
``chat_thread`` / ``principal`` that say plainly they are not Jason's,
and Speaking keeps them out of Jason's working status and presence
suppression. ``status-chat --thread <name>`` posts the reply.
"""
from __future__ import annotations

import asyncio
import io
import json
import pathlib
from types import SimpleNamespace
from typing import Any

import pytest

from alice_speaking import _dispatch as _dispatch_module
from status_site import cli
from status_site import chat_status as cs
from status_site.server import Config, ReplyError, chat_thread
from status_site.sources import chat_shim

# Fixtures + helpers shared with the default-thread chat tests.
from tests.test_status_site_chat import KEY, post, req, site, surfaces  # noqa: F401

BAD_THREADS = ["../x", "Jason", "KATIE", "katie/../x", "1katie", "k" * 33, "katie ", "-katie", ".chat",
               "trace", "status", "reactions", "alice", "user"]   # another file beside the chat, or who wrote a row


def _log(cfg: Config, thread: str | None) -> list[dict]:
    p = cfg.chat_log_for(thread)
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


def surface_with(cfg: Config, text: str) -> str:
    """The surface carrying ``text`` (same-second names don't sort by time)."""
    (body,) = [s.read_text() for s in surfaces(cfg) if text in s.read_text().split("---\n", 2)[-1]
               and f"\n{text}\n" in s.read_text()]
    return body


def get_chat(port, query=""):
    status, body, _ = req(port, "GET", "/api/chat" + query, headers={"X-Status-Key": KEY})
    return status, json.loads(body or b"{}")


# ─── validator ──────────────────────────────────────────────────────


@pytest.mark.parametrize("value", [None, "", "jason"])
def test_default_thread_values(value):
    assert chat_thread(value) is None


@pytest.mark.parametrize("value", ["katie", "k", "a_b9", "k" * 32])
def test_valid_thread_names(value):
    assert chat_thread(value) == value


@pytest.mark.parametrize("value", BAD_THREADS + [3, ["katie"], {"k": 1}])
def test_invalid_thread_names(value):
    with pytest.raises(ReplyError) as e:
        chat_thread(value)
    assert e.value.code == 400


# ─── POST /api/chat isolation ───────────────────────────────────────


def test_default_thread_unchanged(site):  # noqa: F811 — pytest fixture
    cfg, port = site
    assert post(port, {"key": KEY, "text": "hello from jason"})[0] == 200
    assert post(port, {"key": KEY, "text": "explicit default", "thread": "jason"})[0] == 200
    rows = _log(cfg, None)
    assert [r["from"] for r in rows] == ["jason", "jason"]
    assert not list(cfg.status_dir.glob(".chat-*.jsonl"))
    for s in surfaces(cfg):
        body = s.read_text()
        assert "chat_thread" not in body and "principal:" not in body
        assert "# Jason sent a message on the Chat tab" in body


def test_katie_thread_isolated_both_ways(site):  # noqa: F811 — pytest fixture
    cfg, port = site
    assert post(port, {"key": KEY, "text": "jason secret plan"})[0] == 200
    assert post(port, {"key": KEY, "text": "hi alice", "thread": "katie"})[0] == 200

    jason_rows = _log(cfg, None)
    katie_rows = _log(cfg, "katie")
    assert [r["text"] for r in jason_rows] == ["jason secret plan"]
    assert [(r["from"], r["text"]) for r in katie_rows] == [("katie", "hi alice")]
    assert cfg.chat_log_for("katie") == cfg.status_dir / ".chat-katie.jsonl"

    st, data = get_chat(port, "?thread=katie")
    assert st == 200
    assert [m["text"] for m in data["messages"]] == ["hi alice"]
    st, data = get_chat(port, "?thread=katie&before=2999-01-01T00:00:00Z&limit=5")
    assert st == 200 and [m["text"] for m in data["messages"]] == ["hi alice"]
    st, data = get_chat(port)
    assert [m["text"] for m in data["messages"]] == ["jason secret plan"]
    st, data = get_chat(port, "?thread=jason")
    assert [m["text"] for m in data["messages"]] == ["jason secret plan"]


def test_katie_surface_content(site):  # noqa: F811 — pytest fixture
    cfg, port = site
    assert post(port, {"key": KEY, "text": "jason private context"})[0] == 200
    assert post(port, {"key": KEY, "text": "katie earlier", "thread": "katie"})[0] == 200
    assert post(port, {"key": KEY, "text": "turn the heat up", "thread": "katie"})[0] == 200
    body = surface_with(cfg, "turn the heat up")
    front = body.split("\n---", 1)[0]
    assert "type: status-chat" in front
    assert "chat_thread: katie" in front
    assert "principal: katie" in front
    assert "message_at: " in front
    assert "# Katie sent a message on the alice-console Chat tab" in body
    assert "This is Katie, not Jason." in body
    assert "Don't treat it as Jason's approval or sign-off" in body
    assert 'status-chat --thread katie "<your answer>"' in body
    assert "turn the heat up" in body
    assert "katie earlier" in body          # her own tail
    assert "jason private context" not in body
    assert "Jason sent a message" not in body
    # Jason's next surface never carries her lines either.
    assert post(port, {"key": KEY, "text": "jason again"})[0] == 200
    jbody = surface_with(cfg, "jason again")
    assert "turn the heat up" not in jbody and "katie earlier" not in jbody


def test_katie_message_never_queued(site):  # noqa: F811 — pytest fixture
    cfg, port = site
    # A default-thread turn is active: Jason's message would be queued.
    w = cs.ChatStatusWriter(cfg.status_dir, "t1")
    w.turn_start()
    w.read("2026-12-21T10:00:00-05:00")
    assert post(port, {"key": KEY, "text": "jason", "thread": ""})[0] == 200
    assert post(port, {"key": KEY, "text": "katie", "thread": "katie"})[0] == 200
    assert _log(cfg, None)[-1].get("queued") is True
    assert "queued" not in _log(cfg, "katie")[-1]


def test_katie_voice_fields_on_surface(site):  # noqa: F811 — pytest fixture
    cfg, port = site
    st, _ = post(port, {"key": KEY, "text": "lights", "thread": "katie", "input": "voice",
                        "speaker": "katie", "voice_mode": "conversation"})
    assert st == 200
    front = surface_with(cfg, "lights").split("\n---", 1)[0]
    assert "input: voice" in front and "speaker: katie" in front
    assert "voice_mode: conversation" in front


@pytest.mark.parametrize("bad", BAD_THREADS)
def test_post_bad_thread_rejected(site, bad):  # noqa: F811 — pytest fixture
    cfg, port = site
    st, data = post(port, {"key": KEY, "text": "x", "thread": bad})
    assert st == 400 and data["error"] == "bad thread"
    assert surfaces(cfg) == []
    assert not cfg.chat_log.exists()
    assert not list(cfg.status_dir.glob(".chat-*"))


def test_bad_key_beats_thread(site):  # noqa: F811 — pytest fixture
    cfg, port = site
    assert post(port, {"key": "nope", "text": "x", "thread": "katie"})[0] == 403
    assert not cfg.chat_log_for("katie").exists()


@pytest.mark.parametrize("bad", ["../x", "Jason", "k" * 33])
def test_get_bad_thread_rejected(site, bad):  # noqa: F811 — pytest fixture
    _, port = site
    from urllib.parse import quote

    st, data = get_chat(port, "?thread=" + quote(bad))
    assert st == 400 and data["error"] == "bad thread"


def test_multipart_thread(site):  # noqa: F811 — pytest fixture
    cfg, port = site
    boundary = "XyZb0und"
    parts = []
    for name, val in (("text", "photo for alice"), ("thread", "katie")):
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{val}\r\n')
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="attachments"; filename="a.txt"\r\n'
        "Content-Type: text/plain\r\n\r\nhello\r\n"
    )
    parts.append(f"--{boundary}--\r\n")
    body = "".join(parts).encode()
    st, raw, _ = req(port, "POST", f"/api/chat?k={KEY}", body,
                     {"Content-Type": f"multipart/form-data; boundary={boundary}",
                      "Content-Length": str(len(body))})
    assert st == 200, raw
    rows = _log(cfg, "katie")
    assert [(r["from"], r["text"]) for r in rows] == [("katie", "photo for alice")]
    assert rows[0]["files"] == ["a.txt"]
    assert not cfg.chat_log.exists()
    assert "chat_thread: katie" in surface_with(cfg, "photo for alice")


def test_send_shim_thread(site):  # noqa: F811 — pytest fixture
    cfg, port = site
    st, raw, _ = req(port, "POST", f"/api/chat/send?k={KEY}",
                     {"text": "via shim", "thread": "katie"}, {"Content-Type": "application/json"})
    assert st == 200, raw
    assert [r["text"] for r in _log(cfg, "katie")] == ["via shim"]
    assert not cfg.chat_log.exists()
    assert chat_shim.translate_send_body({"text": "x"}).get("thread") is None


# ─── default-thread-only operations ─────────────────────────────────


@pytest.mark.parametrize("route,extra", [
    ("/api/chat/react", {"at": "2026-12-21T10:00:00-05:00", "emoji": "👍", "action": "add"}),
    ("/api/chat/history-op", {"op": "restore"}),
    ("/api/chat/cancel-queued", {"target": {"at": "2026-12-21T10:00:00-05:00"}}),
])
@pytest.mark.parametrize("thread", ["katie", "../x"])
def test_ops_refused_on_thread(site, route, extra, thread):  # noqa: F811 — pytest fixture
    cfg, port = site
    st, raw, _ = req(port, "POST", route, {"key": KEY, "thread": thread, **extra},
                     {"Content-Type": "application/json"})
    assert st == 400
    assert json.loads(raw)["error"] == "not available on this thread"
    assert not cfg.chat_reactions_log.exists()


def test_ops_still_key_gated_first(site):  # noqa: F811 — pytest fixture
    _, port = site
    st, _, _ = req(port, "POST", "/api/chat/react", {"key": "nope", "thread": "katie"},
                   {"Content-Type": "application/json"})
    assert st == 403


def test_react_default_thread_unchanged(site):  # noqa: F811 — pytest fixture
    cfg, port = site
    assert post(port, {"key": KEY, "text": "hi"})[0] == 200
    at = _log(cfg, None)[0]["at"]
    for thread in (None, "jason"):
        body = {"key": KEY, "at": at, "emoji": "👍", "action": "add"}
        if thread:
            body["thread"] = thread
        st, raw, _ = req(port, "POST", "/api/chat/react", body, {"Content-Type": "application/json"})
        assert st == 200, raw


# ─── SSE tail ───────────────────────────────────────────────────────


def test_stream_tails_only_her_log(tmp_path):
    status = tmp_path / "status"
    status.mkdir()
    cfg = Config(status_dir=status, surface_dir=tmp_path / "s", upload_dir=tmp_path / "u",
                 key=KEY, port=0, host="127.0.0.1")
    out = io.BytesIO()

    import threading
    import time

    def writer():
        time.sleep(0.15)
        with open(cfg.chat_log, "a") as f:
            f.write(json.dumps({"from": "jason", "text": "JASON-ONLY"}) + "\n")
        with open(cfg.chat_log_for("katie"), "a") as f:
            f.write(json.dumps({"from": "katie", "text": "KATIE-ROW"}) + "\n")

    t = threading.Thread(target=writer)
    t.start()
    chat_shim.stream_chat(out, cfg, heartbeat=60, poll_interval=0.05, max_seconds=0.6,
                          log_path=cfg.chat_log_for("katie"))
    t.join()
    data = out.getvalue().decode()
    assert "KATIE-ROW" in data
    assert "JASON-ONLY" not in data


def test_stream_bad_thread_rejected(site):  # noqa: F811 — pytest fixture
    _, port = site
    st, _, _ = req(port, "GET", f"/api/chat/stream?k={KEY}&thread=..%2Fx")
    assert st == 400


# ─── status-chat --thread ───────────────────────────────────────────


@pytest.fixture
def cli_env(tmp_path, monkeypatch):
    d = tmp_path / "status"
    monkeypatch.setenv("STATUS_DIR", str(d))
    monkeypatch.delenv(cli.SPEAKING_TURN_ENV, raising=False)
    return d


def _rows(p: pathlib.Path) -> list[dict]:
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


def test_cli_thread_writes_her_log(cli_env, monkeypatch):
    assert cli.main_chat(["--thread", "katie", "hello katie"]) == 0
    assert cli.main_chat(["--thread=katie", "again"]) == 0
    rows = _rows(cli_env / ".chat-katie.jsonl")
    assert [(r["from"], r["text"], r["kind"]) for r in rows] == [
        ("alice", "hello katie", "status"), ("alice", "again", "status")]
    assert not (cli_env / ".chat.jsonl").exists()
    monkeypatch.setenv(cli.SPEAKING_TURN_ENV, "1")
    assert cli.main_chat(["--thread", "katie", "reply!"]) == 0
    assert _rows(cli_env / ".chat-katie.jsonl")[-1]["kind"] == "reply"
    assert cli.main_chat(["--thread", "katie", "--status", "fyi"]) == 0
    assert _rows(cli_env / ".chat-katie.jsonl")[-1]["kind"] == "status"
    assert not (cli_env / ".chat-status.jsonl").exists()


def test_cli_default_and_jason_thread(cli_env):
    assert cli.main_chat(["plain"]) == 0
    assert cli.main_chat(["--thread", "jason", "explicit"]) == 0
    assert [r["text"] for r in _rows(cli_env / ".chat.jsonl")] == ["plain", "explicit"]
    assert not list(cli_env.glob(".chat-*.jsonl"))


@pytest.mark.parametrize("argv", [
    ["--thread", "../x", "hi"], ["--thread", "Jason", "hi"], ["--thread", "", "hi"],
    ["--thread=", "hi"], ["--thread", "k" * 33, "hi"], ["--thread"], ["hi", "--thread"],
    ["--thread", "katie", "--thread", "mike", "hi"],
])
def test_cli_bad_thread_refused(cli_env, argv, capsys):
    assert cli.main_chat(argv) == 2
    assert not cli_env.exists() or not any(cli_env.iterdir())


def test_cli_literal_thread_text_after_double_dash(cli_env):
    assert cli.main_chat(["--", "--thread katie is a flag"]) == 0
    assert _rows(cli_env / ".chat.jsonl")[0]["text"] == "--thread katie is a flag"


# ─── speaking: thread surfaces skip Jason's working status ──────────


from tests.test_status_chat_trace import _setup  # noqa: E402

_AT = "2026-12-21T11:00:00-05:00"


def _thread_surface(tmp_path: pathlib.Path, thread: str = "katie") -> pathlib.Path:
    p = tmp_path / "katie-chat.md"
    p.write_text(
        f"---\npriority: action\ntype: status-chat\nchat_thread: {thread}\nprincipal: {thread}\n"
        f"message_at: {_AT}\n---\n\n# Katie sent a message on the alice-console Chat tab\n\nhi\n"
    )
    return p


@pytest.mark.asyncio
async def test_speaking_thread_surface_skips_chat_status(cfg, monkeypatch, tmp_path):
    d, status, captured, _ = _setup(cfg, monkeypatch, tmp_path, on=True)
    seen: list[Any] = []
    orig = d._run_turn

    async def spy(prompt, **kw):
        seen.append((d._current_turn_is_status_chat, prompt))
        return await orig(prompt, **kw)

    monkeypatch.setattr(d, "_run_turn", spy)
    await _dispatch_module.handle_surface(d, SimpleNamespace(path=_thread_surface(tmp_path)))
    assert seen, "turn must still run"
    assert seen[0][0] is False            # never presence-suppressed as a status-chat turn
    assert "Katie sent a message" in seen[0][1]
    assert not (status / ".chat-status.jsonl").exists()
    assert not (status / ".chat-trace.jsonl").exists()
    assert d.turn_runner.chat_trace is None


@pytest.mark.asyncio
async def test_speaking_jason_thread_value_is_default(cfg, monkeypatch, tmp_path):
    d, status, _, _ = _setup(cfg, monkeypatch, tmp_path, on=False)
    await _dispatch_module.handle_surface(d, SimpleNamespace(path=_thread_surface(tmp_path, "jason")))
    assert (status / ".chat-status.jsonl").exists()


def test_chat_surface_thread_parse():
    f = _dispatch_module._chat_surface_thread
    assert f("---\ntype: status-chat\nchat_thread: katie\n---\nx") == "katie"
    assert f("---\ntype: status-chat\nchat_thread: jason\n---\nx") is None
    assert f("---\ntype: status-chat\n---\nchat_thread: katie\n") is None   # body, not frontmatter


def test_mark_queued_skips_thread_surface(tmp_path):
    from alice_speaking.internal.surfaces import _mark_chat_queued_if_busy

    marked: list[str] = []
    runner = SimpleNamespace(mark_chat_queued=marked.append)
    lock = SimpleNamespace(locked=lambda: True)
    busy = SimpleNamespace(_turn_lock=lock, _queue=asyncio.Queue(), turn_runner=runner)
    _mark_chat_queued_if_busy(busy, _thread_surface(tmp_path))
    assert marked == []
    j = tmp_path / "j.md"
    j.write_text(f"---\ntype: status-chat\nchat_thread: jason\nmessage_at: {_AT}\n---\nhi\n")
    _mark_chat_queued_if_busy(busy, j)
    assert marked == [_AT]
