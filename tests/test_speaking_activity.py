"""The live status line's daemon side: turn lifecycle, jobs, failures and,
above all, what may never show.

Drives a real SpeakingDaemon with a fake Signal client and a fake SDK stream;
no model, no network.
"""

from __future__ import annotations

import asyncio
import json
import os
import time

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    ResultMessage,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from alice_speaking import _dispatch
from alice_speaking import daemon as daemon_module
from alice_speaking.daemon import SpeakingDaemon
from alice_speaking.domain.principals import AddressBook, PrincipalChannel, PrincipalRecord
from alice_speaking.internal import SurfaceEvent, activity
from alice_speaking.internal.activity import ActivityTracker, Origin, TextFilter
from alice_speaking.internal.background_task import BackgroundTaskCompleteEvent
from alice_speaking.transports import ChannelRef
from alice_speaking.transports.signal import SignalEvent
from alice_speaking.infra.signal_rpc import SignalEnvelope
from tests.test_daemon import FakeSignal

JASON, KATIE = "+15550000001", "+15550000002"
OWN = Origin("Answering you on Signal", detail=True, steps=True)


def _doc(path) -> dict:
    return json.loads(path.read_text())


def _everything(doc: dict) -> str:
    return json.dumps(doc, ensure_ascii=False)


# ── the tracker ──────────────────────────────────────────────────────


@pytest.fixture
def tracker(tmp_path):
    t = ActivityTracker(tmp_path / "activity.json", owner="Jason", names=["katie", "Mike"])
    t.start()
    t.flush()
    return t


def test_turn_lifecycle(tracker):
    assert _doc(tracker.path)["state"] == "idle"
    tracker.begin_turn("t1", OWN)
    tracker.flush()
    doc = _doc(tracker.path)
    assert doc["state"] == "working" and doc["idle_since"] is None
    assert doc["turn"]["base"] == "Answering you on Signal" and doc["turn"]["step"] is None

    tracker.tool_start("a", "Bash", {"command": "curl x", "description": "Check the power readings"})
    tracker.flush()
    assert _doc(tracker.path)["turn"]["step"] == "Checking the power readings"
    tracker.tool_end("a")
    tracker.flush()
    assert _doc(tracker.path)["turn"]["step_ended_at"] is not None
    tracker.tool_start("b", "mcp__alice__append_note", {"text": "x"})
    tracker.flush()
    assert _doc(tracker.path)["turn"]["step"] == "Writing a note"
    assert _doc(tracker.path)["turn"]["step_ended_at"] is None

    tracker.end_turn("someone-elses-turn")
    assert tracker._turn is not None
    tracker.end_turn("t1")
    tracker.flush()
    doc = _doc(tracker.path)
    assert (doc["state"], doc["turn"]) == ("idle", None) and doc["idle_since"]


def test_parallel_tools_show_the_one_still_running(tracker):
    tracker.begin_turn("t", OWN)
    tracker.tool_start("a", "Bash", {"description": "Check the power readings"})
    tracker.tool_start("b", "Read", {"file_path": "/etc/passwd"})
    tracker.tool_end("b")
    tracker.flush()
    turn = _doc(tracker.path)["turn"]
    assert (turn["step"], turn["step_ended_at"]) == ("Checking the power readings", None)


def test_jobs_outlive_the_turn(tracker):
    tracker.begin_turn("t", OWN)
    tracker.job_start("bg-1", "Fix the mini-split firmware", started_at=100.0)
    tracker.end_turn("t")
    tracker.flush()
    doc = _doc(tracker.path)
    assert doc["state"] == "working" and doc["turn"] is None
    assert doc["jobs"] == [{"text": "Fixing the mini-split firmware", "since": 100.0}]
    assert "bg-1" not in _everything(doc)
    tracker.job_end("bg-1")
    tracker.flush()
    assert _doc(tracker.path)["state"] == "idle"
    assert tracker.origin_of_finished_job("bg-1").base == (
        "Reviewing finished work: Fix the mini-split firmware"
    )


def test_restart_replaces_what_a_crash_left_behind(tracker):
    tracker.begin_turn("t", OWN)
    tracker.job_start("bg-1", "Fix the mini-split firmware")
    tracker.flush()
    assert _doc(tracker.path)["state"] == "working"  # and then it dies
    again = ActivityTracker(tracker.path, owner="Jason")
    again.start()
    again.flush()
    doc = _doc(tracker.path)
    assert (doc["state"], doc["turn"], doc["jobs"]) == ("idle", None, [])
    # A job from before the restart is unknown, so nothing about it shows.
    assert again.origin_of_finished_job("bg-1") == activity.job_origin(None)


def test_stop_says_stopped_and_ends_the_heartbeat(tracker):
    tracker.begin_turn("t", OWN)
    tracker.stop()
    assert _doc(tracker.path)["state"] == "stopped" and _doc(tracker.path)["turn"] is None
    old = time.time() - 100
    os.utime(tracker.path, (old, old))
    tracker.beat()
    tracker.flush()
    assert tracker.path.stat().st_mtime == pytest.approx(old, abs=1)


def test_beat_refreshes_without_rewriting(tracker):
    before = tracker.path.read_bytes()
    inode = tracker.path.stat().st_ino
    old = time.time() - 100
    os.utime(tracker.path, (old, old))
    tracker.beat()
    tracker.flush()
    assert time.time() - tracker.path.stat().st_mtime < 10
    assert (tracker.path.read_bytes(), tracker.path.stat().st_ino) == (before, inode)
    tracker.path.unlink()
    tracker.beat()
    tracker.flush()
    assert tracker.path.read_bytes() == before


def test_failed_write_never_leaves_old_activity_looking_fresh(tracker, monkeypatch):
    tracker.begin_turn("t", OWN)
    tracker.flush()
    old = time.time() - 100
    os.utime(tracker.path, (old, old))
    real = ActivityTracker._write

    def full(self, data):
        raise OSError("disk full")

    monkeypatch.setattr(ActivityTracker, "_write", full)
    tracker.end_turn("t")
    tracker.beat()
    tracker.flush()
    assert time.time() - tracker.path.stat().st_mtime > 50, "stale 'working' must stay stale"
    monkeypatch.setattr(ActivityTracker, "_write", real)
    tracker.beat()
    tracker.flush()
    assert _doc(tracker.path)["state"] == "idle"


def test_slow_disk_never_holds_up_the_caller(tracker, monkeypatch):
    monkeypatch.setattr(ActivityTracker, "_write", lambda self, data: time.sleep(1.0))
    t0 = time.monotonic()
    tracker.begin_turn("t", OWN)
    for i in range(50):
        tracker.tool_start(str(i), "Bash", {"description": "Check the power readings"})
        tracker.tool_end(str(i))
    tracker.end_turn("t")
    assert time.monotonic() - t0 < 0.5


def test_errors_are_swallowed(tracker, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("no")

    monkeypatch.setattr(ActivityTracker, "_publish", boom)
    tracker.begin_turn("t", OWN)
    tracker.tool_start("a", "Bash", {"description": "Check the power readings"})
    tracker.tool_end("a")
    tracker.job_start("h", "Fix it now")
    tracker.job_end("h")
    tracker.end_turn("t")
    tracker.stop()


# ── the text filter ──────────────────────────────────────────────────

FILTER = TextFilter(owner="Jason", names=["katie", "Mike", "2026-10-22-151523-person"])


@pytest.mark.parametrize(
    "raw,shown",
    [
        ("Check the power readings", "Checking the power readings"),
        ("Read Jason's dashboards", "Reading your dashboards"),
        ("Check PR #1091 CI status", "Checking PR CI status"),
        ("Merge the fix and update the console", "Merging the fix and updating the console"),
        ("MUD: quest tidy-up", "Working on MUD: quest tidy-up"),
        ("CozyHem: show ecobee sensor temps", "Working on CozyHem: show ecobee sensor temps"),
    ],
)
def test_safe_descriptions(raw, shown):
    label = FILTER.clean(raw)
    assert label and activity.doing(label) == shown


@pytest.mark.parametrize(
    "raw",
    [
        None, 7, "", "Check", "x" * 300, "Check this\nand that",
        # commands, paths, files, ids, hosts
        "Run git status in the repo", "Read /home/alice/notes", "Check notes.md for typos",
        "Look at `docker ps`", "Check bg-04747d2bbd68 progress", "Run tests --verbose",
        "Check commit 4fc7c59ab status", "Call 15555550100 back", "Ping 10.20.30.177 again",
        "Check the send_message tool", "Set FOO=bar for tests",
        # people, whoever they are
        "Check Katie's calendar", "Reply to katie", "Ask Mike about Plex", "Check Mike-related todos",
        "Look up what Jase is carrying", "Carol laptop setup", "Find Dr Smith's number",
        # sensitive topics and message text
        "Book the therapist", "Find marriage papers", "Check the tinsel order", "Check the bank balance", "Read the API token",
        "Find the last message", "Check what she said", "Plan the birthday dinner",
        "Fix the group behaviour", 'Send "see you at six"',
    ],
)
def test_unsafe_descriptions_are_dropped(raw):
    assert FILTER.clean(raw) is None


def test_long_text_is_cut_at_a_word():
    label = FILTER.clean("Check " + "the power readings in every room " * 5)
    assert label and len(label) <= activity.MAX_TEXT and label.endswith("…")


def test_tool_phrases_never_name_the_tool_or_its_input():
    secret = {"command": "cat /etc/shadow", "file_path": "/etc/shadow", "message": "psst",
              "recipient": "katie", "query": "divorce lawyer", "prompt": "do it"}
    for name in [*activity._TOOL_PHRASES, "mcp__alice__send_message", "SomeNewTool"]:
        step = activity.describe_tool(name, secret, OWN, FILTER)
        assert step is None or step in activity._TOOL_PHRASES.values()
        assert activity.describe_tool(name, secret, activity.OTHER, FILTER) is None


# ── where turns come from (real daemon) ──────────────────────────────


@pytest.fixture
def daemon(cfg, monkeypatch):
    (cfg.mind_dir / "personae.yml").write_text("agent: {name: Alice}\nuser: {name: Jason}\n")
    (cfg.mind_dir / "cortex-memory" / "people").mkdir(parents=True)
    (cfg.mind_dir / "cortex-memory" / "people" / "junie.md").write_text("")
    cfg.speaking["cue_runner"] = {"enabled": False}
    monkeypatch.setattr(daemon_module, "SignalClient", lambda **kw: FakeSignal())
    d = SpeakingDaemon(cfg)
    d.address_book = AddressBook([
        PrincipalRecord("jcronq", "Jason", [PrincipalChannel("signal", JASON)]),
        PrincipalRecord("katie", "Katie", [PrincipalChannel("signal", KATIE)]),
    ])
    d.seen = []

    def fake_query(**kwargs):
        async def stream():
            tool = ToolUseBlock(id="tu1", name="Bash", input={
                "command": "cat /secret/katie.txt", "description": "Check the power readings"})
            yield AssistantMessage(content=[tool], model="m")
            d._activity.flush()
            d.seen.append(_doc(d._activity.path))
            yield UserMessage(content=[ToolResultBlock(tool_use_id="tu1", content="ok")])
            yield ResultMessage(
                subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
                num_turns=1, session_id="s", usage={"input_tokens": 1}, result="")

        return stream()

    monkeypatch.setattr("kernels.anthropic.kernel.query", fake_query)
    return d


def _signal(d, source, name, **env):
    ev = SignalEvent(
        envelope=SignalEnvelope(timestamp=1, source=source, body="private words", **env),
        sender_name=name,
    )
    asyncio.run(_dispatch.handle_signal(_dispatch.DaemonContext(d), [ev]))
    d._activity.flush()


def _surface(d, body):
    path = d.cfg.mind_dir / "inner" / "surface" / "s.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    asyncio.run(_dispatch.handle_surface(_dispatch.DaemonContext(d), SurfaceEvent(path=path)))
    d._activity.flush()


def _chat(front="", text="how is it going"):
    return (
        f"---\ntype: status-chat\n{front}---\n\n# Jason sent a message on the Chat tab\n\n"
        f"His new message:\n{text}\n\nAttachments (Read them):\n  none\n"
    )


def _assert_private(d, base="In another conversation"):
    doc = d.seen[-1]
    assert doc["turn"]["base"] == base
    assert doc["turn"]["step"] is None
    assert "power" not in _everything(doc)
    for name in ("Katie", "katie", KATIE, "private words", "Friend"):
        assert name not in _everything(doc)


def test_owner_on_signal_gets_the_detail(daemon):
    _signal(daemon, JASON, "Jason")
    turn = daemon.seen[-1]["turn"]
    assert turn["base"] == "Answering you on Signal"
    assert turn["step"] == "Checking the power readings"
    assert "secret" not in _everything(daemon.seen[-1])
    assert _doc(daemon._activity.path)["state"] == "idle"


def test_katie_on_signal_is_another_conversation(daemon):
    _signal(daemon, KATIE, "Katie")
    _assert_private(daemon)


def test_somebody_calling_themselves_jason_is_not_the_owner(daemon):
    _signal(daemon, "+15559999999", "Jason")
    _assert_private(daemon)


def test_group_chat_is_another_conversation_even_when_the_owner_writes(daemon):
    _signal(daemon, JASON, "Jason", group_id="GROUP==")
    _assert_private(daemon)


def test_console_chat_is_the_owner(daemon):
    _surface(daemon, _chat())
    turn = daemon.seen[-1]["turn"]
    assert (turn["base"], turn["step"]) == ("Answering you in the chat", "Checking the power readings")
    assert daemon._activity_origin is None


@pytest.mark.parametrize("front", [
    "chat_thread: katie\nprincipal: katie\n",
    "input: voice\nvoice_mode: fireside\n",
    "input: voice\nspeaker: jason\nvoice_mode: fireside\n",
    "input: voice\nspeaker: jason\nvoice_mode: unheardof\n",
    "input: voice\nspeaker: jason\nvoice_mode: table\n",
    "input: voice\nspeaker: katie\n",
    "input: voice\nspeaker: probably:katie\n",
    "input: voice\nspeaker: multiple\n",
])
def test_other_people_on_the_console_are_private(daemon, front):
    _surface(daemon, _chat(front))
    _assert_private(daemon)


def test_owners_voice_and_an_unsure_voice(daemon):
    _surface(daemon, _chat("input: voice\nspeaker: jason\nvoice_mode: conversation\n"))
    assert daemon.seen[-1]["turn"]["base"] == "Talking with you"
    assert daemon.seen[-1]["turn"]["step"] == "Checking the power readings"
    _surface(daemon, _chat("input: voice\nspeaker: unknown\n"))
    _assert_private(daemon, "Answering a voice message")


def test_cozyhem_messages_have_no_verified_sender(daemon):
    _surface(daemon, _chat(text="[via CozyHem · Nursery] is the heat on?"))
    _assert_private(daemon, "Answering a message from CozyHem")


def test_internal_note_shows_only_fixed_phrases(daemon):
    _surface(daemon, "---\ntype: insight\n---\n\nKatie's private words\n")
    doc = daemon.seen[-1]
    assert doc["turn"]["base"] == "Working through an internal note"
    assert doc["turn"]["step"] == "Running a command"
    assert "power" not in _everything(doc) and "Katie" not in _everything(doc)


@pytest.mark.parametrize("kind,silent,base", [
    ("idle_flush", True, "Tidying up notes"),
    (None, True, "Tidying up memory"),
    ("signal", True, "Tidying up memory"),
    ("emergency", False, "Handling an urgent alert"),
    ("a2a", False, "In another conversation"),
    ("gmail", False, "In another conversation"),
    ("discord", False, "In another conversation"),
    ("something-new", False, "In another conversation"),
    (None, False, "In another conversation"),
])
def test_other_turn_kinds(daemon, kind, silent, base):
    daemon._current_turn_kind = kind
    # Discord nicknames and email senders can claim any name.
    daemon._current_principal_display_name = "Jason"
    origin = activity.origin_for(daemon, silent=silent)
    assert (origin.base, origin.detail) == (base, False)


def test_mud_owner_and_others(daemon):
    daemon._current_turn_kind = "modern-mud"
    daemon._current_principal_display_name = "Jason"
    assert activity.origin_for(daemon) == Origin("Answering you in the MUD", detail=True, steps=True)
    daemon._current_principal_display_name = "Mike"
    assert activity.origin_for(daemon) == activity.OTHER


def test_failed_turn_ends(daemon, monkeypatch):
    def broken(**kwargs):
        raise RuntimeError("kernel died")

    monkeypatch.setattr("kernels.anthropic.kernel.query", broken)
    _signal(daemon, JASON, "Jason")
    assert _doc(daemon._activity.path)["state"] == "idle"


def test_a_broken_tracker_never_breaks_the_turn(daemon, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("no")

    for name in ("_publish", "_set_step"):
        monkeypatch.setattr(ActivityTracker, name, boom)
    monkeypatch.setattr(activity, "_is_owner", boom)
    _signal(daemon, JASON, "Jason")
    assert len(daemon.seen) == 1  # the turn ran to its tool call and finished


def _run_job(d, monkeypatch, origin, description):
    """Dispatch a job from a turn of ``origin``, finish it, handle its
    completion. Returns the file while it ran."""
    for name in ("record_auto_fix_inflight", "record_auto_fix_task_intake"):
        monkeypatch.setattr(daemon_module.auto_fix_module, name, lambda *a, **k: None)
    monkeypatch.setattr(daemon_module.dispatch_row_module, "_append_dispatch_row", lambda row: None)
    monkeypatch.setattr(daemon_module, "SUBAGENT_STOP_LOG", str(d.cfg.state_dir / "stop.jsonl"))
    monkeypatch.setattr(
        daemon_module.stage_run_client_module, "infer_item_slug", lambda *a, **k: None)

    async def go():
        d._activity.begin_turn("t", origin)
        handle = await d._dispatch_subagent(description, "the brief")
        d._activity.end_turn("t")
        d._activity.flush()
        running = _doc(d._activity.path)
        await d._subagent_tasks[handle]
        d._activity.flush()
        assert _doc(d._activity.path)["jobs"] == []
        ev = BackgroundTaskCompleteEvent(
            handle=handle, description=description, result_text="x", is_error=False,
            channel=ChannelRef(transport="signal", address=JASON, durable=True),
            principal_name="Jason")
        await _dispatch.handle_background_task_complete(_dispatch.DaemonContext(d), ev)
        return running

    return asyncio.run(go())


def test_owners_job_and_its_completion(daemon, monkeypatch):
    running = _run_job(daemon, monkeypatch, OWN, "Fix the mini-split firmware")
    assert [j["text"] for j in running["jobs"]] == ["Fixing the mini-split firmware"]
    turn = daemon.seen[-1]["turn"]
    assert turn["base"] == "Reviewing finished work: Fix the mini-split firmware"


@pytest.mark.parametrize("origin", [activity.OTHER, Origin("Working through an internal note", steps=True)])
def test_somebody_elses_job_stays_private(daemon, monkeypatch, origin):
    running = _run_job(daemon, monkeypatch, origin, "Fix the mini-split firmware")
    assert [j["text"] for j in running["jobs"]] == ["A background job"]
    _assert_private(daemon, "Reviewing a finished background job")
    assert "firmware" not in _everything(daemon.seen[-1])


def test_people_notes_and_the_address_book_supply_names(daemon):
    names = activity.people_names(daemon.cfg.mind_dir, daemon.address_book)
    assert {"junie", "Katie"} <= set(names)
