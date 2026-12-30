"""alice-console chat hot-path perf: relay filter, trace cache, 304s."""
from __future__ import annotations

import asyncio
import importlib
import json
import sys
from pathlib import Path

import pytest

_CONSOLE_DIR = Path(__file__).resolve().parents[1] / "apps" / "alice-console"
sys.path.insert(0, str(_CONSOLE_DIR))
try:
    main = importlib.import_module("backend.main")
except ImportError as e:
    pytest.skip(f"alice-console deps missing: {e}", allow_module_level=True)


def _frame(obj) -> bytes:
    return b"data: " + json.dumps(obj).encode() + b"\n\n"


def test_relay_drops_other_sections_and_slims_snapshot():
    f = main._chat_relevant_frame
    assert f(_frame({"type": "section.update", "name": "tracked_tasks", "data": {}})) is None
    keep = _frame({"type": "section.update", "name": "page:chat", "data": {}})
    assert f(keep) == keep
    other = _frame({"type": "chat.draft", "text": "x"})
    assert f(other) == other
    assert f(b": ping\n\n") == b": ping\n\n"
    snap = f(_frame({"type": "snapshot", "ts": "t", "sections": {"a": "x" * 999}, "todos": []}))
    assert json.loads(snap[5:]) == {"type": "snapshot", "ts": "t"}


def _trace_rows(tid, n=1):
    rows = [{"kind": "begin", "turn_id": tid, "at": "2026-12-21T10:00:00-05:00",
             "message_at": "2026-12-21T09:59:59-05:00"}]
    rows += [{"kind": "step", "turn_id": tid,
              "step": {"id": f"s{i}", "kind": "tool", "state": "done", "label": "x"}}
             for i in range(n)]
    return "".join(json.dumps(r) + "\n" for r in rows)


def test_status_trace_read_folds_appends_incrementally(tmp_path, monkeypatch):
    p = tmp_path / ".chat-trace.jsonl"
    p.write_text(_trace_rows("t1", 2))
    main._STATUS_TRACE_CACHE.clear()
    assert len(main._status_trace_read(p)["t1"]["steps"]) == 2

    seen = []
    real = main._status_trace_fold
    monkeypatch.setattr(main, "_status_trace_fold", lambda rows, t: seen.append(len(rows)) or real(rows, t))
    main._status_trace_read(p)
    assert seen == []  # unchanged file: cached
    with open(p, "a") as fh:
        fh.write(_trace_rows("t2", 1) + json.dumps({"kind": "end", "turn_id": "t1"}) + "\n")
    turns = main._status_trace_read(p)
    assert seen == [3]  # only the appended rows
    assert turns["t1"]["done"] and set(turns) == {"t1", "t2"}

    tmp = tmp_path / "x.tmp"  # compaction: atomic replace → re-fold
    tmp.write_text(_trace_rows("t9", 1))
    tmp.replace(p)
    assert set(main._status_trace_read(p)) == {"t9"}


class _Req:
    def __init__(self, inm=None):
        self.headers = {"if-none-match": inm} if inm else {}
        self.query_params = {}


def test_chat_get_revalidates(monkeypatch):
    async def data(_s, before, limit):
        return {"messages": [{"from": "alice", "at": "t", "text": "hi"}]}

    monkeypatch.setattr(main, "_chat_get_data", data)
    first = asyncio.run(main.chat_get(request=_Req(), _s={}))
    assert first.status_code == 200 and json.loads(first.body)["messages"][0]["text"] == "hi"
    etag = first.headers["etag"]
    again = asyncio.run(main.chat_get(request=_Req(etag), _s={}))
    assert again.status_code == 304 and again.body == b""
    # Direct callers (no request) still get the plain dict.
    assert asyncio.run(main.chat_get(_s={}))["messages"][0]["text"] == "hi"
