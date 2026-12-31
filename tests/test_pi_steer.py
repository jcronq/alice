"""Mid-turn steering for pi turns (kernels.pi.steer + daemon wiring).

Layers covered:

1. :class:`PiSteerInbox` — file handoff + delivery receipts.
2. ``extensions/steer-inbox.js`` — run under node with a fake ``pi``.
3. :class:`PiKernel` with a fake pi binary that plays the extension's
   role (claims the steer file, echoes it as a user ``message_end``).
4. Daemon routing — divert → steer push → delivered → popped, plus
   undelivered → turn-end flush, durability, and startup recovery.
5. CLI transport — ``conversation`` opt-in + ``steered`` ack.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import shutil
import stat
import subprocess
import sys
import time
from typing import Any, Optional

import pytest

from alice_speaking.daemon import SpeakingDaemon
from alice_speaking.other_people import OtherPerson
from alice_speaking.internal.mid_turn_store import MidTurnStore, recover
from alice_speaking.transports.base import ChannelRef, InboundMessage, Principal
from alice_speaking.transports.cli import CLIEvent, CLITransport
from core.events import CapturingEmitter
from core.kernel import KernelSpec
from kernels.pi import kernel as pi_kernel_mod
from kernels.pi.kernel import PiKernel
from kernels.pi.steer import STEER_DIR_ENV, PiSteerInbox, message_text


# ---------------------------------------------------------------------------
# 1. PiSteerInbox


def _user_end(text: str, *, as_parts: bool = True) -> dict:
    content: Any = [{"type": "text", "text": text}] if as_parts else text
    return {"type": "message_end", "message": {"role": "user", "content": content}}


def test_push_writes_one_json_file_per_message(tmp_path) -> None:
    inbox = PiSteerInbox(tmp_path / "turn").open()
    assert inbox.push("e1", "hello")
    assert inbox.push("e2", "again")
    files = sorted((tmp_path / "turn").glob("*.json"))
    assert [json.loads(f.read_text())["id"] for f in files] == ["e1", "e2"]
    assert json.loads(files[0].read_text())["text"] == "hello"


def test_push_refused_when_closed(tmp_path) -> None:
    inbox = PiSteerInbox(tmp_path / "turn")
    assert inbox.push("e1", "hello") is False  # never opened
    inbox.open()
    inbox.close()
    assert inbox.push("e1", "hello") is False


@pytest.mark.parametrize("as_parts", [True, False])
def test_observe_user_message_end_confirms_delivery(tmp_path, as_parts) -> None:
    delivered: list[str] = []
    inbox = PiSteerInbox(tmp_path / "t", on_delivered=delivered.append).open()
    inbox.push("e1", "--- hdr ---\nJason: hi")
    assert inbox.observe({"type": "message_end", "message": {"role": "assistant"}}) is None
    assert inbox.observe(_user_end("unrelated", as_parts=as_parts)) is None
    assert inbox.observe(_user_end("--- hdr ---\nJason: hi", as_parts=as_parts)) == "e1"
    assert delivered == ["e1"]
    assert inbox.pending_ids == []


def test_close_returns_undelivered_and_removes_dir(tmp_path) -> None:
    closed: list[PiSteerInbox] = []
    inbox = PiSteerInbox(tmp_path / "t", on_close=closed.append).open()
    inbox.push("e1", "a")
    inbox.push("e2", "b")
    inbox.observe(_user_end("a"))
    assert inbox.close() == ["e2"]
    assert not (tmp_path / "t").exists()
    assert closed == [inbox]


def test_message_text_flattens_parts() -> None:
    msg = {"content": [{"type": "text", "text": "a"}, {"type": "image"}, {"type": "text", "text": "b"}]}
    assert message_text(msg) == "a\nb"


# ---------------------------------------------------------------------------
# 2. The JS extension under node with a fake pi


_NODE_HARNESS = r"""
import fs from "node:fs";
const [extPath, dir] = process.argv.slice(2);
process.env.ALICE_PI_STEER_DIR = dir;
process.env.ALICE_PI_STEER_POLL_MS = "20";
const handlers = {};
const sent = [];
const pi = {
  on: (ev, fn) => { handlers[ev] = fn; },
  sendUserMessage: (text, opts) => { sent.push({ text, opts }); },
};
const mod = await import(extPath);
mod.default(pi);
// Before agent_start: nothing is consumed.
fs.writeFileSync(`${dir}/001-a.json`, JSON.stringify({ id: "a", text: "first" }));
await new Promise((r) => setTimeout(r, 80));
const before = sent.length;
handlers.agent_start();
fs.writeFileSync(`${dir}/002-b.json`, JSON.stringify({ id: "b", text: "second" }));
await new Promise((r) => setTimeout(r, 120));
handlers.agent_end();
fs.writeFileSync(`${dir}/003-c.json`, JSON.stringify({ id: "c", text: "late" }));
await new Promise((r) => setTimeout(r, 80));
console.log(JSON.stringify({ before, sent, files: fs.readdirSync(dir).sort() }));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_extension_injects_with_steer_only_while_agent_running(tmp_path) -> None:
    ext = pathlib.Path(pi_kernel_mod._steer_extension_path())
    harness = tmp_path / "harness.mjs"
    harness.write_text(_NODE_HARNESS)
    inbox_dir = tmp_path / "inbox"
    inbox_dir.mkdir()
    out = subprocess.run(
        ["node", str(harness), ext.as_uri(), str(inbox_dir)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert out.returncode == 0, out.stderr
    result = json.loads(out.stdout.strip().splitlines()[-1])
    assert result["before"] == 0
    assert result["sent"] == [
        {"text": "first", "opts": {"deliverAs": "steer"}},
        {"text": "second", "opts": {"deliverAs": "steer"}},
    ]
    # Claimed files are renamed (at-most-once); the post-agent_end file
    # is left for the daemon's turn-end flush.
    assert result["files"] == [
        "001-a.json.claimed",
        "002-b.json.claimed",
        "003-c.json",
    ]


# ---------------------------------------------------------------------------
# 3. PiKernel end-to-end with a fake pi


_FAKE_PI = r"""
import json, os, pathlib, sys, time
pathlib.Path(os.environ["FAKE_PI_ARGV"]).write_text(json.dumps(sys.argv[1:]))
def out(ev): print(json.dumps(ev), flush=True)
out({"type": "session", "version": 3, "id": "sess-steer", "cwd": "/tmp"})
out({"type": "agent_start"})
out({"type": "turn_start"})
d = pathlib.Path(os.environ.get("ALICE_PI_STEER_DIR", "/nonexistent"))
text = None
deadline = time.time() + 10
while time.time() < deadline and text is None:
    for f in sorted(d.glob("*.json")) if d.is_dir() else []:
        f.rename(str(f) + ".claimed")
        text = json.loads(pathlib.Path(str(f) + ".claimed").read_text())["text"]
        break
    time.sleep(0.02)
# "tool call finished" → pi delivers the steering message before next LLM call
out({"type": "message_end", "message": {"role": "user", "content": [{"type": "text", "text": text or "<none>"}]}})
out({"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": "got it"}})
out({"type": "message_update", "assistantMessageEvent": {"type": "text_end", "content": "got it"}})
out({"type": "message_end", "message": {"role": "assistant", "content": [{"type": "text", "text": "got it"}], "usage": {"input": 1, "output": 1, "cacheRead": 0, "cacheWrite": 0, "totalTokens": 2}}})
out({"type": "agent_end", "messages": []})
"""


@pytest.fixture
def fake_pi(monkeypatch, tmp_path):
    script = tmp_path / "fake-pi"
    script.write_text(f"#!{sys.executable}\n" + _FAKE_PI)
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    argv_file = tmp_path / "argv.json"
    monkeypatch.setenv("ALICE_PI_BIN", str(script))
    monkeypatch.setenv("FAKE_PI_ARGV", str(argv_file))
    monkeypatch.setenv("ALICE_PI_SESSION_DIR", str(tmp_path / "sessions"))
    monkeypatch.setenv("ALICE_PI_MCP_CONFIG", str(tmp_path / "no-mcp.json"))
    return argv_file


@pytest.mark.asyncio
async def test_pi_kernel_delivers_steer_pushed_mid_run(fake_pi, tmp_path) -> None:
    delivered: list[str] = []
    inbox = PiSteerInbox(tmp_path / "steer", on_delivered=delivered.append).open()
    kernel = PiKernel(CapturingEmitter(), correlation_id="t-steer")
    kernel.attach_steer(inbox)

    async def push_later() -> None:
        await asyncio.sleep(0.3)  # the "turn" is already running
        inbox.push("e1", "--- Jason sent a follow-up ---\nJason: also X")

    pusher = asyncio.create_task(push_later())
    result = await kernel.run("do work", KernelSpec(model="m", max_seconds=30))
    await pusher

    assert result.text == "got it"
    assert delivered == ["e1"]
    assert inbox.close() == []
    argv = json.loads(fake_pi.read_text())
    assert pi_kernel_mod._steer_extension_path() in argv


def test_pi_kernel_argv_has_no_steer_extension_without_inbox() -> None:
    argv = PiKernel(CapturingEmitter())._build_argv(KernelSpec(model="m"))
    assert pi_kernel_mod._steer_extension_path() not in argv


def test_pi_kernel_closeout_argv_never_steers(tmp_path) -> None:
    k = PiKernel(CapturingEmitter())
    k.attach_steer(PiSteerInbox(tmp_path / "s").open())
    assert pi_kernel_mod._steer_extension_path() in k._build_argv(KernelSpec(model="m"))
    assert pi_kernel_mod._steer_extension_path() not in k._build_argv(
        KernelSpec(model="m"), steer=False
    )


def test_steer_dir_env_name_matches_extension() -> None:
    js = pathlib.Path(pi_kernel_mod._steer_extension_path()).read_text()
    assert f"process.env.{STEER_DIR_ENV}" in js


# ---------------------------------------------------------------------------
# 4. Daemon routing (methods bound onto a stub)


class _Events:
    def __init__(self) -> None:
        self.emitted: list[tuple[str, dict]] = []

    def emit(self, kind: str, **kw) -> None:
        self.emitted.append((kind, kw))

    def of(self, kind: str) -> list[dict]:
        return [kw for k, kw in self.emitted if k == kind]


class _Queue:
    def __init__(self) -> None:
        self.items: list[Any] = []

    def put_back(self, events: list[Any]) -> None:
        self.items.extend(events)


class _Cfg:
    def __init__(self, state_dir: pathlib.Path) -> None:
        self.state_dir = state_dir


class _FakeCLI:
    def __init__(self) -> None:
        self.steered: list[ChannelRef] = []
        self.queued: list[ChannelRef] = []

    async def signal_steered(self, channel: ChannelRef) -> None:
        self.steered.append(channel)

    async def signal_queued(self, channel: ChannelRef) -> None:
        self.queued.append(channel)


class _Stub:
    _channel_key = staticmethod(SpeakingDaemon._channel_key)
    divert_to_mid_turn = SpeakingDaemon.divert_to_mid_turn
    _may_join = SpeakingDaemon._may_join
    _put_back = SpeakingDaemon._put_back
    _take_chat_follow_ups = SpeakingDaemon._take_chat_follow_ups
    _format_mid_turn_block = SpeakingDaemon._format_mid_turn_block
    _push_pi_steer = SpeakingDaemon._push_pi_steer
    _open_pi_steer = SpeakingDaemon._open_pi_steer
    _on_pi_steer_closed = SpeakingDaemon._on_pi_steer_closed
    _on_pi_steer_delivered = SpeakingDaemon._on_pi_steer_delivered
    _mid_turn_delivered = SpeakingDaemon._mid_turn_delivered
    _flush_mid_turn_inbox = SpeakingDaemon._flush_mid_turn_inbox
    _posttooluse_hook = SpeakingDaemon._posttooluse_hook
    _ack_mid_turn_queued = SpeakingDaemon._ack_mid_turn_queued

    def __init__(self, tmp: pathlib.Path) -> None:
        self.cfg = _Cfg(tmp / "state")
        self.events = _Events()
        self._queue = _Queue()
        self._mid_turn_inbox: dict = {}
        self._mid_turn_store: Optional[MidTurnStore] = MidTurnStore(tmp / "state" / "mid-turn-inbox")
        self._pi_steer = None
        self.cli_transport = _FakeCLI()
        self._current_reply_channel: Optional[ChannelRef] = None
        self._current_principal_display_name: Optional[str] = "Jason"
        # No address book here, so everybody is "unknown": the same person.
        self._turn_from, self._turn_other = ("cli", "1000"), OtherPerson("unknown")


def _cli_event(conn: str, conv: str, text: str) -> CLIEvent:
    origin = ChannelRef(transport="cli", address=conn, durable=False, conversation_id=conv)
    msg = InboundMessage(
        principal=Principal(transport="cli", native_id="1000", display_name="Jason"),
        origin=origin,
        text=text,
        timestamp=0.0,
    )
    return CLIEvent(message=msg)


def _start_turn(stub: _Stub, conn: str = "conn-1", conv: str = "chat") -> ChannelRef:
    ch = ChannelRef(transport="cli", address=conn, durable=False, conversation_id=conv)
    stub._current_reply_channel = ch
    return ch


@pytest.mark.asyncio
async def test_pi_turn_divert_steers_and_delivery_pops(tmp_path) -> None:
    stub = _Stub(tmp_path)
    turn_ch = _start_turn(stub)
    inbox = stub._open_pi_steer("turn1")
    ev = _cli_event("conn-2", "chat", "also check Y")
    assert stub.divert_to_mid_turn(ev.message.origin, "also check Y", ev) is True

    files = list(inbox.directory.glob("*.json"))
    assert len(files) == 1
    pushed = json.loads(files[0].read_text())["text"]
    assert "Jason: also check Y" in pushed
    assert stub.events.of("mid_turn_inbound_diverted")[0]["transport"] == "pi-steer"
    # Durable record exists while pending.
    assert len(stub._mid_turn_store.load_all()) == 1

    # pi echoes the steering message as a user message_end.
    assert inbox.observe(_user_end(pushed)) is not None
    await asyncio.sleep(0)  # let the CLI ack task run
    drained = stub.events.of("mid_turn_drained")
    assert drained and drained[0]["count"] == 1
    assert drained[0]["transport"] == "pi-steer"
    assert drained[0]["channel"] == "cli:chat"
    assert stub._mid_turn_inbox == {}
    assert stub.cli_transport.steered == [ev.message.origin]
    # Delivered-but-turn-unfinished: record kept, flagged delivered.
    [rec] = stub._mid_turn_store.load_all()
    assert rec["delivered"] is True

    inbox.close()
    assert stub._pi_steer is None
    stub._flush_mid_turn_inbox(turn_ch)
    assert stub._queue.items == []  # delivered → not replayed
    assert stub._mid_turn_store.load_all() == []  # turn ended → retired


def test_pi_turn_undelivered_falls_back_to_flush(tmp_path) -> None:
    stub = _Stub(tmp_path)
    turn_ch = _start_turn(stub)
    inbox = stub._open_pi_steer("turn1")
    ev = _cli_event("conn-2", "chat", "late one")
    stub.divert_to_mid_turn(ev.message.origin, "late one", ev)
    assert inbox.close() != []  # pi exited without delivering
    stub._flush_mid_turn_inbox(turn_ch)
    assert stub._queue.items == [ev]
    assert stub.events.of("mid_turn_drained") == []
    assert stub._mid_turn_store.load_all() == []


def test_open_pi_steer_replays_messages_diverted_before_kernel_start(tmp_path) -> None:
    stub = _Stub(tmp_path)
    _start_turn(stub)
    ev = _cli_event("conn-2", "chat", "early")
    stub.divert_to_mid_turn(ev.message.origin, "early", ev)
    assert stub.events.of("mid_turn_inbound_diverted")[0]["transport"] == "inbox"
    inbox = stub._open_pi_steer("turn1")
    assert len(list(inbox.directory.glob("*.json"))) == 1


def test_divert_without_pi_steer_keeps_inbox_only(tmp_path) -> None:
    """Claude Code turns: no steer inbox; PostToolUse hook drains."""
    stub = _Stub(tmp_path)
    _start_turn(stub)
    ev = _cli_event("conn-2", "chat", "hook me")
    assert stub.divert_to_mid_turn(ev.message.origin, "hook me", ev)
    out = asyncio.run(stub._posttooluse_hook({"tool_name": "Bash"}, "t", None))
    assert "Jason: hook me" in out["hookSpecificOutput"]["additionalContext"]
    drained = stub.events.of("mid_turn_drained")
    assert drained[0]["transport"] == "claude-posttooluse"
    assert drained[0]["count"] == 1


@pytest.mark.asyncio
async def test_same_connection_divert_does_not_send_done(tmp_path) -> None:
    stub = _Stub(tmp_path)
    _start_turn(stub, conn="conn-1")
    inbox = stub._open_pi_steer("turn1")
    ev = _cli_event("conn-1", "chat", "same socket")
    stub.divert_to_mid_turn(ev.message.origin, "same socket", ev)
    [f] = list(inbox.directory.glob("*.json"))
    inbox.observe(_user_end(json.loads(f.read_text())["text"]))
    await asyncio.sleep(0)
    assert stub.cli_transport.steered == []


def test_recover_turns_leftovers_into_surfaces(tmp_path) -> None:
    store = MidTurnStore(tmp_path / "store")
    store.add("abc", {"channel": "cli:chat", "principal": "Jason", "text": "did you see this?", "ts": time.time(), "delivered": True})
    events = _Events()
    surface_dir = tmp_path / "surface"
    assert recover(store, surface_dir, emit=events.emit) == 1
    [surface] = list(surface_dir.glob("*.md"))
    body = surface.read_text()
    assert "type: mid-turn-recovered" in body
    assert "> did you see this?" in body
    assert store.load_all() == []
    assert events.of("mid_turn_recovered")[0]["delivered"] is True
    assert recover(store, surface_dir) == 0


# ---------------------------------------------------------------------------
# 5. CLI transport


class _Writer:
    def __init__(self) -> None:
        self.buf = b""

    def write(self, data: bytes) -> None:
        self.buf += data

    async def drain(self) -> None:
        return None

    def events(self) -> list[dict]:
        return [json.loads(line) for line in self.buf.decode().splitlines() if line]


@pytest.mark.asyncio
async def test_cli_signal_steered_sends_steered_then_done(tmp_path) -> None:
    t = CLITransport(socket_path=tmp_path / "s.sock")
    w = _Writer()
    t._writers["c1"] = w  # type: ignore[assignment]
    await t.signal_steered(ChannelRef(transport="cli", address="c1", durable=False))
    assert [e["type"] for e in w.events()] == ["steered", "done"]


class _Ctx:
    def __init__(self, divert_result: bool) -> None:
        self.calls: list[tuple] = []
        self._queue: asyncio.Queue = asyncio.Queue()
        self._result = divert_result

    def divert_to_mid_turn(self, channel, text, event) -> bool:
        self.calls.append((channel, text))
        return self._result


@pytest.mark.asyncio
@pytest.mark.parametrize("conv,diverted", [("chat", True), (None, False)])
async def test_cli_produce_diverts_only_with_conversation(tmp_path, conv, diverted) -> None:
    t = CLITransport(socket_path=tmp_path / "s.sock")
    ctx = _Ctx(divert_result=True)
    ev = _cli_event("c2", conv, "hi") if conv else None
    msg = ev.message if ev else InboundMessage(
        principal=Principal(transport="cli", native_id="1000", display_name="J"),
        origin=ChannelRef(transport="cli", address="c2", durable=False),
        text="hi",
        timestamp=0.0,
    )
    t._inbox.put_nowait(msg)
    task = asyncio.create_task(t._produce(ctx))  # type: ignore[arg-type]
    await asyncio.sleep(0.05)
    task.cancel()
    assert bool(ctx.calls) is diverted
    assert ctx._queue.qsize() == (0 if diverted else 1)


@pytest.mark.asyncio
async def test_cli_connection_parses_conversation_field(tmp_path) -> None:
    sock = tmp_path / "a.sock"
    t = CLITransport(socket_path=sock)
    await t.start()
    try:
        reader, writer = await asyncio.open_unix_connection(str(sock))
        writer.write(json.dumps({"type": "message", "text": "x", "conversation": " manga-ui "}).encode() + b"\n")
        await writer.drain()
        msg = await asyncio.wait_for(t._inbox.get(), 5)
        assert msg.origin.conversation_id == "manga-ui"
        assert SpeakingDaemon._channel_key(msg.origin) == "cli:manga-ui"
        writer.close()
    finally:
        await t.stop()


def test_alice_client_prints_steered_notice(tmp_path) -> None:
    """bin/alice-client: ``steered`` → human notice, then exits 0 on done."""
    import importlib.machinery
    import importlib.util

    path = pathlib.Path(__file__).resolve().parents[1] / "bin" / "alice-client"
    loader = importlib.machinery.SourceFileLoader("alice_client_mod", str(path))
    spec = importlib.util.spec_from_loader("alice_client_mod", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    args = mod.parse_args(["-p", "x", "--conversation", "chat"])
    assert args.conversation == "chat"

    import io
    import socket as _socket

    a, b = _socket.socketpair()
    b.sendall(b'{"type":"ack"}\n{"type":"steered"}\n{"type":"done"}\n')
    b.close()
    buf = io.StringIO()
    old = sys.stdout
    sys.stdout = buf
    try:
        rc = mod.drain_one_turn(a, json_mode=False, timeout=5)
    finally:
        sys.stdout = old
    assert rc == 0
    assert mod.STEERED_NOTICE in buf.getvalue()
