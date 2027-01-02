"""Inbox-drain stall detector (alice_thinking.inbox_stall)."""

from __future__ import annotations

import json
import os
import pathlib

from alice_thinking import inbox_stall

NOW = 2_000_000_000.0
HOUR = 3600


def _mind(tmp_path: pathlib.Path) -> pathlib.Path:
    mind = tmp_path / "mind"
    (mind / "inner" / "notes" / ".consumed" / "2026-12-14").mkdir(parents=True)
    (mind / "config").mkdir()
    (mind / "config" / "alice.config.json").write_text(
        json.dumps({"memory_worker": {"enabled": False}})
    )
    (mind / "config" / "model.yml").write_text(
        "speaking:\n  enabled: true\nthinking:\n  enabled: true  # and not getting anywhere\n  model: x\n"
    )
    return mind


def _note(mind: pathlib.Path, name: str, age_s: float) -> pathlib.Path:
    p = mind / "inner" / "notes" / name
    p.write_text("---\ntag: x\n---\nbody\n")
    os.utime(p, (NOW - age_s, NOW - age_s))
    return p


def _events(mind: pathlib.Path) -> list[dict]:
    log = mind / "memory" / "events.jsonl"
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text().splitlines()]


def _surfaces(mind: pathlib.Path) -> list[pathlib.Path]:
    d = mind / "inner" / "surface"
    return sorted(d.glob("*-inbox-drain-stall.md")) if d.exists() else []


def test_fresh_inbox_no_alert(tmp_path):
    mind = _mind(tmp_path)
    _note(mind, "2026-12-21-a.md", 10 * 60)
    assert inbox_stall.check(mind, tmp_path / "state", now=NOW) is None
    assert _surfaces(mind) == []
    assert _events(mind) == []


def test_empty_inbox_no_alert(tmp_path):
    mind = _mind(tmp_path)
    assert inbox_stall.check(mind, tmp_path / "state", now=NOW) is None


def test_stale_note_alerts_once_with_drain_status(tmp_path):
    mind = _mind(tmp_path)
    _note(mind, "2026-12-14-old.md", 7 * HOUR)
    _note(mind, "worker-bg-abc-done.json", 1 * HOUR)
    state = tmp_path / "state"

    path = inbox_stall.check(mind, state, now=NOW)
    assert path is not None and path.exists()
    body = path.read_text()
    assert "type: inbox-drain-stall" in body
    assert "2 undrained notes" in body
    assert "2026-12-14-old.md" in body
    assert "- thinking: on\n- memory: off\n" in body
    assert "last `.consumed/` day: 2026-12-14" in body
    ev = _events(mind)
    assert [e["event"] for e in ev] == ["inbox_drain_stalled"]
    assert ev[0]["inbox_count"] == 2

    # Same stall a minute later → suppressed.
    assert inbox_stall.check(mind, state, now=NOW + 60) is None
    assert len(_surfaces(mind)) == 1


def test_realerts_after_24h(tmp_path):
    mind = _mind(tmp_path)
    _note(mind, "old.md", 7 * HOUR)
    state = tmp_path / "state"
    assert inbox_stall.check(mind, state, now=NOW) is not None
    assert inbox_stall.check(mind, state, now=NOW + 25 * HOUR) is not None
    assert len(_events(mind)) == 2


def test_recovery_clears_stamp_and_logs(tmp_path):
    mind = _mind(tmp_path)
    old = _note(mind, "old.md", 7 * HOUR)
    state = tmp_path / "state"
    assert inbox_stall.check(mind, state, now=NOW) is not None
    old.unlink()  # drained
    assert inbox_stall.check(mind, state, now=NOW + 60) is None
    assert not (state / inbox_stall.STAMP_NAME).exists()
    assert [e["event"] for e in _events(mind)] == [
        "inbox_drain_stalled",
        "inbox_drain_recovered",
    ]
    # A later stall alerts again immediately.
    _note(mind, "old2.md", 8 * HOUR)
    assert inbox_stall.check(mind, state, now=NOW) is not None


def test_sm_hint_and_hidden_files_ignored(tmp_path):
    mind = _mind(tmp_path)
    _note(mind, "sm-needs-study-issue912.md", 5 * 24 * HOUR)
    _note(mind, ".gitkeep", 300 * 24 * HOUR)
    _note(mind, "fresh.md", 60)
    count, oldest, _age = inbox_stall.scan_inbox(mind, now=NOW)
    assert count == 1 and oldest.name == "fresh.md"
    assert inbox_stall.check(mind, tmp_path / "state", now=NOW) is None


def _switch(mind: pathlib.Path, *, thinking: bool, memory: bool) -> None:
    (mind / "config" / "model.yml").write_text(f"thinking:\n  enabled: {str(thinking).lower()}\n")
    (mind / "config" / "alice.config.json").write_text(json.dumps({"memory_worker": {"enabled": memory}}))


def test_both_switched_off_is_no_stall(tmp_path):
    mind, state = _mind(tmp_path), tmp_path / "state"
    _note(mind, "old.md", 9 * 24 * HOUR)
    _switch(mind, thinking=False, memory=True)
    assert inbox_stall.check(mind, state, now=NOW) is not None
    _switch(mind, thinking=False, memory=False)
    assert inbox_stall.check(mind, state, now=NOW + 25 * HOUR) is None
    assert len(_surfaces(mind)) == 1
    _switch(mind, thinking=False, memory=True)             # on again and stuck: told at once
    assert inbox_stall.check(mind, state, now=NOW + 26 * HOUR) is not None


def test_job_records_wait_for_thinking_only_if_it_is_on(tmp_path):
    mind, state = _mind(tmp_path), tmp_path / "state"
    _note(mind, "worker-bg-1-done.json", 9 * HOUR)
    _switch(mind, thinking=False, memory=True)
    assert inbox_stall.check(mind, state, now=NOW) is None
    _switch(mind, thinking=True, memory=True)
    assert inbox_stall.check(mind, state, now=NOW) is not None


def test_a_running_jobs_marker_is_no_backlog(tmp_path):
    mind, state = _mind(tmp_path), tmp_path / "state"
    _note(mind, "worker-bg-1.json", 30 * HOUR)
    assert inbox_stall.scan_inbox(mind, now=NOW) == (0, None, None)
    assert inbox_stall.check(mind, state, now=NOW) is None
    _note(mind, "new.md", 1 * HOUR)
    count, oldest, _ = inbox_stall.scan_inbox(mind, now=NOW)
    assert (count, oldest.name) == (1, "new.md")          # and it doesn't hide how old the real notes are
    _note(mind, "worker-bg-1-done.json", 9 * HOUR)        # ended: now both wait to be filed
    assert inbox_stall.scan_inbox(mind, now=NOW)[0] == 3
    assert inbox_stall.check(mind, state, now=NOW) is not None


def test_watchdog_main_runs_stall_check(tmp_path):
    from alice_thinking import watchdog

    mind = _mind(tmp_path)
    _note(mind, "old.md", 10 * 24 * HOUR)  # relative to NOW; real clock is earlier
    os.utime(mind / "inner" / "notes" / "old.md", (1_000_000, 1_000_000))
    state = tmp_path / "state"
    state.mkdir()
    rc = watchdog.main(
        ["--lock", str(state / "thinking.lock"), "--state-dir", str(state), "--mind", str(mind)]
    )
    assert rc == 0
    assert len(_surfaces(mind)) == 1
