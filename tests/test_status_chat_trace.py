"""Owner thinking/tool trace for status-chat surface turns (#992 follow-up).

alice-console in ``statussite`` mode (aimax1) sends chat as status-chat
surface turns — no CLI socket to stream a trace on. With
``speaking.status_chat_trace`` on, the daemon drives a trace-mode
DraftStreamer into ``$STATUS_DIR/.chat-trace.jsonl``; never the chat log,
never ``.chat-status.jsonl``, never Signal. Default off. Fakes only.
"""
from __future__ import annotations

import asyncio
import json
import os
import pathlib
from types import SimpleNamespace
from typing import Any

import pytest

from alice_speaking import _dispatch as _dispatch_module
from alice_speaking.pipeline import drafts as drafts_module
from alice_speaking.turn_runner import STATUS_TRACE_TRANSPORT, status_chat_trace_enabled
from status_site import chat_trace as ct

from tests.test_chat_trace import _anthropic_turn
from tests.test_missed_reply_guardrail import _make_daemon


def _rows(status_dir: pathlib.Path) -> list[dict]:
    p = ct.trace_path(status_dir)
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


# ─── writer + fold ──────────────────────────────────────────────────


def test_writer_keeps_only_trace_events_and_appends_thinking_growth(tmp_path):
    w = ct.ChatTraceWriter(tmp_path, "t1", message_at="2026-12-19T10:00:00-05:00")
    w.begin()

    async def go():
        await w.push(None, {"type": "draft", "turn_id": "t1", "text": "REPLY-DRAFT"})
        await w.push(None, {"type": "activity", "turn_id": "t1", "state": "thinking"})
        step = {"id": "s1", "kind": "thinking", "state": "running", "started": 1.0, "text": "Let"}
        await w.push(None, {"type": "trace", "turn_id": "t1", "step": step})
        await w.push(None, {"type": "trace", "turn_id": "t1", "step": {**step, "text": "Let me"}})
        await w.push(None, {"type": "trace", "turn_id": "t1", "step": {**step, "text": "Let me"}})
        await w.push(None, {"type": "trace", "turn_id": "t1",
                            "step": {**step, "state": "done", "ended": 2.0, "text": "Let me look."}})
        await w.push(None, {"type": "trace", "turn_id": "t1",
                            "step": {"id": "tc:a", "kind": "tool", "state": "running", "name": "Read"}})

    asyncio.run(go())
    w.end()
    rows = _rows(tmp_path)
    assert [r["kind"] for r in rows] == ["begin", "step", "append", "step", "step", "end"]
    assert "REPLY-DRAFT" not in ct.trace_path(tmp_path).read_text()
    assert rows[2] == {"kind": "append", "turn_id": "t1", "id": "s1", "text": " me"}
    t = ct.read_turns(tmp_path)["t1"]
    assert t["done"] and t["outcome"] == "ok"
    assert t["message_at"] == "2026-12-19T10:00:00-05:00"
    assert t["steps"]["s1"]["text"] == "Let me look." and t["steps"]["s1"]["state"] == "done"
    assert t["steps"]["tc:a"]["name"] == "Read"


def test_writer_never_raises_on_unwritable_dir(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    w = ct.ChatTraceWriter(blocker / "sub", "t1")
    w.begin()
    asyncio.run(w.push(None, {"type": "trace", "step": {"id": "s1", "kind": "thinking"}}))
    w.end("boom")


def test_compaction_keeps_newest_turns_and_same_fold(tmp_path):
    p = ct.trace_path(tmp_path)
    for i in range(5):
        w = ct.ChatTraceWriter(tmp_path, f"t{i}", message_at=f"m{i}")
        w.begin()
        for n in range(1, 30):
            asyncio.run(w.push(None, {"type": "trace", "step": {
                "id": "s1", "kind": "thinking", "state": "running", "text": "x" * n}}))
        w._write("end", at="e", outcome="ok")
    before = ct.read_turns(tmp_path)
    ino = os.stat(p).st_ino
    assert ct.compact(p, max_bytes=10, keep=3)
    after = ct.read_turns(tmp_path)
    assert list(after) == ["t2", "t3", "t4"]
    assert after["t4"] == before["t4"]
    assert os.stat(p).st_ino != ino  # atomic replace → tailers re-read
    assert not ct.compact(p, max_bytes=10**9)


# ─── gating ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("val,on", [(True, True), ("true", False), (1, False), (None, False)])
def test_status_chat_trace_is_strictly_opt_in(val, on):
    sp = {} if val is None else {"status_chat_trace": val}
    assert status_chat_trace_enabled(SimpleNamespace(speaking=sp)) is on
    assert status_chat_trace_enabled(None) is False


# ─── end to end through handle_surface ──────────────────────────────


_MSG_AT = "2026-12-19T10:00:00-05:00"


def _surface(tmp_path: pathlib.Path, kind: str = "status-chat") -> pathlib.Path:
    p = tmp_path / f"{kind}.md"
    p.write_text(
        f"---\npriority: action\ntype: {kind}\nmessage_at: {_MSG_AT}\n---\n\n"
        "# Jason sent a message on the Chat tab\n\nHis new message:\nhi\n"
    )
    return p


def _setup(cfg, monkeypatch, tmp_path, *, on: bool):
    status = tmp_path / "status"
    if on:
        cfg.speaking["status_chat_trace"] = True
    d = _make_daemon(cfg, monkeypatch)
    d.turn_runner._chat_status_dir = status
    captured: list = []
    sent: list = []

    async def fake_query(*, prompt: str, options: Any):
        captured.append(options)
        for m in _anthropic_turn("Answer."):
            yield m

    async def fake_dispatch(channel, text, attachments=None, **kw):
        sent.append((channel, text))

    monkeypatch.setattr("kernels.anthropic.kernel.query", lambda **kw: fake_query(**kw))
    monkeypatch.setattr(d.outbox, "dispatch", fake_dispatch)
    monkeypatch.setattr(drafts_module, "TRACE_MIN_INTERVAL_S", 0.0)
    monkeypatch.setattr(d, "_surface_watcher", SimpleNamespace(settle_unresolved=lambda p, **kw: "archived"),
                        raising=False)
    return d, status, captured, sent


@pytest.mark.asyncio
async def test_status_chat_turn_writes_trace_sidecar_when_enabled(cfg, monkeypatch, tmp_path):
    d, status, captured, sent = _setup(cfg, monkeypatch, tmp_path, on=True)
    await _dispatch_module.handle_surface(d, SimpleNamespace(path=_surface(tmp_path)))

    turns = ct.read_turns(status)
    (t,) = turns.values()
    assert t["done"] and t["message_at"] == _MSG_AT
    steps = list(t["steps"].values())
    assert steps and steps[0]["kind"] == "thinking" and steps[0]["text"] == "PRIVATE-REASONING"
    # Thinking text was requested from the kernel for this turn only.
    assert captured and captured[0].include_partial_messages
    # Same turn id as the working-status group; streamer cleaned up.
    status_rows = [json.loads(x) for x in (status / ".chat-status.jsonl").read_text().splitlines()]
    assert {r["turn_id"] for r in status_rows} == {t["turn_id"]}
    assert d.turn_runner.chat_trace is None
    assert d.turn_runner.draft_streamer.channel.transport == STATUS_TRACE_TRANSPORT
    assert d.turn_runner.draft_streamer.closed
    # The trace never lands anywhere the model or another viewer reads.
    for f in status.iterdir():
        if f.name != ct.TRACE_FILE:
            assert "PRIVATE-REASONING" not in f.read_text(), f.name
    assert all("PRIVATE-REASONING" not in str(x) for x in sent)


@pytest.mark.asyncio
async def test_status_chat_turn_writes_nothing_when_disabled(cfg, monkeypatch, tmp_path):
    d, status, captured, _ = _setup(cfg, monkeypatch, tmp_path, on=False)
    await _dispatch_module.handle_surface(d, SimpleNamespace(path=_surface(tmp_path)))
    assert not ct.trace_path(status).exists()
    assert (status / ".chat-status.jsonl").exists()  # working status unchanged
    assert d.turn_runner.draft_streamer is None


@pytest.mark.asyncio
async def test_non_chat_surface_never_traces_even_when_enabled(cfg, monkeypatch, tmp_path):
    d, status, _, _ = _setup(cfg, monkeypatch, tmp_path, on=True)
    await _dispatch_module.handle_surface(d, SimpleNamespace(path=_surface(tmp_path, "note")))
    assert not ct.trace_path(status).exists()
    assert d.turn_runner.chat_trace is None
