"""Speaking on pi: resume the real pi session across restarts, and never
lose a cut-off request silently.

Fakes only — a fake ``pi`` (Python, via ``ALICE_PI_BIN``) that keeps
session files the way pi does (``<ts>_<uuid>.jsonl`` under
``--session-dir``), stub daemon objects, temp dirs. No live model, no
live Alice, no load.

Covers:
(a) session resume
  - turn 1 starts fresh and persists the pi session id; after a
    "restart" (new runner, id read from session.json and validated
    against pi's session dir) turn 2 passes ``--session <id>`` and
    carries no bootstrap preamble;
  - missing / stale transcript → fresh session + turn_log preamble;
  - pi rejecting the id ("No session found") → one fresh retry;
  - the daemon's boot check uses pi's session dir, not Claude's.
(b) cut-off requests
  - hard kill mid-turn + messages queued behind it (main queue and the
    Signal inbox) → interrupted turn-log entries + next-turn notice +
    one wake surface at the next startup;
  - the stall watchdog (#988) → turn tagged ``stalled`` and the next
    turn is told "this request was cut off: <message>";
  - a turn that finishes clears its journal record.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import stat
import sys
import time
import types
from typing import Any

import pytest

from alice_speaking import _dispatch as dispatch_mod
from alice_speaking import turn_runner as tr_mod
from alice_speaking.daemon import SpeakingDaemon
from alice_speaking.domain import session_state
from alice_speaking.domain.turn_log import (
    Turn,
    TurnLog,
    new_turn,
    render_for_prompt,
)
from alice_speaking.internal.inbound_journal import (
    REASON_RESTART_QUEUED,
    REASON_RESTART_RUNNING,
    InboundJournal,
    JournaledQueue,
    describe_event,
    recover,
    write_cut_off_surface,
)
from alice_speaking.pipeline import compaction as compaction_module
from alice_speaking.transports.base import ChannelRef, InboundMessage, Principal
from alice_speaking.transports.cli import CLIEvent
from alice_speaking.transports.signal import SignalEvent, SignalTransport
from core.config.model import BackendSpec
from core.events import CapturingEmitter
from core.sdk_compat import looks_like_missing_session
from kernels.pi import kernel as pi_kernel_mod
from kernels.pi.kernel import PiKernel, pi_session_exists
from tests.session_import_fixtures import ClaudeSession, garden


# ---------------------------------------------------------------------------
# Fake pi that keeps session files like the real one


_FAKE_PI = r'''
import json, os, pathlib, sys, time, uuid

argv = sys.argv[1:]
def opt(name):
    return argv[argv.index(name) + 1] if name in argv else None

rec = pathlib.Path(os.environ["FAKE_PI_RECORD"])
stdin = sys.stdin.read()
runs = json.loads(rec.read_text()) if rec.exists() else []
runs.append({"argv": argv, "stdin": stdin})
rec.write_text(json.dumps(runs))

sdir = pathlib.Path(opt("--session-dir"))
want = opt("--session")
if want:
    if os.environ.get("FAKE_PI_REJECT") or not list(sdir.glob(f"*_{want}.jsonl")):
        print(f"No session found matching '{want}'", file=sys.stderr)
        sys.exit(1)
    sid = want
else:
    sid = str(uuid.uuid4())
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / f"2026-12-19T00-00-00-000Z_{sid}.jsonl").write_text(
        json.dumps({"type": "session", "id": sid}) + "\n")

def emit(ev):
    print(json.dumps(ev), flush=True)

emit({"type": "session", "version": 3, "id": sid, "cwd": "/tmp"})
emit({"type": "agent_start"})
if os.environ.get("FAKE_PI_MODE") == "silent":
    time.sleep(120)
emit({"type": "message_end", "message": {"role": "assistant",
      "content": [{"type": "text", "text": "ok"}],
      "usage": {"input": 10, "output": 1, "cacheRead": 0, "cacheWrite": 0, "totalTokens": 11},
      "timestamp": 1777599884167}})
emit({"type": "agent_end", "messages": []})
'''


@pytest.fixture
def fake_pi(tmp_path, monkeypatch):
    script = tmp_path / "fake-pi"
    script.write_text(f"#!{sys.executable}\n" + _FAKE_PI)
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    record = tmp_path / "runs.json"
    monkeypatch.setenv("ALICE_PI_BIN", str(script))
    monkeypatch.setenv("FAKE_PI_RECORD", str(record))
    monkeypatch.setenv("ALICE_PI_SESSION_DIR", str(tmp_path / "sessions"))
    monkeypatch.delenv("FAKE_PI_REJECT", raising=False)
    monkeypatch.delenv("FAKE_PI_MODE", raising=False)
    monkeypatch.setattr(pi_kernel_mod, "ensure_pi_models_json", lambda emit=None: None)
    monkeypatch.setattr(PiKernel, "_discover_mcp_tools", lambda self: [])
    monkeypatch.setattr(tr_mod.TurnRunner, "_log_pre_turn_hygiene", lambda self: None)

    def runs() -> list[dict]:
        return json.loads(record.read_text()) if record.exists() else []

    return runs


def _runner(tmp_path: pathlib.Path, speaking: dict | None = None) -> tr_mod.TurnRunner:
    cfg = types.SimpleNamespace(
        speaking={"turn_stall_seconds": 1, "turn_tool_stall_seconds": 2, **(speaking or {})},
        work_dir=tmp_path,
        mind_dir=tmp_path,
    )
    return tr_mod.TurnRunner(
        cfg=cfg,
        events=CapturingEmitter(),
        turns=TurnLog(tmp_path / "turns.jsonl"),
        mcp_servers={},
        custom_tool_names=[],
        session_path=tmp_path / "session.json",
        summary_path=tmp_path / "context-summary.md",
        compaction=compaction_module.CompactionTrigger(),
        turn_did_send_getter=lambda: True,
        current_reply_channel_getter=lambda: None,
        backend=BackendSpec(backend="pi", model="fake/model", harness="pi-mono"),
        skills_cwd=tmp_path,
    )


def _restart(tmp_path: pathlib.Path) -> tr_mod.TurnRunner:
    """A fresh process: new runner, session id loaded the daemon's way."""
    runner = _runner(tmp_path)
    persisted = session_state.read(tmp_path / "session.json")
    stub = types.SimpleNamespace(
        _model_config=types.SimpleNamespace(speaking=runner._backend),
        _skills_cwd=tmp_path,
    )
    if persisted and SpeakingDaemon._persisted_session_exists(stub, persisted.session_id):
        runner.session_id = persisted.session_id
    return runner


def _log_turn(runner: tr_mod.TurnRunner, inbound: str, outbound: str) -> None:
    runner._turns.append(
        Turn(ts=1.0, sender_number="+1", sender_name="jason", inbound=inbound, outbound=outbound)
    )


# ---------------------------------------------------------------------------
# (a) session resume


@pytest.mark.asyncio
async def test_restart_resumes_real_pi_session(fake_pi, tmp_path) -> None:
    runner = _runner(tmp_path)
    await runner.run_turn("first", turn_id="t1", outbound_recipient=None)
    [run1] = fake_pi()
    assert "--session" not in run1["argv"]
    sid = session_state.read(tmp_path / "session.json").session_id
    assert pi_session_exists(sid)
    _log_turn(runner, "first", "hello")

    runner = _restart(tmp_path)
    assert runner.session_id == sid
    runner.prime_bootstrap_preamble()  # daemon start: no-op with a session
    await runner.run_turn("second", turn_id="t2", outbound_recipient=None)
    run2 = fake_pi()[-1]
    assert run2["argv"][run2["argv"].index("--session") + 1] == sid
    # Resumed transcript carries the history — no turn_log preamble.
    assert run2["stdin"] == "second"
    assert runner._events.of_kind("pi_session_resume")


@pytest.mark.asyncio
async def test_stale_session_falls_back_to_fresh_with_preamble(fake_pi, tmp_path) -> None:
    session_state.write(tmp_path / "session.json", "gone-1234")
    runner = _restart(tmp_path)
    assert runner.session_id is None  # boot check rejected it
    _log_turn(runner, "earlier question", "earlier answer")
    await runner.run_turn("now", turn_id="t", outbound_recipient=None)
    [run] = fake_pi()
    assert "--session" not in run["argv"]
    assert "earlier question" in run["stdin"] and run["stdin"].endswith("now")

    # Stale mid-process too (transcript purged between turns).
    for f in (tmp_path / "sessions").iterdir():
        f.unlink()
    await runner.run_turn("again", turn_id="t2", outbound_recipient=None)
    run = fake_pi()[-1]
    assert "--session" not in run["argv"]
    assert "earlier question" in run["stdin"]
    assert runner._events.of_kind("pi_session_stale")


@pytest.mark.asyncio
async def test_rejected_session_retries_fresh(fake_pi, tmp_path, monkeypatch) -> None:
    runner = _runner(tmp_path)
    await runner.run_turn("first", turn_id="t1", outbound_recipient=None)
    _log_turn(runner, "first", "hello")
    monkeypatch.setenv("FAKE_PI_REJECT", "1")
    runner = _restart(tmp_path)
    assert runner.session_id
    runner.note_interrupted([{"sender_name": "jason", "text": "lost one", "reason": "stalled"}])
    await runner.run_turn("second", turn_id="t2", outbound_recipient=None)
    rejected, retry = fake_pi()[-2:]
    assert "--session" in rejected["argv"]
    assert "--session" not in retry["argv"]
    assert "first" in retry["stdin"]  # bootstrap preamble on the retry
    assert "this request was cut off: lost one" in retry["stdin"]
    assert runner._events.of_kind("session_resume_failed")


@pytest.mark.asyncio
async def test_switch_from_claude_goes_on_with_its_session(fake_pi, tmp_path, monkeypatch) -> None:
    """The model was switched and the daemon restarted: session.json holds a
    Claude session id. Its history is imported, so no preamble is needed."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    garden(str(tmp_path)).save(tmp_path / "claude")
    session_state.write(tmp_path / "session.json", "claude-1")
    runner = _restart(tmp_path)
    assert runner.session_id == "claude-1"
    _log_turn(runner, "earlier question", "earlier answer")
    await runner.run_turn("now", turn_id="t", outbound_recipient=None)
    [run] = fake_pi()
    pi_id = run["argv"][run["argv"].index("--session") + 1]
    assert pi_id != "claude-1" and pi_session_exists(pi_id)
    assert run["stdin"] == "now"
    assert session_state.read(tmp_path / "session.json").session_id == pi_id
    assert len(runner._events.of_kind("session_imported")) == 1


@pytest.mark.asyncio
async def test_failed_import_falls_back_to_the_preamble(fake_pi, tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    empty = ClaudeSession(cwd=str(tmp_path))
    empty.add("system", subtype="informational")
    empty.save(tmp_path / "claude")
    session_state.write(tmp_path / "session.json", "claude-1")
    runner = _restart(tmp_path)
    _log_turn(runner, "earlier question", "earlier answer")
    await runner.run_turn("now", turn_id="t", outbound_recipient=None)
    [run] = fake_pi()
    assert "--session" not in run["argv"]
    assert "earlier question" in run["stdin"] and run["stdin"].endswith("now")
    assert runner._events.of_kind("session_import_failed")
    assert runner._events.of_kind("pi_session_stale")


def test_boot_check_finds_sessions_where_claude_code_keeps_them(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("ALICE_PI_SESSION_DIR", str(tmp_path / "sessions"))
    garden(str(tmp_path)).save(tmp_path / "claude")
    stub = types.SimpleNamespace(
        _model_config=types.SimpleNamespace(speaking=BackendSpec(harness="claude-code")),
        _skills_cwd=tmp_path,
    )
    assert SpeakingDaemon._persisted_session_exists(stub, "claude-1")
    assert not SpeakingDaemon._persisted_session_exists(stub, "claude-2")


def test_pi_rejection_text_counts_as_missing_session() -> None:
    assert looks_like_missing_session(
        RuntimeError("pi exited 1: No session found matching 'abc'")
    )
    assert not looks_like_missing_session(RuntimeError("pi exited 1: boom"))


def test_daemon_boot_check_is_harness_aware(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("ALICE_PI_SESSION_DIR", str(tmp_path / "sessions"))
    (tmp_path / "sessions").mkdir()
    (tmp_path / "sessions" / "2026-01-01T00-00-00-000Z_abc.jsonl").write_text("{}\n")

    def stub(harness: str) -> Any:
        return types.SimpleNamespace(
            _model_config=types.SimpleNamespace(speaking=BackendSpec(harness=harness)),
            _skills_cwd=tmp_path / "skills",
        )

    check = SpeakingDaemon._persisted_session_exists
    assert check(stub("pi-mono"), "abc")
    assert not check(stub("pi-mono"), "nope")
    # Claude keeps its own preflight (pi files don't count there).
    assert not check(stub("claude-code"), "abc")
    claude = tmp_path / "skills" / ".claude" / "sessions"
    claude.mkdir(parents=True)
    (claude / "abc.jsonl").write_text("{}\n")
    assert check(stub("claude-code"), "abc")


# ---------------------------------------------------------------------------
# (b) cut-off requests


def _cli_event(text: str, name: str = "Jason") -> CLIEvent:
    return CLIEvent(
        message=InboundMessage(
            principal=Principal(transport="cli", native_id="1000", display_name=name),
            origin=ChannelRef(transport="cli", address="c1", durable=False),
            text=text,
            timestamp=0.0,
        )
    )


def _signal_event(body: str, source: str = "+1435") -> SignalEvent:
    env = types.SimpleNamespace(source=source, body=body, timestamp=int(time.time() * 1000))
    return SignalEvent(envelope=env, sender_name="Jason")  # type: ignore[arg-type]


def test_render_keeps_cut_off_turns() -> None:
    turns = [
        new_turn("+1", "jason", "answered", outbound="yes"),
        new_turn("+1", "jason", "errored", error="Boom"),
        new_turn("+1", "jason", "hung request", interrupted="stalled"),
        new_turn("+1", "jason", "queued one", interrupted=REASON_RESTART_QUEUED),
    ]
    text = render_for_prompt(turns)
    assert "answered" in text and "errored" not in text
    assert "[jason] hung request" in text
    assert "this request was cut off (the turn stalled" in text
    assert "[jason] queued one" in text and "restarted before getting to it" in text
    # Old log lines (no field) still parse.
    assert Turn(ts=1, sender_number="", sender_name="", inbound="", outbound=None).interrupted is None


def test_describe_event_covers_chat_and_signal_only() -> None:
    assert describe_event(_cli_event("hi"))["text"] == "hi"
    sig = describe_event(_signal_event("yo"))
    assert sig is not None and abs(sig.pop("msg_ts") - time.time()) < 60
    assert sig == {"sender_number": "+1435", "sender_name": "Jason", "text": "yo", "transport": "signal"}
    assert describe_event(types.SimpleNamespace(path="surface.md")) is None


def test_hard_kill_recovery_marks_running_and_queued(tmp_path) -> None:
    journal = InboundJournal(tmp_path / "journal")
    q = JournaledQueue(journal)
    running, queued = _cli_event("make the comic"), _cli_event("and also this")
    q.put_nowait(running)
    q.put_nowait(queued)
    q.put_nowait(types.SimpleNamespace(path="x"))  # internal event: not journaled
    q.begin([q.get_nowait()])
    # -- process hard-killed here: no finish() --

    turns = TurnLog(tmp_path / "turns.jsonl")
    appended: list[tuple[str, str]] = []

    def append(record: dict, reason: str) -> None:
        appended.append((record["text"], reason))
        turns.append(new_turn(record["sender_number"], record["sender_name"], record["text"], interrupted=reason))

    emit = CapturingEmitter()
    recovered = recover(InboundJournal(tmp_path / "journal"), append, emit=emit.emit)
    assert appended == [
        ("make the comic", REASON_RESTART_RUNNING),
        ("and also this", REASON_RESTART_QUEUED),
    ]
    assert [r["reason"] for r in recovered] == [REASON_RESTART_RUNNING, REASON_RESTART_QUEUED]
    assert journal.load_all() == []  # recovered once, not every boot
    # Metadata only in events.
    assert "comic" not in json.dumps(emit.of_kind("inbound_interrupted_recovered"))
    text = render_for_prompt(turns.tail(10))
    assert "make the comic" in text and "the daemon restarted mid-turn" in text

    surface = write_cut_off_surface(tmp_path / "surface", recovered)
    body = surface.read_text()
    assert "type: cut-off-requests" in body and "make the comic" in body


def test_finished_turn_clears_record_and_requeue_keeps_one(tmp_path) -> None:
    journal = InboundJournal(tmp_path / "j")
    q = JournaledQueue(journal)
    ev = _cli_event("hi")
    q.put_nowait(ev)
    got = q.get_nowait()
    q.put_nowait(got)  # Signal's batch drain re-queues held events
    assert len(journal.load_all()) == 1
    q.begin([q.get_nowait()])
    q.finish([ev])
    assert journal.load_all() == []


@pytest.mark.asyncio
async def test_daemon_consumer_keeps_record_when_turn_is_cut_off(tmp_path) -> None:
    journal = InboundJournal(tmp_path / "j")
    started = asyncio.Event()
    handled: list[str] = []

    class _Source:
        async def handle(self, ctx: Any, event: Any) -> None:
            if event.message.text == "hang":
                started.set()
                await asyncio.sleep(3600)
            handled.append(event.message.text)

    daemon = SpeakingDaemon.__new__(SpeakingDaemon)
    daemon._queue = JournaledQueue(journal, maxsize=64)
    daemon._registry = types.SimpleNamespace(lookup=lambda t: _Source())
    daemon._turn_lock = asyncio.Lock()
    daemon.face = types.SimpleNamespace(set_state=lambda s: None, set_idle=lambda: None)

    async def _pre_turn(event: Any) -> None:
        return None

    daemon._pre_turn = _pre_turn
    await daemon._queue.put(_cli_event("fine"))
    await daemon._queue.put(_cli_event("hang"))
    await daemon._queue.put(_cli_event("behind it"))
    task = asyncio.create_task(daemon._consumer())
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()  # drain timeout / kill
    with pytest.raises(asyncio.CancelledError):
        await task
    assert handled == ["fine"]
    left = {r["text"]: r["state"] for r in journal.load_all()}
    assert left == {"hang": "running", "behind it": "queued"}


@pytest.mark.asyncio
async def test_signal_inbox_is_journaled(tmp_path, monkeypatch) -> None:
    journal = InboundJournal(tmp_path / "j")
    transport = SignalTransport(signal_client=None, inbound_journal=journal)
    started = asyncio.Event()

    async def fake_handle_signal(ctx: Any, batch: list) -> None:
        if batch[0].envelope.body == "hang":
            started.set()
            await asyncio.sleep(3600)

    monkeypatch.setattr(dispatch_mod, "handle_signal", fake_handle_signal)

    async def _pre_turn(event: Any) -> None:
        return None

    ctx = types.SimpleNamespace(
        _turn_lock=asyncio.Lock(),
        face=types.SimpleNamespace(set_state=lambda s: None, set_idle=lambda: None),
        _pre_turn=_pre_turn,
    )
    await transport._inbox.put(_signal_event("done", source="+1"))
    await transport._inbox.put(_signal_event("hang", source="+2"))
    await transport._inbox.put(_signal_event("waiting", source="+3"))
    task = asyncio.create_task(transport._consume(ctx))
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    left = {r["text"]: r["state"] for r in journal.load_all()}
    assert left == {"hang": "running", "waiting": "queued"}


def test_daemon_startup_recovery_writes_turns_notice_and_surface(tmp_path) -> None:
    journal = InboundJournal(tmp_path / "j")
    q = JournaledQueue(journal)
    q.put_nowait(_signal_event("check the lights"))
    noted: list[list[dict]] = []
    daemon = SpeakingDaemon.__new__(SpeakingDaemon)
    daemon._inbound_journal = journal
    daemon.turns = TurnLog(tmp_path / "turns.jsonl")
    daemon.events = CapturingEmitter()
    daemon.turn_runner = types.SimpleNamespace(note_interrupted=noted.append)
    daemon._surface_watcher = types.SimpleNamespace(surface_dir=tmp_path / "surface")

    daemon._recover_inbound_journal()

    [turn] = daemon.turns.tail(5)
    assert turn.inbound == "check the lights" and turn.interrupted == REASON_RESTART_QUEUED
    assert turn.sender_number == "+1435"
    assert [r["text"] for r in noted[0]] == ["check the lights"]
    [surface] = list((tmp_path / "surface").glob("*cut-off-requests*.md"))
    assert "check the lights" in surface.read_text()
    daemon._recover_inbound_journal()  # second boot: nothing left
    assert len(daemon.turns.tail(5)) == 1


@pytest.mark.asyncio
async def test_stall_tags_turn_and_next_turn_is_told(fake_pi, tmp_path, monkeypatch) -> None:
    runner = _runner(tmp_path)
    monkeypatch.setenv("FAKE_PI_MODE", "silent")
    await runner.run_turn("generate page 4", turn_id="t1", outbound_recipient=None)
    assert runner.last_interrupted == "stalled"

    ctx = types.SimpleNamespace(turn_runner=runner)
    assert dispatch_mod._interrupted_snapshot(ctx, [("Jason", "generate page 4")]) == "stalled"
    assert runner.last_interrupted is None  # consumed
    assert dispatch_mod._interrupted_snapshot(ctx, [("Jason", "x")]) is None

    monkeypatch.delenv("FAKE_PI_MODE")
    await runner.run_turn("hello?", turn_id="t2", outbound_recipient=None)
    stdin = fake_pi()[-1]["stdin"]
    assert "this request was cut off: generate page 4" in stdin
    assert "from Jason (the turn stalled" in stdin
    assert stdin.endswith("hello?")
    assert runner.last_interrupted is None
    # One-shot: the turn after that is clean.
    await runner.run_turn("thanks", turn_id="t3", outbound_recipient=None)
    assert "cut off" not in fake_pi()[-1]["stdin"]
