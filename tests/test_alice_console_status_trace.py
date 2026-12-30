"""alice-console statussite mode: owner trace from the daemon's sidecar.

aimax1's console proxies chat to status-site, whose turns are status-chat
surface turns. The daemon writes their redacted trace to
``.chat-trace.jsonl`` (status_site.chat_trace); the console — only with
ALICE_CONSOLE_CHAT_TRACE on — tails it live onto /api/chat/stream and
merges finished traces into /api/chat under the message they answer.
Status-site itself never reads the file. Fakes only.
"""
from __future__ import annotations

import asyncio
import json
import time
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from status_site import chat_trace as ct
from tests.test_alice_console_chat_backends import main

MSG_AT = "2026-12-19T10:00:00-05:00"


def _write_turn(status_dir, tid="t1", *, done=True, message_at=MSG_AT, think="Let me look."):
    w = ct.ChatTraceWriter(status_dir, tid, message_at=message_at)
    w.begin()
    now = time.time()

    async def go():
        await w.push(None, {"type": "trace", "step": {
            "id": "s1", "kind": "thinking", "state": "running", "started": now, "text": "Let"}})
        await w.push(None, {"type": "trace", "step": {
            "id": "s1", "kind": "thinking", "state": "done", "started": now, "ended": now + 1,
            "text": think}})
        await w.push(None, {"type": "trace", "step": {
            "id": "tc:a", "kind": "tool", "state": "running", "started": now + 1, "name": "Read",
            "input": '{"file_path": "/etc/hosts"}', "evil": "<script>"}})

    asyncio.run(go())
    if done:
        w.end()
    return w


@pytest.fixture
def status_dir(monkeypatch, tmp_path):
    d = tmp_path / "status"
    d.mkdir()
    monkeypatch.setattr(main, "CHAT_STATUS_TRACE_LOG", ct.trace_path(d))
    return d


class _FakeStatusSite:
    def __init__(self, messages):
        self.messages = messages

    async def get(self, path, params=None, headers=None):
        assert path == "/api/chat"
        msgs = self.messages

        class R:
            def raise_for_status(self):
                pass

            def json(self):
                return {"messages": [dict(m) for m in msgs]}

        return R()


def _client(monkeypatch, messages, *, trace: bool):
    monkeypatch.setattr(main, "CHAT_MODE", "statussite")
    monkeypatch.setattr(main, "CHAT_TRACE", trace)
    monkeypatch.setattr(main, "_chat_client", AsyncMock(return_value=_FakeStatusSite(messages)))
    main.app.dependency_overrides[main.require_session] = lambda: {"u": "t", "exp": 9999}
    return TestClient(main.app)


_HISTORY = [
    {"from": "jason", "at": "2026-12-19T09:00:00-05:00", "text": "earlier"},
    {"from": "jason", "at": MSG_AT, "text": "hi"},
    {"from": "alice", "at": "2026-12-19T10:01:00-05:00", "text": "hello"},
]


def test_history_merges_finished_trace_under_its_message(monkeypatch, status_dir):
    _write_turn(status_dir, "t1")
    _write_turn(status_dir, "gone", message_at="2026-12-18T00:00:00-05:00")  # rewound away
    _write_turn(status_dir, "live", done=False, message_at="2026-12-19T09:00:00-05:00")
    try:
        with _client(monkeypatch, _HISTORY, trace=True) as c:
            msgs = c.get("/api/chat").json()["messages"]
    finally:
        main.app.dependency_overrides.pop(main.require_session, None)
    assert [m.get("variant") or m["from"] for m in msgs] == ["jason", "jason", "trace", "alice"]
    tr = msgs[2]
    assert tr["id"] == "trace:t1" and tr["after_at"] == MSG_AT and tr["outcome"] == "ok"
    assert [s["kind"] for s in tr["steps"]] == ["thinking", "tool"]
    assert tr["steps"][0]["text"] == "Let me look."
    assert tr["steps"][1]["state"] == "interrupted"  # never finished before the end row
    assert "evil" not in tr["steps"][1]  # allowlisted fields only
    assert isinstance(tr.get("duration_s"), float)


def test_history_has_no_trace_when_console_knob_off(monkeypatch, status_dir):
    _write_turn(status_dir, "t1")
    try:
        with _client(monkeypatch, _HISTORY, trace=False) as c:
            msgs = c.get("/api/chat").json()["messages"]
    finally:
        main.app.dependency_overrides.pop(main.require_session, None)
    assert all(m.get("variant") != "trace" for m in msgs)
    assert "Let me" not in json.dumps(msgs)


def test_tail_streams_live_steps_then_one_final_row(status_dir):
    tail = main._StatusTraceTail(ct.trace_path(status_dir))
    _write_turn(status_dir, "old")           # finished before we connected: silent
    assert tail.poll() == []

    w = _write_turn(status_dir, "t2", done=False)
    evs = tail.poll()
    assert [e["type"] for e in evs] == ["chat.trace", "chat.trace"]
    assert {e["turn_id"] for e in evs} == {"t2"} and evs[0]["after_at"] == MSG_AT
    assert evs[0]["step"]["text"] == "Let me look."
    assert tail.poll() == []                 # nothing changed → nothing sent

    asyncio.run(w.push(None, {"type": "trace", "step": {
        "id": "tc:a", "kind": "tool", "state": "done", "started": 1.0, "ended": 2.0,
        "name": "Read", "input": "x", "result": "ok"}}))
    (ev,) = tail.poll()
    assert ev["type"] == "chat.trace" and ev["step"]["result"] == "ok"

    w.end()
    (fin,) = tail.poll()
    assert fin["type"] == "chat.message" and fin["row"]["variant"] == "trace"
    assert fin["row"]["turn_id"] == "t2" and fin["row"]["outcome"] == "ok"
    assert tail.poll() == []


def test_tail_survives_compaction_without_replaying(status_dir):
    p = ct.trace_path(status_dir)
    tail = main._StatusTraceTail(p)
    assert tail.poll() == []                 # no file yet: later turns all count as new
    for i in range(3):
        _write_turn(status_dir, f"done{i}")
    _write_turn(status_dir, "live", done=False)
    first = tail.poll()
    assert {e["type"] for e in first} >= {"chat.message", "chat.trace"}
    assert ct.compact(p, max_bytes=1, keep=10)
    assert tail.poll() == []                 # same state, new inode → silent


def test_tail_marks_stale_unfinished_turn_interrupted(status_dir, monkeypatch):
    tail = main._StatusTraceTail(ct.trace_path(status_dir))
    tail.poll()
    _write_turn(status_dir, "dead", done=False)
    assert tail.poll()
    (fin,) = tail.poll(now=time.time() + main.CHAT_STATUS_TRACE_STALE_S + 120)
    assert fin["type"] == "chat.message" and fin["row"]["outcome"] == "interrupted"


def test_sse_interleave_never_splits_upstream_frames(status_dir, monkeypatch):
    monkeypatch.setattr(main, "CHAT_STATUS_TRACE_POLL_S", 0.01)

    async def upstream():
        yield b": alice-sse v1\n\ndata: {\"type\": \"sec"
        await asyncio.sleep(0.05)
        w = ct.ChatTraceWriter(status_dir, "t9", message_at=MSG_AT)
        w.begin()
        w._write("step", step={"id": "s1", "kind": "thinking", "state": "running", "text": "hm"})
        await asyncio.sleep(0.1)
        yield b"tion.update\"}\n\n"

    async def run():
        out = []
        async for frame in main._with_status_trace(upstream()):
            out.append(frame)
        return out

    frames = asyncio.run(run())
    assert all(f.endswith(b"\n\n") for f in frames)
    assert b'data: {"type": "section.update"}\n\n' in frames
    traces = [json.loads(f[6:]) for f in frames if f.startswith(b"data: {\"type\": \"chat.trace\"")]
    assert traces and {t["turn_id"] for t in traces} == {"t9"}
