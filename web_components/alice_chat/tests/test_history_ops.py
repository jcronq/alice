"""Display-log half of chat rewind / edit / delete (history_ops.py).

The daemon side is faked: ``call_daemon`` returns canned plans the way
``/api/viewer-chat/context`` does.
"""

from __future__ import annotations

import json

import pytest

from web_components.alice_chat import history_ops as ho


def _rows():
    return [
        {"id": "u1", "from": "jason", "at": "2026-12-17T01:00:00-0500", "text": "q1"},
        {"id": "a1", "from": "alice", "at": "2026-12-17T01:00:05-0500", "text": "a1"},
        {"from": "jason", "at": "2026-12-17T01:01:00-0500", "text": "q2", "client_id": "c2"},
        {"from": "alice", "at": "2026-12-17T01:01:05-0500", "text": "a2"},
    ]


@pytest.fixture
def display(tmp_path):
    log = tmp_path / "chat.jsonl"
    log.write_text("".join(json.dumps(r) + "\n" for r in _rows()) + "not json\n")
    return ho.LocalDisplay(log, tmp_path / "chat.jsonl.bak")


def test_find_target_by_id_client_id_and_at():
    rows = _rows()
    assert ho.find_target(rows, {"id": "a1"}) == 1
    assert ho.find_target(rows, {"client_id": "c2"}) == 2
    assert ho.find_target(rows, {"from": "alice", "at": "2026-12-17T01:01:05-0500"}) == 3
    assert ho.find_target(rows, {"id": "local:zz", "from": "user", "at": rows[0]["at"]}) == 0
    with pytest.raises(ho.HistoryOpError) as e:
        ho.find_target(rows, {"from": "alice", "at": rows[3]["at"], "text": "other"})
    assert e.value.status == 404


def test_apply_plan_variants():
    rows = _rows()
    assert [r["text"] for r in ho.apply_plan(rows, {"display_drop_from": 2}, 0, None)] == ["q1", "a1"]
    assert [r["text"] for r in ho.apply_plan(rows, {"display_delete": 1}, 0, None)] == ["q1", "q2", "a2"]
    out = ho.apply_plan(rows, {"display_replace": 1}, 0, "new")
    assert out[1]["text"] == "new" and out[1]["edited_at"] and rows[1]["text"] == "a1"
    # offset: daemon indexes are relative to the window it saw
    assert len(ho.apply_plan(rows, {"display_drop_from": 1}, 2, None)) == 3


def _fake_daemon(plan, calls):
    def call(payload):
        calls.append(payload)
        if payload["action"] == "restore":
            return 200, {"ok": True, "session_id": "s0"}
        return 200, {"ok": True, "plan": plan, "busy": False, "session_before": "s0",
                     "session_after": "s1", "message_count_before": 20, "message_count_after": 12}
    return call


def test_run_rewind_writes_log_and_backup(display):
    calls = []
    out = ho.run(display=display, body={"action": "rewind", "target": {"id": "a1"}},
                 call_daemon=_fake_daemon({"display_drop_from": 2}, calls))
    assert calls[0]["target"] == 1 and calls[0]["rows"][0] == {"from": "jason", "at": _rows()[0]["at"], "text": "q1"}
    assert out["display_rows_before"] == 4 and out["display_rows_after"] == 2
    assert out["message_count_after"] == 12
    assert [r["text"] for r in ho.read_rows(display.log_path)] == ["q1", "a1"]
    assert len(ho.read_rows(display.backup_path)) == 4


def test_run_preview_never_writes(display):
    before = display.log_path.read_text()
    out = ho.run(display=display, body={"action": "preview", "op": "rewind", "target": {"id": "u1"}},
                 call_daemon=_fake_daemon({"display_drop_from": 0, "resend": True}, []))
    assert out["display_rows_dropped"] == 4 and out["resend"] is True
    assert display.log_path.read_text() == before


def test_run_daemon_error_propagates_without_write(display):
    before = display.log_path.read_text()
    with pytest.raises(ho.HistoryOpError) as e:
        ho.run(display=display, body={"action": "delete", "target": {"id": "u1"}},
               call_daemon=lambda p: (409, {"error": "Alice is mid-turn"}))
    assert e.value.status == 409 and display.log_path.read_text() == before


def test_run_display_failure_rolls_back_daemon(display, monkeypatch):
    calls = []

    def boom(**kw):
        raise ho.HistoryOpError(409, "chat changed while rewinding; try again")

    monkeypatch.setattr(display, "apply", boom)
    with pytest.raises(ho.HistoryOpError):
        ho.run(display=display, body={"action": "rewind", "target": {"id": "a1"}},
               call_daemon=_fake_daemon({"display_drop_from": 2}, calls))
    assert calls[-1] == {"action": "restore"}


def test_apply_refuses_if_log_changed(display):
    with open(display.log_path, "a") as fh:
        fh.write(json.dumps({"from": "alice", "at": "x", "text": "late"}) + "\n")
    with pytest.raises(ho.HistoryOpError) as e:
        display.apply(plan={"display_drop_from": 1}, offset=0, index=0, count=4, text=None)
    assert e.value.status == 409


def test_restore_round_trip(display):
    ho.run(display=display, body={"action": "delete", "target": {"id": "u1"}},
           call_daemon=_fake_daemon({"display_delete": 0}, []))
    assert len(ho.read_rows(display.log_path)) == 3
    out = ho.run(display=display, body={"action": "restore"}, call_daemon=_fake_daemon({}, []))
    assert out["restored"] and len(ho.read_rows(display.log_path)) == 4
