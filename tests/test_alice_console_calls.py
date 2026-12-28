"""Signal voice calls, the console's part (apps/alice-console/backend/calls).

No Signal, no network, no speech model: a stand-in for signal-cli and one for
signal-call-tunnel, on real Unix sockets and in real time, with the console's
fake speech engines (a word per 300 ms of sound, a beep per sentence). The turn
taking is the real thing, in Node. People and numbers are made up.
"""
from __future__ import annotations

import asyncio
import contextlib
import importlib
import json
import logging
import math
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import types
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")

_CONSOLE_DIR = Path(__file__).resolve().parents[1] / "apps" / "alice-console"
sys.path.insert(0, str(_CONSOLE_DIR))

try:
    vad = importlib.import_module("backend.vad")
    voice = importlib.import_module("backend.voice")
    audio = importlib.import_module("backend.calls.audio")
    bridge = importlib.import_module("backend.calls.bridge")
    session = importlib.import_module("backend.calls.session")
    phrases = importlib.import_module("backend.calls.phrases")
    signal_cli_module = importlib.import_module("backend.calls.signal_cli")
except ImportError as e:
    pytest.skip(f"alice-console deps missing: {e}", allow_module_level=True)

ROBIN, SAM, STRANGER = "+15550100001", "+15550100002", "+15550109999"
SAM_ID = "11111111-2222-3333-4444-555555555555"
POLICY = {"enabled": True, "people": [
    {"id": "robin", "name": "Robin", "thread": None, "signal": [ROBIN]},
    {"id": "sam", "name": "Sam", "thread": "sam", "signal": [SAM, SAM_ID]},
]}


def tone(secs, hz=300, amp=0.3):
    t = np.arange(int(secs * audio.RATE)) / audio.RATE
    return (amp * 32767 * np.sin(2 * math.pi * hz * t)).astype("<i2")


class Line:
    """signal-call-tunnel and the phone behind it: 10 ms of sound each way."""

    def __init__(self, path: Path) -> None:
        self.path, self.device = path, f"unix:/state/calls/{path.name}"
        self.talk = np.zeros(0, "<i2")
        self.heard: list[float] = []       # loudness of each 10 ms, as the caller hears it
        self._buf = b""
        self._tasks: list[asyncio.Task] = []
        self._writers: list[asyncio.StreamWriter] = []
        self._rng = np.random.default_rng(0)

    async def open(self) -> "Line":
        self._server = await asyncio.start_unix_server(self._serve, str(self.path))
        return self

    async def _serve(self, r, w) -> None:
        self._writers.append(w)
        self._tasks += [asyncio.create_task(self._rx(r)), asyncio.create_task(self._clock(w))]

    async def _rx(self, r) -> None:
        while chunk := await r.read(1 << 16):
            self._buf += chunk

    async def _clock(self, w) -> None:
        t = time.monotonic()
        with contextlib.suppress(ConnectionError):
            while True:
                t += 0.01
                out = self.talk[:480]
                self.talk = self.talk[480:]
                room = self._rng.normal(0, 12, 480)
                room[: len(out)] += out
                w.write(room.astype("<i2").tobytes())
                got, self._buf = self._buf[:960], self._buf[960:]
                x = np.frombuffer(got, "<i2").astype(float)
                self.heard.append(float(np.sqrt((x ** 2).mean())) if len(x) else 0.0)
                await asyncio.sleep(max(0, t - time.monotonic()))

    def say(self, x) -> None:
        self.talk = np.concatenate([self.talk, x])

    @property
    def loud(self) -> bool:
        return bool(self.heard) and max(self.heard[-5:]) > 300

    def close(self) -> None:
        for t in self._tasks:
            t.cancel()
        for w in self._writers:
            w.close()
        self._server.close()


class SignalRefuses(str):
    pass


class Signal:
    """signal-cli's JSON-RPC socket. Remembers what it was asked."""

    def __init__(self, folder: Path) -> None:
        self.folder, self.asked, self.lines, self.left_over = folder, [], {}, []
        self.says_no_relays = False        # the tunnel notices that itself
        self.answers = True                # does the person pick up when called?
        self.relays = True                 # does it get a list of relay servers? Without, nothing connects
        self.path = "relay"                # how signal-call-tunnel lets the sound go; None: an old one
        self.dead = 0                      # requests its connection to Signal still fails
        self._w = None

    async def open(self) -> "Signal":
        self._server = await asyncio.start_unix_server(self._serve, str(self.folder / "signal-cli.sock"))
        return self

    async def _serve(self, r, w) -> None:
        self._w = w
        with contextlib.suppress(ConnectionError):
            while line := await r.readline():
                q = json.loads(line)
                p = q.get("params") or {}
                self.asked.append((q["method"], p))
                a = await self._answer(q["method"], p)
                self.send({"id": q["id"], **({"error": {"code": -1, "message": str(a)}}
                                             if isinstance(a, SignalRefuses) else {"result": a})})

    async def _answer(self, method, p):
        if method == "listCalls":
            return self.left_over
        if method == "acceptCall":
            self.event(p["callId"], "CONNECTING")
            if self.relays:
                asyncio.get_running_loop().call_later(0.05, self.event, p["callId"], "CONNECTED")
        elif method == "listDevices":
            if self.dead:
                self.dead -= 1
                return SignalRefuses("Failed to get linked devices")
            return [{"id": 1}]
        elif method == "startCall":
            await self.line(900)
            self.event(900, "RINGING_OUTGOING", out=True)
            self.path_news(900, "RINGING_OUTGOING", out=True)
            if self.answers and self.relays:
                asyncio.get_running_loop().call_later(0.1, self.event, 900, "CONNECTED", True)
            return {"callId": 900, "state": "RINGING_OUTGOING"}
        elif method in ("hangupCall", "rejectCall"):
            self.end(p["callId"], "local_hangup" if method == "hangupCall" else "rejected")
        return None

    def send(self, d) -> None:
        self._w.write(json.dumps({"jsonrpc": "2.0", **d}).encode() + b"\n")

    def event(self, cid, state, out=False, **more) -> None:
        line = self.lines.get(cid)
        self.send({"method": "callEvent", "params": {"subscription": 0, "result": {
            "callId": cid, "state": state, "isOutgoing": out,
            **({"inputDeviceName": line.device} if line else {}), **more}}})

    async def line(self, cid) -> Line:
        self.lines[cid] = await Line(self.folder / f"call-{cid}.sock").open()
        return self.lines[cid]

    async def ring(self, cid, **who) -> Line:
        line = await self.line(cid)
        self.event(cid, "RINGING_INCOMING", **who)
        self.path_news(cid, "RINGING_INCOMING", **who)
        return line

    def path_news(self, cid, state, out=False, **who) -> None:
        """signal-cli passes on what the tunnel says, as the reason of an event."""
        if self.path:
            self.event(cid, state, out, reason=f"path_allowed:{self.path}", **who)
        if self.says_no_relays:                # this once
            self.relays, self.says_no_relays = True, False
            self.event(cid, state, out, reason="no_relays", **who)

    def end(self, cid, reason) -> None:
        if cid in self.lines:
            self.lines[cid].close()
            self.event(cid, "ENDED", reason=reason)

    def did(self, method) -> list[dict]:
        return [p for m, p in self.asked if m == method]


async def until(what, secs=12.0):
    end = time.monotonic() + secs
    while not what():
        assert time.monotonic() < end, "it didn't happen"
        await asyncio.sleep(0.02)


class House:
    """The console with calls on, and a chat Alice answers in."""

    def __init__(self, folder: Path) -> None:
        self.folder, self.posts, self.reply, self.ready = folder, [], "All good here.", True

    async def __aenter__(self) -> "House":
        self.signal = await Signal(self.folder).open()
        self.policy(POLICY)
        self.bridge = bridge.Bridge(self.folder, session.Deps(
            post=self._post, chat_log=self.log, server_ready=self._server_ready))
        self._run = asyncio.create_task(self.bridge.run())
        if (self.folder / "policy.json").exists():
            await until(lambda: self.signal.did("listCalls"))
        return self

    async def __aexit__(self, *_exc) -> None:
        self._run.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._run

    def policy(self, p) -> None:
        (self.folder / "policy.json").write_text(p if isinstance(p, str) else json.dumps(p))

    def log(self, thread) -> Path:
        return self.folder / f"chat-{thread or 'owner'}.jsonl"

    def write(self, thread, **row) -> dict:
        row = {"id": os.urandom(4).hex(), "at": str(time.time()), **row}
        with self.log(thread).open("a") as fh:
            fh.write(json.dumps(row) + "\n")
        return row

    def answer(self, thread, text, to=None, **more) -> dict:
        """Alice's answer to what was last said on the phone, or ``to`` that time."""
        return self.write(thread, **{"from": "alice"}, kind="reply", text=text, in_reply_to=to or self.at, **more)

    async def _server_ready(self) -> bool:
        if isinstance(self.ready, Exception):
            raise self.ready
        return self.ready

    async def _post(self, text, thread, client_id) -> None:
        self.posts.append((text, thread))
        self.at = self.write(thread, **{"from": thread or "jason"}, text=text, client_id=client_id)["at"]
        if self.reply:
            self.answer(thread, self.reply)

    async def request(self, **req):
        r, w = await asyncio.open_unix_connection(str(self.folder / "bridge.sock"))
        w.write(json.dumps(req).encode() + b"\n")
        self._open = w                     # a writer nobody holds closes itself
        return json.loads(await r.readline()), r

    async def answered(self, line: Line) -> None:
        """Connected, and her first words are over."""
        await until(lambda: line.loud)
        await until(lambda: not line.loud)

    async def over(self) -> None:
        await until(lambda: self.bridge.call is None)


@pytest.fixture
def house(monkeypatch, tmp_path):
    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    monkeypatch.setattr(voice, "VOICE_BACKEND", "fake")
    monkeypatch.setattr(voice, "_ENGINES", {"stt": voice.FakeSTT(), "tts": voice.FakeTTS()})
    monkeypatch.setattr(voice, "_STT_SEM", asyncio.Semaphore(1))
    monkeypatch.setattr(voice, "_TTS_SEM", asyncio.Semaphore(1))
    monkeypatch.setattr(vad, "_VAD", {})
    monkeypatch.setattr(bridge, "POLICY_EVERY_S", 0.1)
    # Clips would be kept here, if a call kept any.
    monkeypatch.setenv("ALICE_CONSOLE_VOICE_CLIPS_DIR", str(tmp_path / "clips"))
    monkeypatch.setattr(voice._clips, "CLIPS_DIR", tmp_path / "clips")
    folder = Path(tempfile.mkdtemp(prefix="calls-", dir="/tmp"))    # a socket's path must be short
    yield House(folder)
    shutil.rmtree(folder, ignore_errors=True)


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 60))


# -- a conversation ---------------------------------------------------------


def test_a_whole_call(house, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)

    async def go():
        async with house as h:
            line = await h.signal.ring(7, number=SAM)
            await h.answered(line)
            assert h.signal.did("acceptCall") == [{"callId": 7}]
            call, node = h.bridge.call, h.bridge.call._turns._p
            line.say(tone(1.6))
            await until(lambda: h.posts)
            await until(lambda: line.loud)                    # her answer
            assert h.posts == [("hello alice this is a voice test", "sam")]      # in Sam's own chat
            assert call.metrics and call.metrics[0]["total_ms"] < 6000
            h.signal.end(7, "remote_hangup")
            await h.over()
            assert h.signal.did("hangupCall") == []           # they hung up; nothing left to end
            assert node.returncode is not None
            assert not list(h.folder.glob("call-*.sock"))
            assert len(asyncio.all_tasks()) <= 8              # the stand-ins' own

    run(go())
    assert not (tmp_path / "clips").exists()                  # nothing recorded
    assert "hello alice" not in caplog.text                   # nor in the log


def test_talking_over_her_stops_her(house):
    async def go():
        async with house as h:
            h.reply = " ".join(["This is one of many long sentences that she has to say today."] * 12)
            line = await h.signal.ring(7, number=ROBIN)
            await h.answered(line)
            line.say(tone(1.6))
            await until(lambda: h.posts)
            assert h.posts[0][1] is None                      # the owner's chat is the default one
            await until(lambda: line.loud)
            h.reply = ""
            line.say(tone(3.0))
            await until(lambda: not any(x > 300 for x in line.heard[-60:]) and len(line.heard) > 60, 8)
            await until(lambda: len(h.posts) == 2)            # and what they said then goes out too
            assert not any(sp.kind == "answer" for sp in h.bridge.call._speech)

    run(go())


def test_a_noise_is_not_a_message(house):
    async def go():
        async with house as h:
            line = await h.signal.ring(7, number=ROBIN)
            await h.answered(line)
            line.say(tone(1.5, hz=3200))                      # a squeal: loud, but no words
            await asyncio.sleep(5)
            assert h.posts == []

    run(go())


def test_she_answers_the_phone(house, monkeypatch, caplog):
    """A greeting made beforehand, half a second after connecting at most, however slow the voice is."""
    caplog.set_level(logging.INFO)
    make = voice.FakeTTS.synth
    monkeypatch.setattr(voice.FakeTTS, "synth", lambda self, t, voice=None: (time.sleep(0.05), make(self, t, voice))[1])

    async def go():
        async with house as h:
            hello = phrases.greeting("Sam")
            assert "Sam" in hello
            await until(lambda: h.bridge._phrases.sound(hello) is not None)
            monkeypatch.setattr(voice.FakeTTS, "synth", lambda *_a: time.sleep(30))
            line = await h.signal.ring(7, number=SAM)
            await until(lambda: line.heard)
            t = time.monotonic()
            await until(lambda: line.loud, 2)
            assert time.monotonic() - t < 0.6

    run(go())
    assert "greeting" in caplog.text and "CONNECTED after" in caplog.text


def test_they_can_talk_over_the_greeting(house, monkeypatch):
    monkeypatch.setattr(phrases, "greeting", lambda _n: "x" * 200)
    monkeypatch.setattr(session, "greeting", lambda _n: "x" * 200)           # 1.5 s of beep

    async def go():
        async with house as h:
            h.reply = ""
            line = await h.signal.ring(7, number=ROBIN)
            await until(lambda: line.loud)
            line.say(tone(1.6))
            await until(lambda: h.posts)
            assert not any(sp.kind == "greeting" for sp in h.bridge.call._speech)

    run(go())


@pytest.fixture
def spoken(monkeypatch):
    """What really went out to the caller, and when."""
    out = []
    first = session.Call._first_sound
    monkeypatch.setattr(session.Call, "_first_sound", lambda self, sp: (
        None if sp.begun else out.append((time.monotonic(), sp.kind, sp.text)), first(self, sp))[1])
    return out


def kinds(spoken):
    return [k for _, k, _ in spoken]


def test_a_long_wait_is_never_silent(house, monkeypatch, spoken):
    monkeypatch.setattr(session, "FILL_AFTER_S", (0.6, 2.0))

    async def go():
        async with house as h:
            h.reply = ""
            line = await h.signal.ring(7, number=ROBIN)
            await h.answered(line)
            line.say(tone(1.6))
            await until(lambda: h.posts)
            sent = time.monotonic()
            h.write(None, **{"from": "alice"}, kind="status", text="A job is finished.")
            await asyncio.sleep(3.5)
            assert kinds(spoken) == ["greeting", "filler", "filler"]          # and no third
            (t1, _, one), (t2, _, two) = spoken[1:]
            assert one in phrases.FILLERS[0] and two in phrases.FILLERS[1] and one != two
            assert 0.5 < t1 - sent < 1.2 and 1.9 < t2 - sent < 2.8
            h.answer(None, "Here it is.")
            await until(lambda: len(spoken) == 4)
            await asyncio.sleep(1.5)
            assert spoken[3:] and spoken[3][1:] == ("answer", "Here it is.") and len(spoken) == 4

    run(go())


def test_no_filler_once_the_answer_is_there(house, monkeypatch, spoken):
    monkeypatch.setattr(session, "FILL_AFTER_S", (0.3, 0.6))

    async def go():
        async with house as h:
            line = await h.signal.ring(7, number=ROBIN)
            await h.answered(line)
            line.say(tone(1.6))
            await until(lambda: "answer" in kinds(spoken))
            await asyncio.sleep(2)
            assert kinds(spoken) == ["greeting", "answer"]

    run(go())


def test_a_filler_waits_until_they_stop_talking_and_is_not_used_up(house, monkeypatch, spoken):
    """In the first real call the one there was fell due while he was talking, and was gone."""
    monkeypatch.setattr(session, "FILL_AFTER_S", (1.0, 30))

    async def go():
        async with house as h:
            h.reply = ""
            line = await h.signal.ring(7, number=ROBIN)
            await h.answered(line)
            monkeypatch.setenv("ALICE_CONSOLE_VOICE_FAKE_TEXT", "is the front door locked tonight")
            line.say(tone(1.6))
            await until(lambda: h.posts)
            monkeypatch.setenv("ALICE_CONSOLE_VOICE_FAKE_TEXT", "please also check the big garage window upstairs")
            await asyncio.sleep(0.4)
            line.say(tone(2.4))
            began = time.monotonic()
            await until(lambda: "filler" in kinds(spoken))
            assert time.monotonic() - began > 2.4
            assert len(h.posts) == 2

    run(go())


# -- a second sentence while she is thinking -------------------------------------


async def ask_twice(h, monkeypatch, first, second):
    """Two sentences, the second while she thinks about the first. Then the answer
    to the first arrives, as in the first real call. Returns the line."""
    h.reply = ""
    line = await h.signal.ring(7, number=ROBIN)
    await h.answered(line)
    monkeypatch.setenv("ALICE_CONSOLE_VOICE_FAKE_TEXT", first)
    line.say(tone(1.6))
    await until(lambda: h.posts)
    h.first = h.at
    monkeypatch.setenv("ALICE_CONSOLE_VOICE_FAKE_TEXT", second)
    line.say(tone(0.35 * len(second.split())))
    return line


def test_a_second_question_does_not_cost_the_first_answer(house, monkeypatch, spoken):
    monkeypatch.setattr(session, "FILL_AFTER_S", (60, 60))

    async def go():
        async with house as h:
            await ask_twice(h, monkeypatch, "is the front door locked", "what about the garage")
            await until(lambda: len(h.posts) == 2)
            assert h.posts[1][0] == "what about the garage"        # by itself: the first has its own turn
            h.answer(None, "The front door is locked.", to=h.first)
            await until(lambda: "answer" in kinds(spoken), 2)
            h.answer(None, "The garage is open.")
            await until(lambda: kinds(spoken).count("answer") == 2)
            assert [t for _, k, t in spoken if k == "answer"] == ["The front door is locked.", "The garage is open."]
            assert [m["turn"] for m in h.bridge.call.metrics] == [1, 2]

    run(go())


def test_one_answer_to_both(house, monkeypatch, spoken):
    monkeypatch.setattr(session, "FILL_AFTER_S", (1.0, 1.5))

    async def go():
        async with house as h:
            await ask_twice(h, monkeypatch, "is the front door locked", "what about the garage")
            await until(lambda: len(h.posts) == 2)
            h.answer(None, "Both are locked.", also_in_reply_to=[h.first])
            await until(lambda: "answer" in kinds(spoken))
            await asyncio.sleep(2.5)
            assert kinds(spoken)[-1] == "answer" and not h.bridge.call._turns.waiting

    run(go())


def test_a_correction_does(house, monkeypatch, spoken, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(session, "FILL_AFTER_S", (60, 60))

    async def go():
        async with house as h:
            await ask_twice(h, monkeypatch, "is the front door locked", "no wait I meant the garage")
            await until(lambda: len(h.posts) == 2)
            assert "is the front door locked" in h.posts[1][0]     # she sees what it corrects
            h.answer(None, "The front door is locked.", to=h.first)
            await asyncio.sleep(1)
            h.answer(None, "The garage is open.")
            await until(lambda: "answer" in kinds(spoken))
            assert [t for _, k, t in spoken if k == "answer"] == ["The garage is open."]

    run(go())
    assert '"not_said": "overtaken"' in caplog.text


def test_can_you_hear_me_is_answered_at_once_and_costs_nothing(house, monkeypatch, spoken):
    monkeypatch.setattr(session, "FILL_AFTER_S", (60, 60))

    async def go():
        async with house as h:
            await ask_twice(h, monkeypatch, "is the front door locked", "can you hear me")
            await until(lambda: "filler" in kinds(spoken))
            assert spoken[-1][2] in phrases.CHECKS and len(h.posts) == 1
            h.answer(None, "The front door is locked.", to=h.first)
            await until(lambda: "answer" in kinds(spoken))

    run(go())


def test_talking_over_a_filler_does_not_cost_the_answer(house, monkeypatch, spoken):
    monkeypatch.setattr(session, "FILL_AFTER_S", (0.2, 60))
    monkeypatch.setattr(phrases.Phrases, "pick", lambda self, _p: "y" * 200)

    async def go():
        async with house as h:
            await ask_twice(h, monkeypatch, "is the front door locked", "")
            await until(lambda: "filler" in kinds(spoken))
            monkeypatch.setenv("ALICE_CONSOLE_VOICE_FAKE_TEXT", "what about the garage")
            h.signal.lines[7].say(tone(1.6))
            h.answer(None, "The front door is locked.", to=h.first)
            await until(lambda: "answer" in kinds(spoken))
            assert spoken[-1][2] == "The front door is locked."

    run(go())


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
@pytest.mark.parametrize("text,check,changes", [
    ("Can you hear me?", True, False), ("Hello? Alice? Are you there?", True, False), ("Hello?", True, False),
    ("Hello Alice, what time is it?", False, False), ("Can you hear me better than before?", False, False),
    ("Okay.", False, False), ("Wait.", False, True),
    ("No, tomorrow.", False, True), ("Oh sorry, not that one.", False, True), ("in Oslo", False, True),
    ("Actually, make it six.", False, True), ("Forget it.", False, True), ("I don't need it, never mind.", False, True),
    ("What about the gym?", False, False), ("And in the barn?", False, False), ("Norway is nice.", False, False),
])
def test_what_changes_the_matter(text, check, changes):
    src = (_CONSOLE_DIR.parents[1] / "web_components/alice_chat/src/turn-machine.js").as_uri()
    r = subprocess.run(["node", "--input-type=module"], text=True, capture_output=True, timeout=30, input=(
        f"const T = await import({json.dumps(src)}); const t = {json.dumps(text)};"
        "console.log(JSON.stringify([T.tmChecksLine(t), T.tmChangesMatter(t)]))"))
    assert json.loads(r.stdout) == [check, changes], r.stderr


# -- from her answer to the first sound --------------------------------------------


@pytest.mark.parametrize("text,pieces", [
    ("It is running again. All good.", ["It is running again.", "All good."]),
    ("The pump in the barn has been running again since about ten this morning, and it is warm in there, so all is well.",
     ["The pump in the barn has been running again since about ten this morning,", "and it is warm in there, so all is well."]),
    ("**Done:** it's at 20%.", None),
])
def test_speech_begins_with_a_short_piece_and_never_asks_a_model(monkeypatch, text, pieces):
    monkeypatch.setattr(session.speakable, "_backend", lambda *_a: pytest.fail("asked a model"))
    got = session.sentences(text)
    assert got == pieces if pieces else ("*" not in " ".join(got) and "percent" in " ".join(got))


def test_every_step_is_measured_and_no_word_is_logged(house, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)

    async def go():
        async with house as h:
            h.reply = ""
            line = await h.signal.ring(7, number=ROBIN)
            await h.answered(line)
            line.say(tone(1.6))
            await until(lambda: h.posts)
            assert (await h.request(op="began", at=h.at))[0] == {"ok": True}
            h.answer(None, "It is locked.")
            await until(lambda: h.bridge.call.metrics)
            [m] = h.bridge.call.metrics
            steps = [f"{k}_ms" for k in ("pause", "words", "post", "wake", "think", "voice", "floor")]
            assert set(steps) <= set(m) and abs(sum(m[k] for k in steps) - m["total_ms"]) <= 7

    run(go())
    assert "calls: times" in caplog.text and "voice test" not in caplog.text and "locked" not in caplog.text


def test_she_is_told_at_once_that_something_was_said(house):
    async def go():
        async with house as h:
            daemon = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            daemon.bind(str(h.folder / "wake.sock"))
            daemon.setblocking(False)
            line = await h.signal.ring(7, number=ROBIN)
            await h.answered(line)
            line.say(tone(1.6))
            await until(lambda: h.posts)
            assert json.loads(await asyncio.wait_for(asyncio.get_running_loop().sock_recv(daemon, 999), 1)) == {"op": "wake"}
            daemon.close()                                    # restarting: the call goes on without
            line.say(tone(1.6))
            await until(lambda: len(h.posts) == 2)

    run(go())


# -- a call that doesn't connect ---------------------------------------------------


class Daemon:
    """The daemon's end of wake.sock."""

    def __init__(self, folder):
        self.got = []
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.sock.bind(str(folder / "wake.sock"))
        self.sock.setblocking(False)

    def told(self):
        with contextlib.suppress(BlockingIOError):
            while True:
                self.got.append(json.loads(self.sock.recv(999)))
        return [m for m in self.got if m["op"] != "wake"]


@pytest.fixture
def quick(monkeypatch):
    monkeypatch.setattr(session, "CONNECT_S", 0.5)
    monkeypatch.setattr(bridge, "RING_BACK_S", 1.0)
    monkeypatch.setattr(bridge, "LINE_CHECK_S", (0.0, 0.1, 0.1))


def test_without_relay_servers_she_ends_the_call_and_rings_back(house, quick, spoken, caplog):
    caplog.set_level(logging.INFO)

    async def go():
        async with house as h:
            d = Daemon(h.folder)
            h.signal.relays, h.signal.dead = False, 1         # the dead connection behind it
            await h.signal.ring(7, number=ROBIN)
            await until(lambda: h.signal.did("hangupCall") == [{"callId": 7}], 2)
            h.signal.relays = True
            await until(lambda: h.signal.did("startCall") == [{"recipient": [ROBIN]}])
            assert len(h.signal.did("listDevices")) == 2      # she made sure of the connection first
            await h.answered(h.signal.lines[900])
            assert spoken[0][2] == phrases.ring_back("Robin")
            h.signal.lines[900].say(tone(1.6))                # an ordinary call from here on
            await until(lambda: h.posts)
            h.signal.end(900, "remote_hangup")
            await h.over()
            await asyncio.sleep(1.5)
            assert len(h.signal.did("startCall")) == 1 and d.told() == []

    run(go())
    assert "accepted after" in caplog.text and "didn't connect" in caplog.text


@pytest.mark.parametrize("why", ["still no relays", "not picked up", "signal-cli stays cut off"])
def test_if_calling_back_fails_too_she_writes_once(house, quick, why):
    async def go():
        async with house as h:
            d = Daemon(h.folder)
            h.signal.relays, h.signal.dead = False, 99 if why == "signal-cli stays cut off" else 0
            await h.signal.ring(7, number=ROBIN)
            await until(lambda: h.signal.did("hangupCall"))
            if why == "not picked up":
                h.signal.relays, h.signal.answers = True, False
            await until(lambda: d.told())
            await h.over()
            # They try again and it fails again: no second ring, only the message.
            h.signal.relays = False
            await h.signal.ring(8, number=ROBIN)
            await until(lambda: len(d.told()) == 2)
            await asyncio.sleep(1.5)
            assert d.told() == [{"op": "no_line", "person": "robin"}] * 2
            assert len(h.signal.did("startCall")) == (0 if why == "signal-cli stays cut off" else 1)
            assert h.bridge.call is None

    run(go())


def test_an_empty_list_is_not_waited_for(house, quick, monkeypatch):
    monkeypatch.setattr(session, "CONNECT_S", 30)

    async def go():
        async with house as h:
            h.signal.relays, h.signal.says_no_relays = False, True
            await h.signal.ring(7, number=ROBIN)
            await until(lambda: h.signal.did("hangupCall") == [{"callId": 7}], 1)
            await until(lambda: h.signal.did("startCall"))
            await h.answered(h.signal.lines[900])
            assert h.signal.did("startCall") == [{"recipient": [ROBIN]}]

    run(go())


def direct(h, path="direct"):
    h.policy({**POLICY, "people": [{**p, "path": path} for p in POLICY["people"]]})


async def policy_read(h, path="direct"):
    await until(lambda: h.bridge._policy and h.bridge._policy.people["robin"].path == path)


def test_no_direct_way_is_said_in_writing_and_nobody_calls_back(house, quick):
    async def go():
        async with house as h:
            d = Daemon(h.folder)
            direct(h)
            await policy_read(h)
            h.signal.relays, h.signal.path = False, "direct"
            await h.signal.ring(7, number=ROBIN)
            await until(lambda: d.told() == [{"op": "no_direct", "person": "robin"}])
            await asyncio.sleep(1.2)
            assert h.signal.did("hangupCall") == [{"callId": 7}] and h.signal.did("startCall") == []

    run(go())


@pytest.mark.parametrize("tunnel", [None, "relay", "direct_first"])
@pytest.mark.parametrize("calling", [False, True])
def test_direct_only_never_becomes_a_relay_without_a_word(house, quick, monkeypatch, caplog, tunnel, calling):
    """An old signal-call-tunnel doesn't know the setting and would use one."""
    monkeypatch.setattr(session, "PATH_CHECK_S", 0.3)

    async def go():
        async with house as h:
            direct(h)
            await policy_read(h)
            h.signal.path, h.signal.answers = tunnel, False
            if calling:
                await h.request(op="call", to="robin", opening="Hi")
            else:
                await h.signal.ring(7, number=ROBIN)
            await until(lambda: h.signal.did("hangupCall"), 3)
            await h.over()
            assert h.signal.did("acceptCall") == [] and h.bridge._last.reason == "no_direct_program"

    run(go())
    assert "bin/alice-call-tunnel" in caplog.text


@pytest.mark.parametrize("path,over", [("direct", True), ("direct_first", False), ("relay", False)])
def test_which_way_the_sound_went_is_logged_and_checked(house, caplog, path, over):
    caplog.set_level(logging.INFO)

    async def go():
        async with house as h:
            direct(h, path)
            await policy_read(h, path)
            h.signal.path = path
            line = await h.signal.ring(7, number=ROBIN)
            await h.answered(line)
            h.signal.event(7, "CONNECTED", reason="path:direct")
            await asyncio.sleep(0.2)
            assert h.bridge.call is not None
            h.signal.event(7, "CONNECTED", reason="path:relay")
            await asyncio.sleep(0.5)
            assert (h.bridge.call is None) is over

    run(go())
    assert "path:direct" in caplog.text


def test_a_path_nobody_knows_means_no_calls(tmp_path):
    p = tmp_path / "policy.json"
    p.write_text(json.dumps({**POLICY, "people": [{**POLICY["people"][0], "path": "straight"}]}))
    assert bridge.read_policy(p) is None
    p.write_text(json.dumps(POLICY))                          # from before there was a choice
    assert {c.path for c in bridge.read_policy(p).people.values()} == {"relay"}


def test_they_give_up_first(house, quick):
    async def go():
        async with house as h:
            d = Daemon(h.folder)
            h.signal.relays = False
            await h.signal.ring(7, number=ROBIN)
            await until(lambda: h.signal.did("acceptCall"))
            h.signal.end(7, "remote_hangup")
            await h.over()
            await asyncio.sleep(1)
            assert h.signal.did("startCall") == [] and d.told() == []

    run(go())


def test_they_call_again_while_she_rings_back(house, quick, monkeypatch):
    monkeypatch.setattr(bridge, "RING_BACK_S", 5.0)

    async def go():
        async with house as h:
            d = Daemon(h.folder)
            h.signal.relays, h.signal.answers = False, False
            await h.signal.ring(7, number=ROBIN)
            await until(lambda: h.signal.did("startCall"))
            h.signal.relays = True
            line = await h.signal.ring(8, number=ROBIN)
            await h.answered(line)                            # theirs goes through
            assert {"callId": 900} in h.signal.did("hangupCall") and h.signal.did("rejectCall") == []
            assert h.bridge.call.call_id == 8 and d.told() == []

    run(go())


def test_she_says_so_when_the_chat_is_down(house, monkeypatch):
    async def go():
        async with house as h:
            async def broken(*_a):
                raise OSError("down")

            line = await h.signal.ring(7, number=ROBIN)
            await h.answered(line)
            h.bridge.call._deps = session.Deps(post=broken, chat_log=h.log, server_ready=h._server_ready)
            line.say(tone(1.6))
            await until(lambda: line.loud)
            assert h.bridge.call is not None

    run(go())


# -- only what belongs to the call is read out ---------------------------------


@pytest.fixture
def said(monkeypatch):
    out = []
    say = session.Call.say
    monkeypatch.setattr(session.Call, "say", lambda self, t, *a: (out.append(t), say(self, t, *a))[1])
    monkeypatch.setattr(session, "FILL_AFTER_S", (60, 60))
    return out


@pytest.mark.parametrize("who,thread", [(ROBIN, None), (SAM, "sam")])
def test_answers_to_typed_messages_stay_in_the_console(house, said, who, thread):
    me = {"from": thread or "jason"}

    async def go():
        async with house as h:
            h.reply = ""
            before = h.write(thread, **me, text="what did the doctor say", client_id="web-1", queued=True)
            line = await h.signal.ring(7, number=who)
            await h.answered(line)
            del said[:]                                                   # her greeting
            private = [h.answer(thread, "SECRET 1", to=before["at"])]     # asked before the call
            line.say(tone(1.6))
            await until(lambda: h.posts)
            typed = h.write(thread, **me, text="and the bank", client_id="web-2")
            private += [
                h.answer(thread, "SECRET 2", to=typed["at"]),             # typed during it
                h.write(thread, **{"from": "alice"}, kind="reply", text="SECRET 3"),      # doesn't say
                h.write(thread, **{"from": "alice"}, text="SECRET 4"),
                h.answer(thread, "SECRET 5", to="2020-01-01T00:00:00+00:00"),             # another call
                h.write(thread, **{"from": "alice"}, kind="status", text="SECRET 6", in_reply_to=h.at),
            ]
            await asyncio.sleep(0.5)
            assert said == []
            real = h.answer(thread, "Seventy degrees.")
            await until(lambda: said)
            await until(lambda: line.loud)
            assert said == ["Seventy degrees."]
            # What was typed is answered as always: in the chat, and with a notification.
            assert not any(h.bridge.heard(r) for r in private) and h.bridge.heard(real)
            assert "SECRET 2" in h.log(thread).read_text()

    run(go())


@pytest.mark.parametrize("how", ["joined", "same second"])
def test_an_answer_to_both_is_only_mentioned(house, said, how):
    async def go():
        async with house as h:
            h.reply = ""
            line = await h.signal.ring(7, number=ROBIN)
            await h.answered(line)
            del said[:]
            line.say(tone(1.6))
            await until(lambda: h.posts)
            typed = h.write(None, **{"from": "jason"}, text="and the bank", client_id="web-2",
                            **({"at": h.at} if how == "same second" else {}))
            both = h.answer(None, "SECRET", **({"also_in_reply_to": [typed["at"]]} if how == "joined" else {}))
            await until(lambda: said)
            assert said == [session.ELSEWHERE] and not h.bridge.heard(both)

    run(go())


# -- the status page has to know what a call is --------------------------------


@pytest.mark.parametrize("ready", [False, OSError("down")])
def test_no_calls_with_an_older_status_page(house, ready, caplog):
    async def go():
        async with house as h:
            h.ready = ready
            await h.signal.ring(7, number=ROBIN)
            await until(lambda: h.signal.did("rejectCall") == [{"callId": 7}])
            await h.over()
            assert (await h.request(op="call", to="sam", opening="Hi"))[0] == {"ok": False, "error": "unavailable"}
            assert h.signal.did("acceptCall") == h.signal.did("startCall") == []
            h.ready = True                                    # restarted: works without touching the console
            await h.signal.ring(8, number=ROBIN)
            await until(lambda: h.signal.did("acceptCall") == [{"callId": 8}])

    run(go())
    assert "status page" in caplog.text


@pytest.mark.parametrize("status,body,known", [
    (200, {"voice_modes": ["conversation", "call"]}, True),
    (200, {"voice_modes": ["conversation", "table", "counselor"]}, False),
    (404, {"error": "not found"}, False),                     # from before calls
])
def test_the_console_asks_before_every_message(monkeypatch, status, body, known):
    pytest.importorskip("ruamel.yaml")         # the console's own deps: CI has them in its console job
    main = importlib.import_module("backend.main")
    asked = []

    class Client:
        async def get(self, path, **_kw):
            asked.append(("GET", path))
            return types.SimpleNamespace(status_code=status, json=lambda: body)

        async def post(self, path, json):
            asked.append(("POST", json["voice_mode"]))
            return types.SimpleNamespace(raise_for_status=lambda: None)

    async def client():
        return Client()

    monkeypatch.setattr(main, "_chat_client", client)

    async def go():
        if known:
            await main._post_call_message("hello", None, "call-1")
        else:
            with pytest.raises(RuntimeError):
                await main._post_call_message("hello", None, "call-1")

    run(go())
    assert asked == [("GET", "/api/chat/voice-modes")] + ([("POST", "call")] if known else [])


# -- how long a call lasts -----------------------------------------------------


def test_a_call_ends_after_its_time_with_a_warning(house, said, monkeypatch):
    monkeypatch.setattr(session, "WARN_S", 3.0)

    async def go():
        house.policy = lambda _p: (house.folder / "policy.json").write_text(
            json.dumps({**POLICY, "max_minutes": 0.1}))
        async with house as h:
            line = await h.signal.ring(7, number=ROBIN)
            await until(lambda: any("hang up soon" in t for t in said))
            assert h.bridge.call is not None
            await until(lambda: not line.loud)
            await h.over()
            assert h.signal.did("hangupCall") == [{"callId": 7}]
            assert ["hang up now" in t for t in said] == [False, False, True]

    run(go())


@pytest.mark.parametrize("doc,secs", [({}, 3600), ({"max_minutes": 5}, 300)])
def test_an_hour_unless_the_settings_say_otherwise(tmp_path, doc, secs):
    (tmp_path / "policy.json").write_text(json.dumps({**POLICY, **doc}))
    assert bridge.read_policy(tmp_path / "policy.json").max_s == secs


@pytest.mark.parametrize("owes_an_answer", [False, True])
def test_a_long_silence_ends_the_call(house, said, monkeypatch, owes_an_answer):
    async def go():
        async with house as h:
            h.reply = ""
            line = await h.signal.ring(7, number=ROBIN)
            await h.answered(line)
            if owes_an_answer:
                line.say(tone(1.6))
                await until(lambda: h.posts)
            monkeypatch.setattr(session, "IDLE_S", 1.0)
            await h.over()
            assert h.signal.did("hangupCall") == [{"callId": 7}]
            assert ("I'll write you the answer" in said[-1]) is owes_an_answer

    run(go())


def test_hanging_up_does_not_wait_for_ever_for_her_to_finish(house, monkeypatch):
    monkeypatch.setattr(session, "END_GRACE_S", 0.2)
    monkeypatch.setattr(session, "END_MAX_S", 0.5)

    async def go():
        async with house as h:
            line = await h.signal.ring(7, number=ROBIN)
            await h.answered(line)
            h.bridge.call._speech.append(session.Speech("…"))  # speech that never gets ready
            h.bridge.call.end_soon()
            await h.over()

    run(go())


# -- the wait before her turn ---------------------------------------------------


def turn_end(partials, final):
    """One spoken utterance through the real driver, in 20 ms steps on an injected
    clock: a second of quiet, a second of speech, quiet. How long after the last word
    its turn ends, and is sent.

    ``partials``: (from this time after the first word on, the words so far)."""
    script = """
const {CallTurns} = await import(%s);
const [partials, final] = %s;
const t = new CallTurns(), RATE = 48000, N = 960, out = {};
let id = null, ended = null;
const run = (req) => { for (const e of t.step(req).fx) {
  if (e.do === "stream_start") id = e.id;
  if (e.do === "stream_final") { out.end = req.at - 2000; ended = req.at; }
  if (e.do === "send") out.sent = req.at - 2000;
} };
for (let at = 20; at <= 7000; at += 20) {
  const b = Buffer.alloc(N * 2);
  for (let i = 0; i < N; i++) {
    const s = (at - 20) / 1000 + i / RATE;
    b.writeInt16LE(Math.round(s >= 1 && s < 2 ? 9000 * Math.sin(2 * Math.PI * 300 * s) : 20 * Math.sin(i * i)), i * 2);
  }
  run({t: "pcm", at, rate: RATE, b64: b.toString("base64"), playing: false});
  const now = partials.filter(([from]) => at >= 1000 + from).pop();
  if (at %% 400 === 0 && id && now && ended == null) {
    const words = now[1].split(" "), t0 = t.stream.t0;      // evenly spaced; the last one ends at 2000 ms
    run({t: "partial", at, id, msg: {text: now[1], stable: words.length, audio_ms: at - t0, stable_ms: at - t0,
      words: words.map((w, i) => [w, (1000 + 1000 * i / words.length - t0) / 1000, (1000 + 1000 * (i + 1) / words.length - t0) / 1000])}});
  }
  if (ended === at) run({t: "final", at, id, res: {text: final, speech_s: 1}});
}
console.log(JSON.stringify(out));
""" % (json.dumps((Path(session.__file__).parent / "turn_driver.mjs").as_uri()), json.dumps([partials, final]))
    r = subprocess.run(["node", "--input-type=module"], input=script, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
@pytest.mark.parametrize("partials,final,end,sent", [
    # Sounds finished.
    ([(400, "is the front door locked?")], "Is the front door locked?", 1500, 1500),
    ([(400, "thanks alice, that is all.")], "Thanks Alice, that is all.", 1500, 1500),
    # Trails off.
    ([(400, "can you turn on the")], "Can you turn on the", 2500, 2500),
    ([(400, "well um I think.")], "Well, um, I think.", 2500, 2500),
    # It sounds finished only once the recogniser has heard the silence after it.
    ([(400, "is the front door locked"), (1600, "is the front door locked?")], "Is the front door locked?", 1500, 1500),
    # The whole sentence reads differently from what was heard while they spoke.
    ([(400, "turn it off.")], "Turn it off and", 1500, 2500),
])
def test_how_long_she_waits_after_the_last_word(partials, final, end, sent):
    got = turn_end(partials, final)
    assert abs(got["end"] - end) <= 40 and abs(got["sent"] - sent) <= 40, got


def test_a_short_last_word_is_not_forgotten(tmp_path):
    """The recogniser leaves it out of the passes after the one that heard it."""
    outs = [("s1", "Thanks Alice, that is all.", 1.2), ("s1", "Thanks Alice, that is", 0), ("s1", "Thanks Alice, that is", 0),
            ("s1", "Thanks Alice, that is a", 1.4),           # it listened again: that counts
            ("s2", "Thanks", 0)]                              # and another utterance starts afresh
    told = []

    async def go():
        call = session.Call(session.Caller("robin", "Robin", None, (ROBIN,)), None, tmp_path, None, call_id=7)

        async def ask(_t, id, msg):
            told.append(msg["text"])
            return []

        call._turns = types.SimpleNamespace(ask=ask)
        for sid, text, model_s in outs:
            await call._partial(types.SimpleNamespace(
                id=sid, closed=False, busy=True, due=lambda: False,
                partial=lambda text=text, model_s=model_s: {"text": text, "model_s": model_s}))

    run(go())
    assert told == ["Thanks Alice, that is all."] * 3 + ["Thanks Alice, that is a", "Thanks"]


# -- who may call -----------------------------------------------------------


@pytest.mark.parametrize("who", [
    {"number": STRANGER},
    {"uuid": "99999999-0000-0000-0000-000000000000"},
    {},                                                       # hidden
    {"number": STRANGER, "name": "Robin", "uuid": "robin"},   # says they are
])
def test_strangers_are_turned_away(house, who, caplog):
    caplog.set_level(logging.INFO)

    async def go():
        async with house as h:
            await h.signal.ring(7, **who)
            await until(lambda: h.signal.did("rejectCall"))
            assert h.signal.did("acceptCall") == [] and h.bridge.call is None

    run(go())
    assert "turned away" in caplog.text and STRANGER not in caplog.text


def test_known_by_account_id_when_the_number_is_hidden(house):
    async def go():
        async with house as h:
            await h.signal.ring(7, uuid=SAM_ID)
            await until(lambda: h.signal.did("acceptCall"))
            assert h.bridge.call.who.id == "sam"

    run(go())


def test_a_second_call_is_busy_and_the_first_goes_on(house):
    async def go():
        async with house as h:
            line = await h.signal.ring(7, number=ROBIN)
            await h.signal.ring(8, number=SAM)                # at the same moment
            await until(lambda: h.signal.did("rejectCall"))
            assert h.signal.did("rejectCall") == [{"callId": 8}]
            await h.answered(line)
            assert (await h.request(op="call", to="sam", opening="Hi"))[0] == {"ok": False, "error": "busy"}
            assert h.bridge.call.who.id == "robin" and h.signal.did("startCall") == []

    run(go())


@pytest.mark.parametrize("policy", [None, "not json", {"enabled": False, "people": POLICY["people"]},
                                    {"enabled": "yes", "people": []}, {"enabled": True, "people": [{"id": "x"}]}])
def test_off_means_signal_is_not_even_asked(house, policy, monkeypatch):
    monkeypatch.setattr(House, "policy", lambda self, _p: None)

    async def go():
        if policy is not None:
            (house.folder / "policy.json").write_text(policy if isinstance(policy, str) else json.dumps(policy))
        sig = await Signal(house.folder).open()
        b = bridge.Bridge(house.folder, session.Deps(post=None, chat_log=house.log, server_ready=None))
        t = asyncio.create_task(b.run())
        await asyncio.sleep(0.5)
        assert sig.asked == [] and not (house.folder / "bridge.sock").exists()
        t.cancel()

    run(go())


def test_switching_off_ends_the_call(house):
    async def go():
        async with house as h:
            line = await h.signal.ring(7, number=ROBIN)
            await h.answered(line)
            h.policy({"enabled": False, "people": []})
            await h.over()
            assert h.signal.did("hangupCall") == [{"callId": 7}]
            await until(lambda: not (h.folder / "bridge.sock").exists())

    run(go())


# -- she calls --------------------------------------------------------------


def test_she_calls_and_is_answered(house):
    async def go():
        async with house as h:
            first, r = await h.request(op="call", to="sam", opening="Hello Sam, you asked me to call.")
            assert first == {"ok": True, "status": "ringing"}
            assert json.loads(await r.readline()) == {"status": "answered"}
            assert h.signal.did("startCall") == [{"recipient": [SAM]}]
            line = h.signal.lines[900]
            await h.answered(line)
            line.say(tone(1.6))
            await until(lambda: h.posts and h.posts[0][1] == "sam")
            await until(lambda: line.loud)
            # She says goodbye and hangs up: the goodbye is heard first.
            h.answer("sam", "Goodbye Sam, talk to you soon.")
            assert (await h.request(op="hang_up"))[0] == {"ok": True}
            await h.over()
            assert h.signal.did("hangupCall") == [{"callId": 900}]
            assert (await h.request(op="hang_up"))[0] == {"ok": False}

    run(go())


def test_nobody_answers(house):
    async def go():
        async with house as h:
            h.signal.answers = False
            _, r = await h.request(op="call", to="robin", opening="Hi")
            h.signal.end(900, "ring_timeout")
            assert json.loads(await r.readline()) == {"status": "no_answer"}
            await h.over()
            assert len(h.signal.did("startCall")) == 1        # rung once

    run(go())


@pytest.mark.parametrize("to", [STRANGER, "nobody", "", "Robin"])
def test_she_calls_nobody_else(house, to):
    async def go():
        async with house as h:
            assert (await h.request(op="call", to=to, opening="Hi"))[0] == {"ok": False, "error": "not_allowed"}
            assert h.signal.did("startCall") == []

    run(go())


# -- things go wrong --------------------------------------------------------


def test_the_line_drops(house):
    async def go():
        async with house as h:
            line = await h.signal.ring(7, number=ROBIN)
            await h.answered(line)
            line.close()                                      # the tunnel died, Signal says nothing
            await h.over()
            assert h.signal.did("hangupCall") == [{"callId": 7}]
            await h.signal.ring(9, number=ROBIN)              # and the next call works
            await until(lambda: {"callId": 9} in h.signal.did("acceptCall"))

    run(go())


def test_the_turn_driver_dies(house):
    async def go():
        async with house as h:
            line = await h.signal.ring(7, number=ROBIN)
            await h.answered(line)
            h.bridge.call._turns._p.kill()
            await h.over()
            assert h.signal.did("hangupCall") == [{"callId": 7}]

    run(go())


def test_calls_left_over_from_a_crash_are_ended(house):
    async def go():
        (house.folder / "call-5.sock").touch()
        real = Signal.open

        async def with_left_over(self):
            self.left_over = [{"callId": 5, "state": "CONNECTED"}]
            return await real(self)

        Signal.open = with_left_over
        try:
            async with house as h:
                await until(lambda: h.signal.did("hangupCall") == [{"callId": 5}])
                await until(lambda: not (h.folder / "call-5.sock").exists())
        finally:
            Signal.open = real

    run(go())


def test_the_console_stops_during_a_call(house):
    async def go():
        async with house as h:
            line = await h.signal.ring(7, number=ROBIN)
            await h.answered(line)
        assert h.signal.did("hangupCall") == [{"callId": 7}]
        assert h.bridge.call is None

    run(go())


def test_she_asks_not_to_get_messages_before_anything_else(house):
    async def go():
        async with house as h:
            assert [m for m, _ in h.signal.asked][:3] == ["unsubscribeReceive", "subscribeCallEvents", "listCalls"]

    run(go())


def test_a_signal_cli_that_keeps_sending_messages_still_works(house, monkeypatch):
    real = Signal._answer

    async def refuses(self, method, p):
        if method == "unsubscribeReceive":
            return SignalRefuses("Missing subscription parameter with subscription id")
        return await real(self, method, p)

    monkeypatch.setattr(Signal, "_answer", refuses)

    async def go():
        async with house as h:
            await h.signal.ring(7, number=ROBIN)
            await until(lambda: h.signal.did("acceptCall"))

    run(go())


def test_messages_are_taken_in_while_the_console_hangs(tmp_path):
    """signal-cli waits for each message to be taken before it goes on receiving."""
    folder = Path(tempfile.mkdtemp(prefix="calls-", dir="/tmp"))
    server = socket.socket(socket.AF_UNIX)
    server.bind(str(folder / "s"))
    server.listen()
    hang, written, events = threading.Event(), threading.Event(), []

    def signal_cli():
        c, _ = server.accept()
        f = c.makefile("rb")
        for _ in range(2):                                    # unsubscribeReceive, subscribeCallEvents
            c.sendall(json.dumps({"id": json.loads(f.readline())["id"], "result": {}}).encode() + b"\n")
        hang.wait(10)
        line = json.dumps({"method": "receive", "params": {"x": "y" * 60000}}).encode() + b"\n"
        for _ in range(100):                                  # far more than a socket holds
            c.sendall(line)
        c.sendall(b'{"method": "callEvent", "params": {"result": {"callId": 1}}}\n')
        written.set()

    threading.Thread(target=signal_cli, daemon=True).start()

    async def go():
        ready = asyncio.Event()

        async def on_ready():
            ready.set()

        s = signal_cli_module.SignalCli(folder / "s", events.append, on_ready, lambda: None)
        t = asyncio.create_task(s.run())
        await ready.wait()
        hang.set()
        assert written.wait(5), "signal-cli is stuck"         # blocks the console's event loop
        assert events == []
        await until(lambda: events == [{"callId": 1}])        # and nothing of ours is lost
        t.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await t

    run(go())
    server.close()
    shutil.rmtree(folder)


def test_messages_on_the_same_socket_are_ignored_and_not_logged(house, caplog):
    caplog.set_level(logging.DEBUG)

    async def go():
        async with house as h:
            h.signal.send({"method": "receive", "params": {"envelope": {"dataMessage": {"message": "a secret"}}}})
            await h.signal.ring(7, number=ROBIN)
            await until(lambda: h.signal.did("acceptCall"))

    run(go())
    assert "a secret" not in caplog.text


@pytest.mark.parametrize("device", [None, "", "signal_input_7", "unix:/etc/passwd", "unix:/x/call-7.sock/../y",
                                    "unix:call-.sock"])
def test_only_our_own_kind_of_audio_socket(device, tmp_path):
    async def go():
        call = session.Call(session.Caller("robin", "Robin", None, (ROBIN,)), None, tmp_path, None, call_id=7)
        with pytest.raises(RuntimeError):
            call._audio_path(device)

    run(go())


# -- sound ------------------------------------------------------------------


@pytest.mark.parametrize("rate", [16000, 24000, 22050, 48000])
def test_speech_keeps_its_pitch_length_and_level(rate):
    t = np.arange(rate) / rate
    x = audio.wav_to_call(voice.wav_bytes(0.5 * np.sin(2 * math.pi * 440 * t), rate))
    assert abs(len(x) - audio.RATE) <= 3
    f = np.abs(np.fft.rfft(x * np.hanning(len(x))))
    assert abs(int(f.argmax()) - 440) <= 1
    assert f[5000:].max() < f.max() / 300                     # no mirror image above her voice
    assert 0.45 < x.max() / 32767 < 0.55


def test_frames_lose_nothing_on_the_way_to_the_recogniser():
    assert audio.FRAME % 3 == 0
    x = tone(1.0)
    n = len(x) // audio.FRAME * audio.FRAME
    y = np.concatenate([audio.to_stt(f) for f in x[:n].reshape(-1, audio.FRAME)])
    assert np.array_equal(y, audio.to_stt(x[:n])) and len(y) == n // 3
