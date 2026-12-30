"""What the owner asked for, and tasks that end with their job (made-up data)."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

from alice_forge import job_tasks, task_cli, task_store
from alice_forge.task_store import TaskStore
from status_site.sources import asked, bg_workers
from status_site.sources import running_now as rn

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "apps/alice-console"))
from backend import nav  # noqa: E402

JOB = "bg-0a1b2c3d4e5f"
RUNNING = [{"handle": JOB, "status": "running"}]


@pytest.fixture
def cli(tmp_path, capsys):
    def run(*args, code=0):
        assert task_cli.main(["--root", str(tmp_path / "tasks"), "--json", *args]) == code
        out = capsys.readouterr().out.strip()
        return json.loads(out) if out else None
    return run


def _show(tmp_path, workers=(), now=None):
    rows = asked.collect(tmp_path / "tasks", workers, now=now or asked.epoch(task_store._utc_now_iso()))
    return {r["title"]: r for r in rows}


def test_a_request_through_its_states(cli, tmp_path):
    tid = cli("request", "add", "--title", "Water the beds", "--words", "please", "--will-have", "Wet beds")["id"]
    assert _show(tmp_path)["Water the beds"]["state"] == "not_started"
    cli("request", "move", tid, "working", "--job", JOB)
    assert _show(tmp_path, RUNNING)["Water the beds"]["state"] == "working"
    assert _show(tmp_path)["Water the beds"]["state"] == "paused"  # no job runs
    cli("request", "note", tid, "The valves answer.", "--left", "One night")
    cli("request", "move", tid, "written", "--link", "https://github.com/example/garden/pull/1")
    row = _show(tmp_path)["Water the beds"]
    assert (row["state"], row["words"], row["will_have"], row["left"]) == ("written", "please", "Wet beds", "One night")
    assert "The valves answer." in [s["text"] for s in row["steps"]]
    assert row["links"] == ["https://github.com/example/garden/pull/1"]
    cli("request", "move", tid, "live", "--left", "")
    row = _show(tmp_path)["Water the beds"]
    assert row["state"] == "live" and row["left"] == ""
    assert not _show(tmp_path, now=row["changed_at"] + asked.SHOW_LIVE_S)
    cli("request", "move", tid, "working", code=3)


def test_the_job_is_also_found_in_the_reason_of_a_step(tmp_path):
    store = TaskStore(tmp_path / "tasks")
    tid = store.create(title="t", tags=[task_store.REQUEST_TAG]).id
    store.update(tid, status="selected")
    store.update(tid, status="building", reason=f"in work: {JOB}")
    row = _show(tmp_path, RUNNING)["t"]
    assert row["state"] == "working" and JOB not in json.dumps(row["steps"])


@pytest.mark.parametrize("args", [
    ["add", "--title", f"Job {JOB}"], ["add", "--title", "x", "--words", "see task-0001"],
    ["add", "--title", "x", "--link", "http://10.0.0.1/"], ["add", "--title", "x", "--job", "nope"],
])
def test_what_he_must_not_see_is_refused_before_writing(cli, tmp_path, args):
    cli("request", *args, code=5)
    assert not _show(tmp_path)


def test_request_commands_leave_other_tasks_alone(cli, tmp_path):
    tid = TaskStore(tmp_path / "tasks").create(title="other").id
    cli("request", "move", tid, "live", code=5)
    cli("request", "note", tid, "a line", code=5)


def test_times_python_310_does_not_read():
    want = asked.epoch("2026-01-02T10:00:00-05:00")
    assert want and asked.epoch("2026-01-02T10:00:00-0500") == asked.epoch("2026-01-02T15:00:00Z") == want
    assert asked.epoch("junk") is None


# ── tasks that mirror a job ─────────────────────────────────────────


def _job_task(root, title="Fix it", extra=(), status="building"):
    store = TaskStore(root)
    tid = store.create(title=title, tags=[task_store.JOB_TAG, *extra]).id
    for s in ("selected", "building", "reviewing"):
        store.update(tid, status=s)
        if s == status:
            break
    return tid


def _logs(tmp_path, starts, stops=()):
    for name, rows in (("start", starts), ("stop", stops)):
        (tmp_path / f"{name}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    return {"start_log": tmp_path / "start.jsonl", "stop_log": tmp_path / "stop.jsonl"}


def _pair(tid, call="toolu_1", handle=JOB, ts=100.0, exact=True, desc="Fix it"):
    daemon = {"ts": ts, "tool_call_id": handle, "handle": handle, "task_id": None, "description": desc}
    if exact:
        daemon["tool_use_id"] = call
    return [daemon, {"ts": ts + 0.5, "tool_call_id": call, "task_id": tid, "description": desc}]


@pytest.mark.parametrize("worker,status,merge", [
    ({"outcome": "done", "pr_urls": ["https://github.com/example/garden/pull/2"]}, "done",
     "https://github.com/example/garden/pull/2"),
    ({"outcome": "done", "pr_urls": []}, "done", None),
    ({"outcome": "failed"}, "rejected", None),
    ({"outcome": "cancelled"}, "rejected", None),
    ({"outcome": "cut_off"}, "rejected", None),
    ({"status": "running"}, "building", None),
])
def test_a_task_ends_with_its_job(tmp_path, worker, status, merge):
    root = tmp_path / "tasks"
    tid = _job_task(root)
    logs = _logs(tmp_path, _pair(tid))
    job_tasks.close_ended(root, [{"handle": JOB, "status": "finished", **worker}], **logs)
    task = TaskStore(root).load(tid)
    assert (task.status, task.merge_ref) == (status, merge)
    assert [t["status"] for t in TaskStore(root).list()] == [status]


def test_only_the_jobs_own_untouched_task_is_closed(tmp_path):
    root = tmp_path / "tasks"
    taken = _job_task(root, status="reviewing")
    his = _job_task(root, extra=[task_store.REQUEST_TAG])
    old = _job_task(root)
    logs = _logs(tmp_path, [*_pair(taken, "a", "bg-aaaaaaaa"), *_pair(his, "b", "bg-bbbbbbbb"),
                            *_pair(old, "c", "bg-cccccccc", exact=False)])
    assert job_tasks.close_ended(root, [], **logs) == []


def test_a_helper_inside_a_session_ends_too_but_not_an_old_one(tmp_path):
    root = tmp_path / "tasks"
    old, new = _job_task(root), _job_task(root)
    logs = _logs(tmp_path, [
        {"ts": 50, "tool_call_id": "old", "task_id": old}, *_pair("task-9999", ts=100),
        {"ts": 150, "tool_call_id": "new", "task_id": new},
    ], [{"tool_call_id": c, "event": "subagent_stop", "exit_status": "ok"} for c in ("old", "new")])
    assert job_tasks.close_ended(root, [], **logs) == [new]


def test_script_lists_and_only_apply_closes(tmp_path, capsys):
    root = tmp_path / "mind" / "tasks"
    over, runs, unclear = (_job_task(root, t) for t in ("Over", "Runs", "Unclear"))
    plain = TaskStore(root).create(title="Mine").id
    TaskStore(root).update(plain, status="selected")
    TaskStore(root).update(plain, status="building")
    logs = _logs(tmp_path, [
        *_pair(over, "a", "bg-aaaaaaaa", ts=100, exact=False, desc="Over"),
        *_pair(runs, "b", JOB, ts=200, exact=False, desc="Runs"),
        {"ts": 300, "tool_call_id": "c", "task_id": unclear, "description": "Unclear"},
    ], [{"tool_call_id": "bg-aaaaaaaa", "event": "subagent_stop", "exit_status": "ok"},
        {"tool_call_id": "c", "event": "subagent_reaped", "reaped_reason": "session_end"}])
    argv = ["--root", str(root), "--start-log", str(logs["start_log"]), "--stop-log", str(logs["stop_log"])]
    assert job_tasks.main(argv) == 2  # no job list: refuse
    (root.parent / "state").mkdir()
    (root.parent / "state" / "workers.json").write_text(json.dumps({"workers": RUNNING}))
    before = (root / "index.jsonl").read_text()
    assert job_tasks.main(argv) == 0
    out = capsys.readouterr().out
    assert "Would close: 1" in out and "Stay open: 2" in out and "Mine" in out.split("Not registered")[1]
    assert (root / "index.jsonl").read_text() == before
    assert job_tasks.main([*argv, "--apply"]) == 0
    assert {t["title"]: t["status"] for t in TaskStore(root).list()} == {
        "Over": "done", "Runs": "building", "Unclear": "building", "Mine": "building"}


@pytest.mark.parametrize("exact", [True, False])
def test_a_job_and_its_task_show_once(exact):
    assert rn.open_dispatches_by_task(_pair("task-0001", exact=exact), []) == {}
    # A helper with no such job is still a running agent.
    assert rn.open_dispatches_by_task(_pair("task-0001")[1:], [])


# ── what a job says ─────────────────────────────────────────────────


def test_journal_holds_back_the_report_and_passes_plain_lines(tmp_path):
    from alice_speaking.internal.activity import ActivityTracker, Origin
    from alice_speaking.internal.job_journal import JobJournal
    from alice_speaking.internal.worker_state import WorkerStateFile

    tracker = ActivityTracker(tmp_path / "activity.json", owner="Jason", names=["Marta"])
    state = WorkerStateFile(tmp_path / "workers.json")

    def said(origin, *texts):
        tracker.begin_turn("t", origin)
        tracker.job_start(JOB, "Fix the pump")
        state.start(JOB, "Fix the pump")
        tracker.end_turn("t")
        journal = JobJournal(JOB, state, readable=lambda t: tracker.journal_line(JOB, t))

        async def go():
            for t in texts:
                await journal.on_text(t)
                await journal.on_tool_use("Bash", {"command": "x"}, "1")
            await journal.on_text("Now the final report is here.")
        asyncio.run(go())
        tracker.job_end(JOB)
        tracker.flush()
        return bg_workers.running(state.read()["workers"])[0]

    own = said(Origin("Answering you", detail=True), "Both pumps answer. See `/srv/pump.py` for it.",
               "Marta wants it by noon.", "The password is hunter2.", "Now the second run for Jason.")
    assert [p["text"] for p in own["progress"]] == ["Now the second run for you.", "Both pumps answer."]
    other = said(Origin("In another conversation"), "Both pumps answer.")
    assert other["progress"] == [] and other["last_active_at"]


def test_activity_view_joins_requests_and_jobs():
    snap = {"sections": {"in_flight": {
        "asked": [{"id": "task-0001", "title": "Water", "state": "working", "jobs": [JOB], "asked_at": 1,
                   "links": ["https://github.com/example/garden/pull/1", "javascript:alert(1)"],
                   "steps": [{"at": 2, "text": "Work began"}, "junk"]}, {"state": "??"},
                  {"id": "task-0002", "title": "Later", "state": "not_started", "jobs": [JOB]}],
        "workers": [{"handle": JOB, "title": "The pump job", "started_at": 1, "progress": [{"at": 3, "text": "It runs."}]}],
    }}}
    a = nav.activity_view(snap, now=10)
    row, later = a["asked"]
    assert later["job"] is None
    assert row["job"]["title"] == "The pump job" and row["steps"] == [{"at": 2.0, "text": "Work began"}]
    assert [x["url"] for x in row["links"]] == ["https://github.com/example/garden/pull/1"]
    assert a["workers"][0]["asked"] == ["Water"]
    assert nav.activity_view({})["asked"] is None  # an older status site
