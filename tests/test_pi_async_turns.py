"""Bazzite Alice must never get stuck behind one turn (Dec 18 2026).

Fakes only — a fake ``pi`` (Python, via ``ALICE_PI_BIN``) that hangs in a
tool / goes silent / streams progress, a stub MCP server, stub daemon
objects. No live model, no live Alice, no live ComfyUI.

Covers:
- inactivity watchdog: a hanging tool aborts the turn, pi is killed,
  ``turn_stalled`` is emitted; progress keeps a slow tool alive;
- the hard ceiling (``max_seconds``) still works with the watchdog on and
  speaking turns skip the thinking close-out;
- TurnRunner budgets (pi vs Claude) + the user-facing stall notice;
- mid-turn messages go to the running turn's steer inbox even after an
  early "on it" reply, and the sender gets a ``queued`` ack;
- tool progress is metadata only (bridge-tagged status line; never tool
  output) and reaches the console working bar;
- the MCP bridge streams ``notifications/progress`` into ``onUpdate``;
- nothing leaks content into pi's argv.
"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Optional

import pytest

from alice_speaking.daemon import SpeakingDaemon
from alice_speaking.other_people import OtherPerson
from alice_speaking.pipeline.handlers import TurnLifecycleHandler
from alice_speaking.transports.base import ChannelRef, InboundMessage, Principal
from alice_speaking.transports.cli import CLIEvent
from alice_speaking import turn_runner as tr_mod
from core.events import CapturingEmitter
from core.kernel import KernelSpec
from kernels.pi import kernel as pi_kernel_mod
from kernels.pi.kernel import PiKernel, _StallWatch, _mcp_bridge_extension_path
from kernels.pi.steer import PiSteerInbox
from kernels.pi.translator import PiEventTranslator, progress_message


# ---------------------------------------------------------------------------
# Fake pi


_FAKE_PI = r'''
import json, os, pathlib, sys, time

rec = pathlib.Path(os.environ["FAKE_PI_RECORD"])
mode = os.environ.get("FAKE_PI_MODE", "ok")
data = sys.stdin.buffer.read()
runs = json.loads(rec.read_text()) if rec.exists() else []
runs.append({
    "pid": os.getpid(),
    "cmdline": open("/proc/self/cmdline", "rb").read().decode("utf-8", "replace"),
    "stdin_len": len(data),
})
tmp = rec.with_name(rec.name + ".tmp")
tmp.write_text(json.dumps(runs))
os.replace(tmp, rec)

def emit(ev):
    print(json.dumps(ev), flush=True)

emit({"type": "session", "version": 3, "id": "sess-fake", "cwd": "/tmp"})
emit({"type": "agent_start"})
if mode == "silent":
    time.sleep(120)
if mode in ("hang_tool", "progress_tool"):
    emit({"type": "tool_execution_start", "toolCallId": "tc1",
          "toolName": "mcp__manga__manga_instruction_edit", "args": {"instruction": "PRIVATE-ARG"}})
    if mode == "hang_tool":
        time.sleep(120)
    for pos in (7, 6, 5, 4, 3, 2):
        time.sleep(0.4)
        emit({"type": "tool_execution_update", "toolCallId": "tc1",
              "toolName": "mcp__manga__manga_instruction_edit", "args": {},
              "partialResult": {"content": [{"type": "text", "text": "x"}],
                                "details": {"alice_progress": {"message": f"waiting on ComfyUI · position {pos}"}}}})
    emit({"type": "tool_execution_end", "toolCallId": "tc1",
          "toolName": "mcp__manga__manga_instruction_edit", "result": {"content": []}, "isError": False})
if mode == "chatty":
    # Never silent, never finishes: only the hard ceiling can stop it.
    while True:
        time.sleep(0.1)
        emit({"type": "turn_start"})
emit({"type": "agent_end", "messages": []})
'''

_SECRET = "PRIVATE-TURN-CONTENT-a51c"


@pytest.fixture
def fake_pi(tmp_path, monkeypatch):
    script = tmp_path / "fake-pi"
    script.write_text(f"#!{sys.executable}\n" + _FAKE_PI)
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    record = tmp_path / "runs.json"
    monkeypatch.setenv("ALICE_PI_BIN", str(script))
    monkeypatch.setenv("FAKE_PI_RECORD", str(record))
    monkeypatch.setenv("ALICE_PI_SESSION_DIR", str(tmp_path / "sessions"))
    monkeypatch.setattr(pi_kernel_mod, "ensure_pi_models_json", lambda emit=None: None)
    monkeypatch.setattr(PiKernel, "_discover_mcp_tools", lambda self: [])

    def runs() -> list[dict]:
        return json.loads(record.read_text()) if record.exists() else []

    return runs


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        st = pathlib.Path(f"/proc/{pid}/stat").read_text().split()[2]
    except OSError:
        return False
    return st != "Z"


class _ProgressSink:
    def __init__(self) -> None:
        self.progress: list[tuple[str, str, Optional[str]]] = []

    async def on_tool_progress(self, tcid: str, name: str, message: Optional[str]) -> None:
        self.progress.append((tcid, name, message))

    def __getattr__(self, name: str):  # NullHandler-ish for everything else
        async def _noop(*a: Any, **k: Any) -> None:
            return None

        return _noop


def _spec(**kw: Any) -> KernelSpec:
    return KernelSpec(model="fake/model", **kw)


# ---------------------------------------------------------------------------
# 1. Watchdog


@pytest.mark.asyncio
async def test_hanging_tool_trips_watchdog_and_kills_pi(fake_pi, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_PI_MODE", "hang_tool")
    em = CapturingEmitter()
    t0 = time.monotonic()
    result = await PiKernel(em).run(
        _SECRET, _spec(max_seconds=60, stall_seconds=1, tool_stall_seconds=2)
    )
    elapsed = time.monotonic() - t0
    assert result.is_error and result.error == "stalled"
    # The tool window (2 s), not the idle one (1 s), applied inside the tool.
    assert 1.8 <= elapsed < 15
    [stalled] = em.of_kind("turn_stalled")
    assert stalled["tool"] == "mcp__manga__manga_instruction_edit"
    assert stalled["window_seconds"] == 2
    # Metadata only: no tool args / prompt in the event.
    assert "PRIVATE" not in json.dumps(stalled)
    [run] = fake_pi()
    deadline = time.monotonic() + 5
    while _pid_alive(run["pid"]) and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
    assert not _pid_alive(run["pid"]), "pi must be killed, not awaited"
    # No close-out pi run after a stall.
    assert len(fake_pi()) == 1
    # Privacy (#985/#987): prompt went over stdin, never argv.
    assert _SECRET not in run["cmdline"]
    assert run["stdin_len"] == len(_SECRET)


@pytest.mark.asyncio
async def test_silent_backend_trips_idle_window(fake_pi, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_PI_MODE", "silent")
    em = CapturingEmitter()
    t0 = time.monotonic()
    result = await PiKernel(em).run("hi", _spec(stall_seconds=1, tool_stall_seconds=30))
    assert result.error == "stalled"
    assert time.monotonic() - t0 < 10
    [stalled] = em.of_kind("turn_stalled")
    assert stalled["tool"] is None and stalled["window_seconds"] == 1


@pytest.mark.asyncio
async def test_tool_progress_keeps_slow_tool_alive(fake_pi, monkeypatch) -> None:
    """2.4 s of tool time with a 1 s tool window: progress resets it."""
    monkeypatch.setenv("FAKE_PI_MODE", "progress_tool")
    em = CapturingEmitter()
    sink = _ProgressSink()
    result = await PiKernel(em).run(
        "hi", _spec(stall_seconds=1, tool_stall_seconds=1), handlers=[sink]
    )
    assert not result.is_error, result.error
    assert not em.of_kind("turn_stalled")
    msgs = [m for _, _, m in sink.progress]
    assert msgs[0] == "waiting on ComfyUI · position 7"
    assert msgs[-1] == "waiting on ComfyUI · position 2"
    prog = em.of_kind("tool_progress")
    assert prog and prog[0]["name"] == "mcp__manga__manga_instruction_edit"


@pytest.mark.asyncio
async def test_hard_ceiling_still_fires_without_closeout(fake_pi, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_PI_MODE", "chatty")
    em = CapturingEmitter()
    t0 = time.monotonic()
    result = await PiKernel(em).run(
        "hi",
        _spec(max_seconds=1, stall_seconds=5, tool_stall_seconds=5, closeout_on_timeout=False),
    )
    assert result.error == "timeout"
    assert time.monotonic() - t0 < 10
    [run] = fake_pi()  # no close-out launch
    deadline = time.monotonic() + 5
    while _pid_alive(run["pid"]) and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
    assert not _pid_alive(run["pid"])


@pytest.mark.asyncio
async def test_no_watchdog_when_disabled(fake_pi, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_PI_MODE", "ok")
    result = await PiKernel(CapturingEmitter()).run("hi", _spec())
    assert not result.is_error


def test_stall_watch_windows() -> None:
    now = [100.0]
    w = _StallWatch(10, 0, lambda: now[0])
    assert w.tool_window == 10  # 0 → falls back to the idle window
    assert w.timeout() == 10
    w = _StallWatch(10, 30, lambda: now[0])
    w.observe({"type": "tool_execution_start", "toolCallId": "a", "toolName": "bash"})
    assert w.current_window() == 30 and w.open_tool == "bash"
    now[0] += 20
    assert w.timeout() == 10
    w.observe({"type": "tool_execution_update", "toolCallId": "a"})
    assert w.timeout() == 30
    w.observe({"type": "tool_execution_end", "toolCallId": "a"})
    assert w.current_window() == 10 and w.open_tool is None
    assert _StallWatch(0, 0, lambda: 0.0).timeout() is None


# ---------------------------------------------------------------------------
# 2. Progress is metadata only


def test_progress_message_only_from_bridge_tag() -> None:
    assert progress_message(
        {"details": {"alice_progress": {"message": "waiting on ComfyUI  ·\nposition 7"}}}
    ) == "waiting on ComfyUI · position 7"
    # bash streaming output / file content: never forwarded.
    assert progress_message({"content": [{"type": "text", "text": "secret output"}]}) is None
    assert progress_message({"details": {"stdout": "secret"}}) is None
    assert len(progress_message({"details": {"alice_progress": {"message": "w" * 500}}})) == 120


@pytest.mark.asyncio
async def test_translator_never_emits_tool_output_as_progress() -> None:
    em = CapturingEmitter()
    t = PiEventTranslator(em.emit)
    sink = _ProgressSink()
    await t.handle(
        {"type": "tool_execution_update", "toolCallId": "b1", "toolName": "bash",
         "partialResult": {"content": [{"type": "text", "text": "SECRET-BASH-OUTPUT"}]}},
        [sink],
    )
    assert sink.progress == [("b1", "bash", None)]
    assert "SECRET-BASH-OUTPUT" not in json.dumps(em.events)
    # Throttled: an identical update right after is not re-emitted.
    await t.handle(
        {"type": "tool_execution_update", "toolCallId": "b1", "toolName": "bash",
         "partialResult": {"content": [{"type": "text", "text": "more"}]}},
        [sink],
    )
    assert len(sink.progress) == 1


@pytest.mark.asyncio
async def test_lifecycle_handler_pushes_tool_progress() -> None:
    pushed: list[dict] = []

    class _T:
        class caps:
            lifecycle_events = True

        async def push_lifecycle_event(self, ch: Any, ev: dict) -> None:
            pushed.append(ev)

    ch = ChannelRef(transport="cli", address="c1", durable=False)
    h = TurnLifecycleHandler(transport_for=lambda _n: _T(), get_channel=lambda: ch)
    await h.on_tool_progress("tc1", "mcp__manga__manga_img2img", "waiting on ComfyUI · position 7")
    await h.on_tool_progress("tc2", "bash", None)
    assert pushed == [
        {"type": "tool_progress", "tool_use_id": "tc1", "name": "mcp__manga__manga_img2img",
         "message": "waiting on ComfyUI · position 7"},
        {"type": "tool_progress", "tool_use_id": "tc2", "name": "bash"},
    ]


# ---------------------------------------------------------------------------
# 3. TurnRunner budget + stall notice


class _Backend:
    def __init__(self, harness: str) -> None:
        self.harness = harness


class _CfgSpeaking:
    def __init__(self, speaking: dict) -> None:
        self.speaking = speaking


def _runner(harness: str, speaking: Optional[dict] = None, notifier=None):
    r = tr_mod.TurnRunner.__new__(tr_mod.TurnRunner)
    r._backend = _Backend(harness)
    r._cfg = _CfgSpeaking(speaking or {})
    r._turn_aborted_notifier = notifier
    r._events = CapturingEmitter()
    return r


def test_turn_budget_defaults() -> None:
    assert _runner("pi-mono")._turn_budget() == (3600, 600, 720)
    # Claude turns: unchanged 20-min ceiling, no watchdog.
    assert _runner("claude-code")._turn_budget() == (1200, 0, 0)
    assert _runner(
        "pi-mono",
        {"turn_max_seconds": 900, "turn_stall_seconds": 0, "turn_tool_stall_seconds": 60},
    )._turn_budget() == (900, 0, 60)


@pytest.mark.asyncio
async def test_stall_notice_sent_on_reply_channel() -> None:
    sent: list[str] = []

    async def notify(text: str) -> None:
        sent.append(text)

    r = _runner("pi-mono", notifier=notify)
    await r._notify_turn_aborted(
        "t1", "stalled", _spec(stall_seconds=600, tool_stall_seconds=720)
    )
    await r._notify_turn_aborted("t2", "timeout", _spec(max_seconds=3600))
    assert "no progress for over 10 minutes" in sent[0]
    assert "stopped that turn" in sent[0]
    assert "ran past the 60-minute limit" in sent[1]
    assert [e["reason"] for e in r._events.of_kind("turn_aborted_notice")] == [
        "stalled", "timeout"]


@pytest.mark.asyncio
async def test_stall_notice_skipped_for_claude_and_survives_send_failure() -> None:
    async def boom(text: str) -> None:
        raise RuntimeError("no channel")

    await _runner("claude-code", notifier=boom)._notify_turn_aborted("t", "timeout", _spec())
    r = _runner("pi-mono", notifier=boom)
    await r._notify_turn_aborted("t", "stalled", _spec(stall_seconds=60))  # never raises
    assert [e["event"] for e in r._events.events] == ["turn_aborted_notice_failed"]


def test_speaking_spec_skips_closeout() -> None:
    src = pathlib.Path(tr_mod.__file__).read_text()
    assert "closeout_on_timeout=False" in src


# ---------------------------------------------------------------------------
# 4. Mid-turn messages: steer after an early reply + queued ack


class _Events:
    def __init__(self) -> None:
        self.emitted: list[tuple[str, dict]] = []

    def emit(self, kind: str, **kw: Any) -> None:
        self.emitted.append((kind, kw))


class _FakeCLI:
    def __init__(self) -> None:
        self.queued: list[ChannelRef] = []
        self.steered: list[ChannelRef] = []

    async def signal_queued(self, ch: ChannelRef) -> None:
        self.queued.append(ch)

    async def signal_steered(self, ch: ChannelRef) -> None:
        self.steered.append(ch)


class _Cfg:
    def __init__(self, state_dir: pathlib.Path) -> None:
        self.state_dir = state_dir


class _Stub:
    _channel_key = staticmethod(SpeakingDaemon._channel_key)
    divert_to_mid_turn = SpeakingDaemon.divert_to_mid_turn
    _may_join = SpeakingDaemon._may_join
    _format_mid_turn_block = SpeakingDaemon._format_mid_turn_block
    _push_pi_steer = SpeakingDaemon._push_pi_steer
    _open_pi_steer = SpeakingDaemon._open_pi_steer
    _on_pi_steer_closed = SpeakingDaemon._on_pi_steer_closed
    _on_pi_steer_delivered = SpeakingDaemon._on_pi_steer_delivered
    _mid_turn_delivered = SpeakingDaemon._mid_turn_delivered
    _ack_mid_turn_queued = SpeakingDaemon._ack_mid_turn_queued

    def __init__(self, tmp: pathlib.Path) -> None:
        self.cfg = _Cfg(tmp / "state")
        self.events = _Events()
        self._mid_turn_inbox: dict = {}
        self._mid_turn_store = None
        self._pi_steer = None
        self.cli_transport = _FakeCLI()
        self._current_reply_channel: Optional[ChannelRef] = None
        self._current_principal_display_name = "Jason"
        # No address book here, so everybody is "unknown": the same person.
        self._turn_from, self._turn_other = ("cli", "1000"), OtherPerson("unknown")


def _cli_event(conn: str, text: str, conv: str = "manga-ui-chat") -> CLIEvent:
    origin = ChannelRef(transport="cli", address=conn, durable=False, conversation_id=conv)
    msg = InboundMessage(
        principal=Principal(transport="cli", native_id="1000", display_name="Jason"),
        origin=origin, text=text, timestamp=0.0,
    )
    return CLIEvent(message=msg)


@pytest.mark.asyncio
async def test_follow_up_after_early_reply_steers_into_running_pi_turn(tmp_path) -> None:
    """Dec 18 shape: she said "on it", then sat in a tool. A new message
    must reach the running turn (steer inbox), not queue in silence."""
    stub = _Stub(tmp_path)
    stub._current_reply_channel = ChannelRef(
        transport="cli", address="conn-1", durable=False, conversation_id="manga-ui-chat"
    )
    inbox = stub._open_pi_steer("turn1")
    stub._turn_did_send = True  # early "it's queued" reply already sent
    ev = _cli_event("conn-2", "status?")
    assert stub.divert_to_mid_turn(ev.message.origin, "status?", ev) is True
    [f] = list(inbox.directory.glob("*.json"))
    assert "Jason: status?" in json.loads(f.read_text())["text"]
    await asyncio.sleep(0)
    # The sender's console hears "queued" right away.
    assert stub.cli_transport.queued == [ev.message.origin]
    # No steer inbox (a Claude turn): it waits for the hook, or the turn's end.
    inbox.close()
    ev2 = _cli_event("conn-3", "again")
    assert stub.divert_to_mid_turn(ev2.message.origin, "again", ev2) is True


@pytest.mark.asyncio
async def test_queued_ack_not_sent_to_running_turns_own_connection(tmp_path) -> None:
    stub = _Stub(tmp_path)
    stub._current_reply_channel = ChannelRef(
        transport="cli", address="conn-1", durable=False, conversation_id="manga-ui-chat"
    )
    stub._open_pi_steer("turn1")
    ev = _cli_event("conn-1", "same socket")
    assert stub.divert_to_mid_turn(ev.message.origin, "same socket", ev)
    await asyncio.sleep(0)
    assert stub.cli_transport.queued == []


@pytest.mark.asyncio
async def test_pi_kernel_delivers_steer_while_tool_reports_progress(fake_pi, monkeypatch, tmp_path) -> None:
    """End-to-end on the kernel: the steer extension is loaded and its
    dir env set for a watchdog-enabled run; argv carries paths only."""
    monkeypatch.setenv("FAKE_PI_MODE", "ok")
    inbox = PiSteerInbox(tmp_path / "steer").open()
    inbox.push("e1", "Jason: " + _SECRET)
    k = PiKernel(CapturingEmitter())
    k.attach_steer(inbox)
    await k.run("hi", _spec(stall_seconds=5, tool_stall_seconds=5))
    [run] = fake_pi()
    assert "steer-inbox.js" in run["cmdline"]
    assert _SECRET not in run["cmdline"]
    inbox.close()


# ---------------------------------------------------------------------------
# 5. Console mapping (alice-console backend)


@pytest.fixture
def console(monkeypatch, tmp_path):
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "apps" / "alice-console"))
    try:
        from backend import main as console_main  # type: ignore
    except ImportError as e:  # CI installs no alice-console deps
        pytest.skip(f"alice-console deps missing: {e}")
    finally:
        sys.path.pop(0)
    rows: list[dict] = []
    monkeypatch.setattr(console_main, "_chat_podman_append", lambda row: rows.append(row))
    hub = console_main._ChatHub()
    monkeypatch.setattr(console_main, "_CHAT_HUB", hub)
    return console_main, hub, rows


def test_console_shows_tool_progress_and_queued(console) -> None:
    m, hub, rows = console
    q = hub.subscribe()
    st = m._TurnState()
    m._handle_client_event({"type": "turn_start", "turn_id": "t1"}, st)
    m._handle_client_event(
        {"type": "tool_call_start", "name": "mcp__manga__manga_instruction_edit"}, st
    )
    m._handle_client_event(
        {"type": "tool_progress", "name": "mcp__manga__manga_instruction_edit",
         "message": "waiting on ComfyUI · position 7"}, st
    )
    snap = hub.snapshot()
    assert snap["step"] == "mcp__manga__manga_instruction_edit"
    assert snap["detail"] == "waiting on ComfyUI · position 7"
    events = []
    while not q.empty():
        events.append(q.get_nowait())
    assert {"type": "chat.step", "turn_id": "t1", "tool": "mcp__manga__manga_instruction_edit",
            "phase": "progress", "detail": "waiting on ComfyUI · position 7"} in events
    m._handle_client_event({"type": "tool_call_end", "name": "x"}, st)
    assert "detail" not in hub.snapshot()

    # A follow-up sent mid-turn: no Alice notice bubble — Jason's own
    # bubble carries the queued state (see test_alice_console_chat_backends).
    st2 = m._TurnState()
    m._handle_client_event({"type": "queued"}, st2)
    m._handle_client_event({"type": "steered"}, st2)
    m._handle_client_event({"type": "done"}, st2)
    m._finish_turn(st2, 0, "")
    assert [r for r in rows if r.get("variant") == "notice"] == []


# ---------------------------------------------------------------------------
# 6. alice-chat working label


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_working_label_shows_tool_detail(tmp_path) -> None:
    src = pathlib.Path(__file__).resolve().parents[1] / "web_components" / "alice_chat" / "src"
    script = tmp_path / "t.mjs"
    script.write_text(
        "const ux = await import(%s);\n"
        "console.log(JSON.stringify([\n"
        "  ux.workingLabel({step: 'mcp__manga__manga_img2img', detail: 'waiting on ComfyUI · position 7', elapsed: 75}),\n"
        "  ux.workingLabel({step: 'bash', detail: 'step 2/5'}),\n"
        "  ux.workingLabel({step: 'Read'}),\n"
        "]));\n" % json.dumps((src / "chat-helpers.js").as_uri())
    )
    out = subprocess.run(["node", str(script)], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    a, b, c = json.loads(out.stdout)
    assert a == "Alice is waiting on ComfyUI · position 7 · 1m 15s"
    assert b == "Alice is working… (bash · step 2/5)"
    assert c == "Alice is working… (Read)"


# ---------------------------------------------------------------------------
# 7. MCP bridge streams progress (node + stub server)


class _ProgressMcp(BaseHTTPRequestHandler):
    calls: list[dict] = []
    protocol_version = "HTTP/1.0"

    def log_message(self, *a: Any) -> None:
        pass

    def _json(self, payload: dict, session: bool = False) -> None:
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        if session:
            self.send_header("Mcp-Session-Id", "s1")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        msg = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.calls.append(msg)
        if "id" not in msg:
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        m = msg.get("method")
        if m == "initialize":
            self._json({"jsonrpc": "2.0", "id": msg["id"], "result": {
                "protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                "serverInfo": {"name": "stub", "version": "0"}}}, session=True)
        elif m == "tools/list":
            self._json({"jsonrpc": "2.0", "id": msg["id"], "result": {"tools": [
                {"name": "slow_edit", "description": "Slow.", "inputSchema": {"type": "object"}}]}})
        elif m == "tools/call":
            token = (msg["params"].get("_meta") or {}).get("progressToken")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            for pos in (7, 6):
                note = {"jsonrpc": "2.0", "method": "notifications/progress", "params": {
                    "progressToken": token, "progress": 8 - pos,
                    "message": f"waiting on ComfyUI · position {pos}"}}
                self.wfile.write(f"event: message\ndata: {json.dumps(note)}\n\n".encode())
                self.wfile.flush()
                time.sleep(0.6)
            res = {"jsonrpc": "2.0", "id": msg["id"], "result": {
                "content": [{"type": "text", "text": "done"}]}}
            self.wfile.write(f"event: message\ndata: {json.dumps(res)}\n\n".encode())
            self.wfile.flush()
        else:
            self._json({"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -1, "message": "x"}})


_JS_PROGRESS = r"""
const [, , extPath] = process.argv;
const mod = await import(extPath);
const tools = [];
await mod.default({ registerTool: (t) => tools.push(t) });
const t0 = Date.now();
const updates = [];
const res = await tools[0].execute("c1", {}, undefined, (u) => updates.push({ at: Date.now() - t0, u }));
console.log(JSON.stringify({ updates, doneAt: Date.now() - t0, content: res.content }));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_bridge_forwards_mcp_progress_incrementally(tmp_path) -> None:
    handler = type("H", (_ProgressMcp,), {"calls": []})
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        cfg = tmp_path / "mcp.json"
        cfg.write_text(json.dumps({"mcpServers": {"manga": {
            "type": "http", "url": f"http://127.0.0.1:{srv.server_address[1]}/mcp"}}}))
        script = tmp_path / "p.mjs"
        script.write_text(_JS_PROGRESS)
        proc = subprocess.run(
            ["node", str(script), _mcp_bridge_extension_path()],
            capture_output=True, text=True, timeout=60,
            env={"PATH": "/usr/bin:/bin:/usr/local/bin", "ALICE_PI_MCP_CONFIG": str(cfg)},
        )
    finally:
        srv.shutdown()
        srv.server_close()
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["content"] == [{"type": "text", "text": "done"}]
    msgs = [u["u"]["details"]["alice_progress"]["message"] for u in out["updates"]]
    assert msgs == ["waiting on ComfyUI · position 7", "waiting on ComfyUI · position 6"]
    # Streamed, not buffered: the first update landed well before the result.
    assert out["doneAt"] - out["updates"][0]["at"] >= 800
    [call] = [c for c in handler.calls if c.get("method") == "tools/call"]
    assert call["params"]["_meta"]["progressToken"].startswith("alice-")
