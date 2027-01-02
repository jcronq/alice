"""Signal voice calls, the console's part (apps/alice-console/backend/calls).

No Signal, no network, no speech model: a stand-in for signal-cli and one for
signal-call-tunnel, on real Unix sockets and in simulated time (simulated_time.py), with the console's
fake speech engines (a word per 300 ms of sound, a beep per sentence). The turn
taking is the real thing, in Node. People and numbers are made up.
"""
from __future__ import annotations

import asyncio
import contextlib
import dataclasses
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

from tests import simulated_time

np = pytest.importorskip("numpy")

_CONSOLE_DIR = Path(__file__).resolve().parents[1] / "apps" / "alice-console"
sys.path.insert(0, str(_CONSOLE_DIR))

try:
    vad = importlib.import_module("backend.vad")
    voice = importlib.import_module("backend.voice")
    speaker = importlib.import_module("backend.speaker")
    audio = importlib.import_module("backend.calls.audio")
    delay = importlib.import_module("backend.calls.delay")
    bridge = importlib.import_module("backend.calls.bridge")
    session = importlib.import_module("backend.calls.session")
    answer = importlib.import_module("backend.calls.answer")
    names = importlib.import_module("backend.calls.names")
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
            self._buf = (self._buf + chunk)[-int(audio.BUFFER_S * audio.RATE) * 2:]     # as the tunnel does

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
        self.about: list[dict] = []        # what she is told about an answer that was cut off
        self.voices: list[dict] = []       # with each post: whose voice
        self.greeted: list[str] = []       # …and the hello she is told of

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
        return self.write(thread, **{"from": "alice", "kind": "reply"} | more, text=text, in_reply_to=to or self.at)

    async def _server_ready(self) -> bool:
        if isinstance(self.ready, Exception):
            raise self.ready
        return self.ready

    async def _post(self, text, thread, client_id, about) -> None:
        self.posts.append((text, thread))
        about = dict(about)
        self.voices.append(about.pop("who", {}))
        self.greeted.append(about.pop("greeted", ""))
        self.about.append(about)
        self.at = self.write(thread, **{"from": thread or "jason"}, text=text, client_id=client_id)["at"]
        if self.reply:
            self.answer(thread, self.reply)

    async def request(self, **req):
        r, w = await asyncio.open_unix_connection(str(self.folder / "bridge.sock"))
        w.write(json.dumps(req).encode() + b"\n")
        self._open = w                     # a writer nobody holds closes itself
        return json.loads(await r.readline()), r

    async def speaks(self, *text, to=None, end=True) -> "Voice":
        """Her daemon's end: an answer, as she writes it."""
        v = Voice(*await asyncio.open_unix_connection(str(self.folder / "bridge.sock")))
        v.send(op="speak", at=to or self.at, id="row-1")
        v.taken = (await v.got())["ok"]
        for t in text:
            v.send(text=t)
        if end:
            v.send(end=True)
        return v

    async def answered(self, line: Line) -> None:
        """Connected, and her first words are over."""
        await until(lambda: line.loud)
        await until(lambda: not line.loud)

    async def over(self) -> None:
        await until(lambda: self.bridge.call is None)


class Voice:
    def __init__(self, r, w) -> None:
        self.r, self.w = r, w

    def send(self, **msg) -> None:
        self.w.write(json.dumps(msg).encode() + b"\n")

    async def got(self) -> dict:
        return json.loads(await asyncio.wait_for(self.r.readline(), 15))


@pytest.fixture
def house(monkeypatch, tmp_path):
    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    monkeypatch.setattr(voice, "VOICE_BACKEND", "fake")
    monkeypatch.setattr(voice, "_ENGINES", {"stt": voice.FakeSTT(), "tts": voice.FakeTTS()})
    monkeypatch.setattr(voice, "SETTINGS_FILE", tmp_path / "voice.json")
    monkeypatch.setattr(voice, "_STT_SEM", asyncio.Semaphore(1))
    monkeypatch.setattr(voice, "_TTS_SEM", asyncio.Semaphore(1))
    monkeypatch.setattr(vad, "_VAD", {})
    # A call opens the connection to her quick model beforehand (calls/quick.py): nobody is there.
    monkeypatch.setattr(answer.speakable, "API_URL", "http://127.0.0.1:9/v1/messages")
    # Never this machine's own voiceprints.
    monkeypatch.setattr(speaker, "SPEAKERS_FILE", tmp_path / "speakers.json")
    monkeypatch.setattr(speaker, "SCORES_LOG", tmp_path / "speaker-scores.jsonl")
    for store in ("_EMB", "_tokens"):
        monkeypatch.setattr(speaker, store, {})
    monkeypatch.setattr(bridge, "POLICY_EVERY_S", 0.1)
    # Simulated time runs ahead: no moment of it stays behind for the tests after this.
    monkeypatch.setattr(voice, "_LAST_ACTIVITY", list(voice._LAST_ACTIVITY))
    # Clips would be kept here, if a call kept any.
    monkeypatch.setenv("ALICE_CONSOLE_VOICE_CLIPS_DIR", str(tmp_path / "clips"))
    monkeypatch.setattr(voice._clips, "CLIPS_DIR", tmp_path / "clips")
    folder = Path(tempfile.mkdtemp(prefix="calls-", dir="/tmp"))    # a socket's path must be short
    yield House(folder)
    shutil.rmtree(folder, ignore_errors=True)


run = simulated_time.run


# -- a conversation ---------------------------------------------------------


def in_real_time(coro):
    return asyncio.run(asyncio.wait_for(coro, 60))


@pytest.mark.parametrize("run", [run, in_real_time])          # as computers are, too
def test_a_whole_call(house, tmp_path, caplog, run):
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


@pytest.mark.parametrize("run", [run, in_real_time])
def test_she_answers_the_phone(house, monkeypatch, caplog, run):
    """A greeting made beforehand, half a second after connecting at most, however slow the voice is."""
    caplog.set_level(logging.INFO)
    make = voice.FakeTTS.synth
    monkeypatch.setattr(voice.FakeTTS, "synth", lambda self, t, voice=None: (time.sleep(0.05), make(self, t, voice))[1])

    async def go():
        async with house as h:
            await until(lambda: all(h.bridge._phrases.sound(x) is not None for x in phrases.hellos(9) + phrases.hellos(20)))
            monkeypatch.setattr(voice.FakeTTS, "synth", lambda *_a: time.sleep(30))
            line = await h.signal.ring(7, number=SAM)
            await until(lambda: line.heard)
            t = time.monotonic()
            await until(lambda: line.loud, 2)
            assert time.monotonic() - t < 0.6

    run(go())
    assert "greeting" in caplog.text and "CONNECTED after" in caplog.text


def test_they_can_talk_over_the_greeting(house, monkeypatch):
    monkeypatch.setattr(phrases, "hellos", lambda _hour: ("x" * 200, "y" * 200))           # 1.5 s of beep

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


# -- they speak while she thinks or answers -----------------------------------------


@pytest.fixture
def hears(monkeypatch):
    return lambda text: monkeypatch.setenv("ALICE_CONSOLE_VOICE_FAKE_TEXT", text)


@pytest.fixture
def no_fillers(monkeypatch):
    monkeypatch.setattr(session, "FILL_AFTER_S", (60, 60))


def words(text):
    """The sound of it: the stand-in recogniser hears a word every 0.3 s."""
    return tone(0.32 * len(text.split()))


async def ask(h, hears, text):
    """A call on which this was said. She is thinking about it."""
    h.reply = ""
    line = await h.signal.ring(7, number=ROBIN)
    await h.answered(line)
    await more(h, hears, text)
    return line


async def more(h, hears, text):
    n = len(h.posts)
    hears(text)
    h.signal.lines[7].say(words(text))
    await until(lambda: len(h.posts) > n)


def answers(spoken):
    return [t.strip() for _, k, t in spoken if k == "answer"]


LONG = [f"This is sentence number {n} of a rather long answer." for n in ("one", "two", "three", "four", "five", "six")]


def test_what_they_add_while_she_thinks_is_answered_with_the_rest(house, hears, no_fillers, spoken):
    async def go():
        async with house as h:
            d = Daemon(h.folder)
            await ask(h, hears, "is the front door locked")
            first = h.at
            await more(h, hears, "what about the garage")
            assert d.told() == [{"op": "cut", "at": first}]            # she needn't think about it any more
            assert h.about == [{"before": []}, {"before": ["is the front door locked"]}]
            second = h.at
            await more(h, hears, "and please the kitchen window")      # and again
            assert d.told()[1:] == [{"op": "cut", "at": second}]
            assert h.about[2] == {"before": ["is the front door locked", "what about the garage"]}
            assert [p for p, _ in h.posts] == ["is the front door locked", "what about the garage",
                                               "and please the kitchen window"]
            late = await h.speaks("The front door is locked.", to=first)       # it couldn't be stopped
            assert await late.got() == {"why": "cut", "heard": ""}
            await h.speaks("All locked.")
            await until(lambda: answers(spoken))
            await asyncio.sleep(0.5)
            assert answers(spoken) == ["All locked."]
            [m] = h.bridge.call.metrics                                # they have waited since the first question
            assert m["since_ms"] > m["heard_ms"] + 1000
            await more(h, hears, "thanks and good night")
            assert h.about[3] == {"before": []}                        # all of that was answered

    run(go())


def test_she_stops_at_once_and_knows_what_was_heard(house, hears, no_fillers, spoken):
    async def go():
        async with house as h:
            line = await ask(h, hears, "tell me about the garden")
            v = await h.speaks(" ".join(LONG))
            await until(lambda: len(answers(spoken)) == 2)
            hears("no I meant the other garden")
            line.say(tone(2.0))
            t = time.monotonic()
            await until(lambda: h.bridge.call._over_her)
            await until(lambda: not line.loud, 1)
            assert time.monotonic() - t < 2                            # while they are still speaking
            await until(lambda: len(h.posts) == 2)
            got = await v.got()
            v.send(noted=True)
            assert got["why"] == "cut" and got["heard"].startswith(LONG[0]) and got["heard"].endswith(" …")
            assert h.about[1] == {"before": [], "heard": got["heard"]} and LONG[2] not in got["heard"]
            assert h.bridge.heard({"id": "row-1"})
            await asyncio.sleep(1)
            assert len(answers(spoken)) == 2 and not h.bridge.call._answering

    run(go())


def stopping(monkeypatch, call, line):
    """Whenever she is stopped from now on: how many seconds of what they say from now on the
    console had heard by then. On a busy machine that sound comes late, so a clock wouldn't tell."""
    out, n, stop = [], len(line.heard) / 100, audio.CallAudio.stop      # 10 ms each, there and back
    monkeypatch.setattr(audio.CallAudio, "stop", lambda self: (
        out.append(call._clock._n / audio.RATE - n), stop(self))[1])
    return out


@pytest.mark.parametrize("how", ["word", "words:2", "voice"])
def test_what_stops_her_can_be_switched(house, hears, no_fillers, spoken, monkeypatch, tmp_path, how):
    monkeypatch.setattr(voice, "SETTINGS_FILE", tmp_path / "voice.json")
    voice.SETTINGS_FILE.write_text(json.dumps({"interrupt": how}))

    async def go():
        async with house as h:
            line = await ask(h, hears, "tell me about the garden")
            await h.speaks(" ".join(LONG * 2))
            await until(lambda: len(answers(spoken)) == 2)
            hears("tuesday")
            stops, n = stopping(monkeypatch, h.bridge.call, line), len(line.heard)
            line.say(tone(1.2))
            await until(lambda: stops)
            least, most = {"voice": (0, 0.45), "word": (0.3, 2), "words:2": (0.6, 4)}[how]      # a word takes 0.3 s
            assert least <= stops[0] < most
            await until(lambda: not line.loud)
            if how != "words:2":
                await until(lambda: len(h.posts) == 2)
                n = max(n + 200, len(line.heard) + 10)
                await until(lambda: len(line.heard) >= n + 20)
                assert max(line.heard[n:n + 20]) < 300                 # and stays quiet

    run(go())


def test_a_voice_without_words_only_holds_her(house, hears, no_fillers, spoken, monkeypatch):
    monkeypatch.setattr(voice, "interrupt", lambda: "voice")

    async def go():
        async with house as h:
            line = await ask(h, hears, "tell me about the garden")
            v = await h.speaks(" ".join(LONG[:3]))
            await until(lambda: len(answers(spoken)) == 1)
            hears("mhm")
            line.say(tone(0.5))
            await until(lambda: h.bridge.call._held)
            await until(lambda: not line.loud, 0.3)
            await until(lambda: line.loud, 3)                          # the same sentence again
            assert (await v.got()) == {"why": "said", "heard": " ".join(LONG[:3])}
            assert len(h.posts) == 1

    run(go())


def test_what_was_written_ahead_is_taken_back():
    async def go(folder):
        line = await Line(Path(folder) / "call-1.sock").open()
        a = await audio.CallAudio.connect(line.path)
        play = asyncio.create_task(a.play(tone(3)))
        await until(lambda: line.loud)
        await asyncio.sleep(0.5)
        assert a.level > -20
        a.gain = 0.1
        await asyncio.sleep(0.05)
        assert 300 < line.heard[-1] < 1500                             # quieter at once, not when the rest is written
        a.gain = 1.0
        await asyncio.sleep(0.05)
        assert line.heard[-1] > 3000
        a.stop()
        await asyncio.sleep(0.05)
        assert line.heard[-1] < 10 and a.level < -100
        assert await play is False and 0.5 < a.sent / audio.RATE < 1.0
        again = asyncio.create_task(a.play(tone(0.3)))                 # not behind the silence
        await asyncio.sleep(0.08)
        assert line.heard[-1] > 3000 and await again is True
        await a.close()
        line.close()

    with tempfile.TemporaryDirectory(prefix="calls-", dir="/tmp") as folder:
        run(go(folder))


def test_her_own_voice_coming_back_is_not_the_caller():
    rng = np.random.default_rng(1)
    E = importlib.import_module("backend.calls.ear")
    ear = E.Ear(vad.FakeVAD().stream())
    ms = lambda n, amp: (tone(n / 1000, amp=amp) + rng.normal(0, 12, int(n * 48))).astype("<i2")      # noqa: E731
    assert not ear.hear(ms(1000, 0), -120) and not ear.hear(ms(130, 0), -13)       # it takes a moment to come back
    for _ in range(40):                                                # 25 dB below what she says, then a little louder
        assert not ear.hear(ms(32, 0.3 / 18), -13)
    for _ in range(40):
        assert not ear.hear(ms(32, 0.3 / 12), -13)
    assert [ear.hear(ms(32, 0.3), -13) for _ in range(5)].count(True) == 1


def test_a_pause_is_known_at_once_and_a_crackle_does_not_end_it():
    E = importlib.import_module("backend.calls.ear")
    says = iter([0.0] * 9 + [0.9] * 10 + [0.0] * 3 + [0.9] + [0.0] * 6 + [0.0, 0.9, 0.9, 0.0, 0.0] + [0.9] * 3)
    ear, loud, out = E.Ear(lambda _x: next(says)), (np.sin(np.arange(512) / 9) * 2500).astype("<i2"), []
    for i in range(37):
        ear._window(loud if i > 8 else np.zeros(512, "<i2"), -120)
        out.append(ear.talking)
    # Known as a voice in the third window. A gap in the middle of a word is none; 0.16 s is.
    assert out == [False] * 11 + [True] * 16 + [False] * 9 + [True]


@pytest.mark.parametrize("wait,takes", [(400, 0.8), (1300, 1.3)])       # alone, the big one waits 0.8 s at least
def test_when_they_stop_nothing_is_left_to_do(house, monkeypatch, wait, takes):
    """What was said is transcribed in the pause, not when it is over."""
    (session.voice.SETTINGS_FILE).write_text(json.dumps({"call_wait_ms": wait}))
    monkeypatch.setenv("ALICE_CONSOLE_VOICE_FAKE_TEXT", "is the front door locked?")
    began, whole = [], voice.transcribe_file

    async def slow(*a):
        began.append(time.monotonic())
        await asyncio.sleep(0.15)
        return await whole(*a)

    monkeypatch.setattr(voice, "transcribe_file", slow)

    async def go():
        async with house as h:
            line = await h.signal.ring(7, number=ROBIN)
            await h.answered(line)
            line.say(tone(1.5))
            t = time.monotonic() + 1.5
            await until(lambda: h.posts)
            took = time.monotonic() - t
            assert takes - 0.35 < took < takes + 0.35, took        # the fake's last word ends a little earlier or later
            assert len(began) == 1 and began[0] - t < 0.5, began[0] - t

    run(go())


def test_her_own_words_coming_back_are_not_his():
    E = importlib.import_module("backend.calls.ear")
    left = lambda text: " ".join(w for w, *_ in E.without_hers(      # noqa: E731
        [[w, 0, 0] for w in text.split()], "The later one has a table, and a quiet coach."))
    assert left("one has a table") == "" and left("has a table no wait") == "no wait"
    assert left("a different one") == "a different one"
    ear = E.Ear(lambda _x: 1.0)
    for _ in range(12):
        ear._window(np.zeros(512, "<i2"), -20)
    loud = (np.sin(np.arange(512) / 9) * 2500).astype("<i2")
    assert [ear._window(loud, -20) for _ in range(12)].count(True) == 1        # taken for him, once
    ear.was_hers()
    assert not any(ear._window(loud, -20) for _ in range(9))


@pytest.mark.parametrize("said", ["mhm yeah okay", "yeah", "right got it", ""])
def test_agreement_and_noise_do_not_stop_her(house, hears, no_fillers, spoken, said):
    async def go():
        async with house as h:
            d = Daemon(h.folder)
            line = await ask(h, hears, "tell me about the garden")
            v = await h.speaks(" ".join(LONG[:4]), end=False)
            await until(lambda: len(answers(spoken)) == 1)
            hears(said)
            line.say(tone(0.9) if said else tone(0.9, hz=3200))
            await until(lambda: len(answers(spoken)) == 4)
            hears(said)                                                # and while she thinks how to go on
            await asyncio.sleep(1.5)
            line.say(tone(0.9))
            await asyncio.sleep(2)
            v.send(text=" And that is all.", end=False)
            v.send(end=True)
            assert await v.got() == {"why": "said", "heard": " ".join(LONG[:4]) + " And that is all."}
            assert len(h.posts) == 1 and d.told() == []

    run(go())


def test_a_noise_is_not_even_heard_in_her_voice(house, hears, no_fillers, spoken, monkeypatch):
    """From her first word on she gets neither quieter nor silent for what may be a cough."""
    async def go():
        async with house as h:
            line = await ask(h, hears, "tell me about the garden")
            did = []
            call = h.bridge.call
            monkeypatch.setattr(call._audio, "stop", lambda: did.append("stop"))
            monkeypatch.setattr(audio.CallAudio, "gain", property(lambda a: a._gain, lambda a, g: did.append(g) if g != 1.0 else None))
            await h.speaks(" ".join(LONG[:2]))
            await until(lambda: call._speaking)
            hears("mhm")
            for _ in range(2):
                line.say(tone(0.5))
                await until(lambda: call._ear.talking)
                await until(lambda: not call._ear.talking)
                await asyncio.sleep(0.5)
            await until(lambda: not call._answering)
            assert did == [] and len(h.posts) == 1

    run(go())


def test_a_voice_that_lasts():
    E = importlib.import_module("backend.calls.ear")
    loud = (np.sin(np.arange(512) / 9) * 2500).astype("<i2")
    for says, lasts in (([0.95] * 40, True), ([0.95] * 20 + [0.0] * 20, False), ([0.7] * 40, False)):
        it = iter([0.0] * 9 + says)
        ear, out = E.Ear(lambda _x: next(it)), []
        for i in range(9 + len(says)):
            ear._window(loud if i > 8 else np.zeros(512, "<i2"), -120)
            out.append(ear.lasting)
        assert any(out) == lasts
        if lasts:
            assert out.index(True) == 9 + 25 and ear.sound["voice_ms"] >= 26 * 32


def test_if_nothing_comes_of_it_she_goes_on(house, hears, no_fillers, spoken, monkeypatch):
    """Two words were heard, but on listening again there were none."""
    final = voice.transcribe_file

    async def nothing(*_a):
        return {"text": "", "noise": True}

    async def go():
        async with house as h:
            line = await ask(h, hears, "tell me about the garden")
            v = await h.speaks(" ".join(LONG[:3]))
            await until(lambda: answers(spoken))
            monkeypatch.setattr(voice, "transcribe_file", nothing)
            hears("some words there")
            line.say(tone(0.9))
            await until(lambda: h.bridge.call._over_her)
            assert (await v.got())["why"] == "said"
            assert answers(spoken) == LONG[:3] and len(h.posts) == 1
            # While she thinks: her turn has been ended, so it is begun again.
            monkeypatch.setattr(voice, "transcribe_file", final)
            await more(h, hears, "is the door locked")
            monkeypatch.setattr(voice, "transcribe_file", nothing)
            hears("some words there")
            line.say(tone(0.9))
            await until(lambda: len(h.posts) == 3)
            assert h.posts[2] == h.posts[1] and h.about[2] == {"before": []}
            await h.speaks("It is locked.")
            await until(lambda: answers(spoken)[-1] == "It is locked.")

    run(go())


@pytest.mark.parametrize("final,goes_out", [({"text": "", "speech_s": 1.2}, True), ({"text": "Yeah.", "speech_s": 1.2}, True),
                                            ({"text": "", "noise": True, "speech_s": 0.1}, False)])
def test_a_short_word_the_final_pass_loses(house, hears, no_fillers, spoken, monkeypatch, final, goes_out):
    async def go():
        async with house as h:
            line = await ask(h, hears, "tell me about the garden")
            v = await h.speaks(" ".join(LONG[:3]))
            await until(lambda: answers(spoken))

            async def last(*_a):
                return final

            monkeypatch.setattr(voice, "transcribe_file", last)
            hears("wait")
            line.say(tone(0.5))
            await until(lambda: h.bridge.call._over_her)
            assert (await v.got())["why"] == ("cut" if goes_out else "said")
            if goes_out:
                await until(lambda: len(h.posts) == 2)
            assert [p for p, _ in h.posts][1:] == (["wait"] if goes_out else [])

    run(go())


def test_interrupted_just_as_the_answer_comes(house, hears, no_fillers, spoken):
    async def go():
        async with house as h:
            line = await ask(h, hears, "is the front door locked")
            hears("and what about the garage door")
            line.say(tone(1.8))
            await asyncio.sleep(0.6)
            v = await h.speaks("The front door is locked.")
            await until(lambda: len(h.posts) == 2)
            assert await v.got() == {"why": "cut", "heard": ""} and answers(spoken) == []
            assert h.about[1] in ({"before": ["is the front door locked"], "heard": ""},
                                  {"before": ["is the front door locked"]})
            assert not h.bridge.heard({"id": "row-1"})

    run(go())


def test_the_call_ends_in_the_middle(house, hears, no_fillers, spoken):
    async def go():
        async with house as h:
            line = await ask(h, hears, "tell me about the garden")
            v = await h.speaks(" ".join(LONG))
            await until(lambda: len(answers(spoken)) == 2)
            h.signal.end(7, "remote_hangup")
            assert (await v.got())["why"] == "over"                    # she puts all of it in the chat
            await h.over()
            # They had begun to say more, so she had stopped thinking.
            line = await ask(h, hears, "is the door locked")
            hears("and also the garage")
            line.say(tone(3.0))
            await until(lambda: h.bridge.call._over_her)
            h.signal.end(7, "remote_hangup")
            await h.over()
            assert h.posts[-1][0] == "and also the garage"
            assert h.about[-1] == {"before": ["is the door locked"], "ended": True, "cut_off": True}

    run(go())


def test_the_line_breaks_while_she_speaks(house, hears, no_fillers, spoken):
    """Nothing can be written any more, and signal-cli hasn't said yet that it is over."""
    async def go():
        async with house as h:
            await ask(h, hears, "tell me about the garden")
            v = await h.speaks(" ".join(LONG))
            await until(lambda: answers(spoken))

            async def broken():
                raise ConnectionResetError

            h.bridge.call._audio._w.drain = broken
            await asyncio.sleep(0.5)                                   # and everything else goes on
            h.signal.end(7, "remote_hangup")
            assert (await v.got())["why"] in ("over", "said")

    run(go())


def test_can_you_hear_me_is_answered_at_once_and_only_once(house, hears, no_fillers, spoken):
    async def go():
        async with house as h:
            line = await ask(h, hears, "is the front door locked")
            for n in (1, 2):                                           # while she thinks, and later
                hears("can you hear me")
                line.say(words("can you hear me"))
                await until(lambda: kinds(spoken).count("filler") == n)
                assert spoken[-1][2] in phrases.CHECKS
                if n == 1:
                    await h.speaks("The front door is locked.")
                    await until(lambda: answers(spoken))
                    await asyncio.sleep(1.5)
            await asyncio.sleep(2)
            assert len(h.posts) == 1 and len(spoken) == 4

    run(go())
    assert not any(w in " ".join(phrases.CHECKS).lower() for w in ("moment", "second", "minute"))


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
@pytest.mark.parametrize("text,check,agrees,cuts", [       # cuts: the first word; while she only thinks; two words
    ("Can you hear me?", True, False, "word"), ("Hello? Alice? Are you there?", True, False, "word"),
    ("Can you hear", False, False, "word"), ("Can you turn", False, False, "word quiet two"),
    ("Hello Alice, what time is it?", False, False, "word quiet two"),
    ("Can you hear me better than before?", False, False, "word quiet two"),
    ("Mhm.", False, True, ""), ("Mm-hmm.", False, True, ""), ("Yeah, okay.", False, True, ""), ("Got it, thanks.", False, True, ""),
    ("No problem.", False, True, ""), ("Yeah but the garage", False, False, "word quiet two"),
    ("Stop.", False, False, "word quiet two"), ("Wait.", False, False, "word quiet two"), ("No.", False, False, "word quiet two"),
    ("Tomorrow.", False, False, "word quiet"), ("", False, True, ""),
])
def test_what_stops_her(text, check, agrees, cuts):
    src = (_CONSOLE_DIR.parents[1] / "web_components/alice_chat/src/turn-machine.js").as_uri()
    r = subprocess.run(["node", "--input-type=module"], text=True, capture_output=True, timeout=30, input=(
        f"const T = await import({json.dumps(src)}); const t = {json.dumps(text)};"
        "console.log(JSON.stringify([T.tmChecksLine(t), T.tmAgrees(t), T.tmCutsIn(t), T.tmCutsIn(t, {quiet: true}),"
        "T.tmCutsIn(t, {interrupt: 'words:2'}), T.tmCutsIn(t, {interrupt: 'voice'})]))"))
    assert json.loads(r.stdout) == [check, agrees, "word" in cuts, "quiet" in cuts, "two" in cuts, "word" in cuts], r.stderr


# -- hanging up --------------------------------------------------------------------


@pytest.mark.parametrize("then", ["who is that with", "okay bye", None])
def test_she_hangs_up_only_after_her_goodbye(house, hears, no_fillers, spoken, then):
    async def go():
        async with house as h:
            line = await ask(h, hears, "that was all for today")
            v = await h.speaks("Good night Robin, sleep well and talk to you tomorrow then.", end=False)
            assert (await h.request(op="hang_up"))[0] == {"ok": True}
            v.send(end=True)
            await until(lambda: answers(spoken))
            if then:
                hears(then)
                line.say(words(then))
            if then and "who" in then:
                await until(lambda: len(h.posts) == 2)
                assert h.about[1]["stayed"] is True and h.about[1]["heard"].endswith("…")
                await h.speaks("With Sam.")
                await until(lambda: answers(spoken)[-1] == "With Sam.")
                await asyncio.sleep(2)
                assert h.bridge.call is not None                       # she would have to end it again
            else:
                await h.over()
                assert h.bridge._last.reason == "alice_hung_up" and len(h.posts) == 1
                if not then:
                    assert await v.got() == {"why": "said", "heard":
                                             "Good night Robin, sleep well and talk to you tomorrow then."}

    run(go())


# -- she speaks while she writes ------------------------------------------------------


def test_the_first_sentence_is_heard_before_the_second_is_written(house, hears, no_fillers, spoken):
    async def go():
        async with house as h:
            line = await ask(h, hears, "is the front door locked")
            v = await h.speaks("It ", "is lock", "ed. ", "The gar", end=False)
            await until(lambda: line.loud, 2)
            assert answers(spoken) == ["It is locked."]
            await until(lambda: not line.loud)
            v.send(text="age is open")
            v.send(pause=True)                                         # then she uses a tool
            await until(lambda: len(answers(spoken)) == 2)
            v.send(message=True)
            v.send(text="Now it is closed.")
            v.send(end=True)
            assert (await v.got())["why"] == "said"
            assert answers(spoken) == ["It is locked.", "The garage is open", "Now it is closed."]
            [m] = h.bridge.call.metrics
            assert {"wake_ms", "think_ms", "voice_ms", "floor_ms"} <= set(m)

    run(go())


def test_what_is_not_for_speaking_is_cleaned_up_a_sentence_at_a_time(house, hears, no_fillers, monkeypatch):
    made = []
    make = voice.FakeTTS.synth
    monkeypatch.setattr(voice.FakeTTS, "synth", lambda self, t, voice=None: (made.append(t), make(self, t, voice))[1])
    text = "Two things:\n- **milk**, about 20%\n- see [the list](https://example.org/a.b?c=1)\n\nThat is all."

    async def go():
        async with house as h:
            await ask(h, hears, "what do we need")
            del made[:]
            v = await h.speaks(*text)                                  # a letter at a time
            assert (await v.got())["why"] == "said"
            said = " ".join(made)
            assert not set("*[]%-") & set(said) and "http" not in said
            assert "milk" in said and "percent" in said and "the list" in said and "That is all." in said

    run(go())


@pytest.mark.parametrize("written", [False, True])
def test_what_she_writes_besides_is_not_read_out(house, hears, no_fillers, spoken, written):
    async def go():
        async with house as h:
            await ask(h, hears, "where was that")
            v = await h.speaks(*([] if written else ["I sent you the address."]), end=False)
            h.answer(None, "Five Mill Lane")
            await asyncio.sleep(0.5)
            v.send(end=True)
            await until(lambda: answers(spoken))
            await asyncio.sleep(1.5)
            # …unless it is all there is.
            assert answers(spoken) == (["Five Mill Lane"] if written else ["I sent you the address."])

    run(go())


@pytest.mark.parametrize("says", [True, False])
def test_what_is_only_for_the_eyes_is_never_read_out(house, hears, no_fillers, spoken, says):
    """status-chat marks what she posts in a turn that she answers by voice."""
    async def go():
        async with house as h:
            await ask(h, hears, "where was that")
            v = await h.speaks(*(["You have it in writing."] if says else []), end=False)
            h.answer(None, "sam@example.org", kind="status", written=True)
            await asyncio.sleep(0.5)
            v.send(end=True)
            await until(lambda: answers(spoken))
            await asyncio.sleep(1)
            assert answers(spoken) == (["You have it in writing."] if says else [session.ELSEWHERE])

    run(go())


def test_when_something_typed_joins_she_goes_on_in_writing(house, hears, no_fillers, spoken):
    async def go():
        async with house as h:
            await ask(h, hears, "where was that")
            v = await h.speaks("Let me look. ", end=False)
            v.send(elsewhere=True)
            v.send(end=True)
            await until(lambda: len(spoken) == 3)
            assert [t.strip() for _, _, t in spoken[1:]] == ["Let me look.", session.ELSEWHERE]

    run(go())


@pytest.mark.parametrize("how", ["she fails", "her daemon is gone"])
def test_an_answer_that_breaks_off(house, hears, no_fillers, spoken, how):
    async def go():
        async with house as h:
            await ask(h, hears, "where was that")
            v = await h.speaks("It was in ", end=False)
            if how == "she fails":
                v.send(end=True, failed=True)
            else:
                v.w.close()
            await until(lambda: len(spoken) == 3)
            assert spoken[-1][2] == session.BROKE_OFF
            await more(h, hears, "where was that then")                # the call goes on

    run(go())


def test_only_answers_to_the_call_are_spoken(house, hears, no_fillers):
    async def go():
        async with house as h:
            assert not (await h.speaks("Hello", to="2020")).taken      # no call at all
            await ask(h, hears, "where was that")
            typed = h.write(None, **{"from": "jason"}, text="and the bank", client_id="web-2")
            assert not (await h.speaks("SECRET", to=typed["at"])).taken

    run(go())


def test_nothing_is_said_twice_when_the_answer_is_written_again():
    if shutil.which("node") is None:
        pytest.skip("node is not installed")

    async def go():
        said = []

        def say(text):
            said.append(answer.Speech(text, "answer"))
            return said[-1]

        turns = await session.Turns.start()
        a = answer.Answer(1, "row", turns.split, say)
        await a.feed("Let me look. ")
        await a.message()
        for word in ("It is locked. ", "The garage is open. ", "And the "):
            await a.feed(word)
        said[1].begun = True                                           # being said when the connection broke
        await a.again()
        await a.feed("It is locked. ")
        await a.feed("The garage isn't.")
        await a.close()
        await turns.close()
        assert [sp.text for sp in said if not sp.dropped] == ["Let me look.", "It is locked.", "The garage isn't."]
        assert a.parts == [sp for sp in said if not sp.dropped]

    asyncio.run(go())


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
@pytest.mark.parametrize("text,start,out", [
    ("It is 3.", 0, []), ("It is 3.5 degrees. ", 0, ["It is 3.5 degrees."]),
    ("Two things:\n- milk\n- eg", 0, ["Two things:"]),
    ("Yes! It has been running again since about ten, and", 0, ["Yes!"]),
    ("The pump in the barn has been running again since about ten this morning, and it is warm in", 0,
     ["The pump in the barn has been running again since about ten this morning,"]),
    ("Ok. The pump in the barn has been running again since about ten this morning, and it is warm in", 4, []),
])
def test_sentences_as_they_are_written(text, start, out):
    async def go():
        turns = await session.Turns.start()
        got, _ = await turns.split(text, start, False)
        await turns.close()
        assert got == out

    asyncio.run(go())


# -- her name ----------------------------------------------------------------------


@pytest.mark.parametrize("heard,meant", [
    ("Hey Ellis what time is it", "Hey Alice what time is it"), ("Ellis, are you there?", "Alice, are you there?"),
    ("Okay, thanks Ellis.", "Okay, thanks Alice."), ("Is it on, Ellis?", "Is it on, Alice?"), ("Ellis?", "Alice?"),
    ("That's all. Good night, Ellis.", "That's all. Good night, Alice."),
    ("I met Ellis yesterday.", None), ("Ellis called again.", None), ("Is it Ellis's?", None), ("We went to Ellis Island.", None),
])
def test_her_name_is_put_right_where_she_is_addressed(heard, meant):
    assert names.her_name(heard) == (meant or heard)


# -- from her answer to the first sound --------------------------------------------


@pytest.mark.parametrize("text,pieces", [
    ("It is running again. All good.", ["It is running again.", "All good."]),
    ("The pump in the barn has been running again since about ten this morning, and it is warm in there, so all is well.",
     ["The pump in the barn has been running again since about ten this morning,", "and it is warm in there, so all is well."]),
    ("**Done:** it's at 20%.", None),
])
def test_speech_begins_with_a_short_piece_and_never_asks_a_model(monkeypatch, text, pieces):
    monkeypatch.setattr(answer.speakable, "_backend", lambda *_a: pytest.fail("asked a model"))
    got = session.sentences(text)
    assert got == pieces if pieces else ("*" not in " ".join(got) and "percent" in " ".join(got))


def test_they_wait_from_the_end_of_their_voice_not_of_the_word():
    x = np.concatenate([tone(1.0), tone(0.5) * 0]).astype("float32")[::3] / 32768        # 16 kHz
    x += np.random.default_rng(1).normal(0, 1e-3, len(x)).astype("float32")
    assert abs(delay.voice_end(x, 1.18) - 1.0) < 0.03        # as the recogniser times it
    assert abs(delay.voice_end(x, 0.9) - 1.0) < 0.03
    assert delay.voice_end(x[:16000], 1.0) == pytest.approx(1.0, abs=0.03)
    noise = np.random.default_rng(1).normal(0, 0.1, 24000).astype("float32")
    assert delay.voice_end(noise, 1.1) == pytest.approx(1.1, abs=0.03)       # never quiet: the word counts


def test_the_way_is_known_from_her_echo():
    """Her voice comes back quietly, 0.42 s later, under the caller's own; and with no
    echo nothing is claimed."""
    rng = np.random.default_rng(4)
    n, part = 48000 * 24, audio.FRAME // audio.FRAMES

    def talk(seed):
        r = np.random.default_rng(seed)
        syllables = np.repeat(r.uniform(0, 1, n // 7200 + 1) ** 2, 7200)[:n]
        return np.convolve(r.normal(0, 1, n), np.ones(6) / 6, "same") * syllables * 6000

    hers, his = talk(1), talk(2) * (np.arange(n) % (48000 * 8) > 48000 * 6)
    hers[his != 0] = 0
    for echo in (0.1, 0.0):
        back = his * 0.5 + np.roll(hers, int(0.42 * 48000)) * echo + rng.normal(0, 20, n)
        way = delay.Way()
        for i in range(0, n - part, part):
            if way.hear(back[i:i + part].astype("<i2"), hers[i:i + part].astype("<i2")):
                way.learn()
        assert (way.echo_ms is not None and abs(way.echo_ms - 420) <= 20) if echo else way.echo_ms is None
    assert way.ms() == (delay.LEAST_MS, "least")


def test_a_late_console_is_noticed(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(delay.time, "monotonic", lambda: now[0])
    clock = delay.Clock()
    for _ in range(50):
        now[0] += 0.01
        assert clock.due(480) == pytest.approx(now[0]) and clock.late < 0.001
    now[0] += 0.3                                            # blocked, then all of it at once
    clock.due(480)
    assert clock.late == pytest.approx(0.29, abs=0.001)


def test_every_step_is_measured_and_no_word_is_logged(house, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)

    async def go():
        async with house as h:
            h.reply = ""
            line = await h.signal.ring(7, number=ROBIN)
            await h.answered(line)
            line.say(tone(1.6))
            await until(lambda: h.posts)
            await h.speaks("It is locked.")
            await until(lambda: h.bridge.call.metrics)
            [m] = h.bridge.call.metrics
            steps = [f"{k}_ms" for k in ("pause", "words", "post", "wake", "think", "voice", "floor", "quiet")]
            assert set(steps) <= set(m) and abs(sum(m[k] for k in steps) - m["total_ms"]) <= 8
            assert m["way"] == "least" and m["heard_ms"] == m["total_ms"] + m["way_ms"]
            h.bridge.call.path_news("stats:rtt=90,buffer=60,jitter=5,lost=0.5")
            assert h.bridge.call._way.ms() == (290, "network")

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
            for op in ("talk", "wake"):                       # somebody is on the phone; they said something
                assert json.loads(await asyncio.wait_for(asyncio.get_running_loop().sock_recv(daemon, 999), 1)) == {"op": op}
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
        return [m for m in self.got if m["op"] not in ("wake", "talk")]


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
            await until(lambda: len(spoken) == 2)             # nobody says hello
            await h.answered(h.signal.lines[900])
            assert spoken[0][2] in phrases.THERE and spoken[1][2] == phrases.ring_back("Robin")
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
    (200, {"voice_modes": ["conversation", "table", "fireside"]}, False),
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
            assert json["speaker"] == "robin"
            return types.SimpleNamespace(raise_for_status=lambda: None)

    async def client():
        return Client()

    monkeypatch.setattr(main, "_chat_client", client)

    async def go():
        if known:
            await main._post_call_message("hello", None, "call-1", {"before": [], "who": {"speaker": "robin"}})
        else:
            with pytest.raises(RuntimeError):
                await main._post_call_message("hello", None, "call-1", {"before": []})

    run(go())
    assert asked == [("GET", "/api/chat/voice-modes")] + ([("POST", "call")] if known else [])


# -- the browser's conversation mode: the same words, the same way to stop ----------


@pytest.fixture
def console(monkeypatch, tmp_path):
    pytest.importorskip("ruamel.yaml")
    main = importlib.import_module("backend.main")
    monkeypatch.setattr(main, "CHAT_STATUS_DIR", tmp_path)
    monkeypatch.setattr(main, "CHAT_MODE", "statussite")
    monkeypatch.setattr(main, "_LIVE", {})
    monkeypatch.setattr(main, "_LIVE_HUBS", {})
    return main


async def stream(main, thread, got):
    """What a browser that is open on this thread receives."""
    async def upstream():
        yield b": from the status page\n\n"
        await asyncio.sleep(60)

    async for frame in main._with_drafts(upstream(), thread):
        got.append(json.loads(frame[6:]) if frame.startswith(b"data: ") else frame)


def test_the_browser_sees_her_answer_grow(house, console):
    async def go():
        async with house as h:
            h.bridge._deps = session.Deps(None, h.log, h._server_ready, live=console._live_answer)
            his, hers = [], []
            readers = [asyncio.create_task(stream(console, None, his)), asyncio.create_task(stream(console, "sam", hers))]
            r, w = await asyncio.open_unix_connection(str(h.folder / "bridge.sock"))
            v = Voice(r, w)
            v.send(op="speak", at="T1", id="row-1", mode="conversation", thread="sam")
            assert await v.got() == {"ok": True}
            for m in ({"text": "It is "}, {"text": "locked."}, {"pause": True}, {"message": True}, {"text": "The gar"},
                      {"again": True}, {"text": "The garage too."}, {"end": True}):
                v.send(**m)
            assert (await v.got())["why"] == "said"
            v.send(noted=True)
            await until(lambda: len(hers) == 5)
            assert [e["text"] for e in hers[1:]] == ["It is ", "It is locked.", "It is locked. The gar",
                                                     "It is locked. The garage too."]
            assert {(e["type"], e["turn_id"], e["reply_index"]) for e in hers[1:]} == {("chat.draft", "row-1", 0)}
            assert his == [b": from the status page\n\n"] and console._LIVE == {}      # nobody else's business
            for t in readers:
                t.cancel()

    run(go())


def test_the_browser_is_told_while_she_looks_something_up(house, console):
    async def go():
        async with house as h:
            h.bridge._deps = session.Deps(None, h.log, h._server_ready, live=console._live_answer)
            early, late = [], []
            readers = [asyncio.create_task(stream(console, None, early))]
            r, w = await asyncio.open_unix_connection(str(h.folder / "bridge.sock"))
            v = Voice(r, w)
            v.send(op="speak", at="T1", id="row-1", mode="conversation", thread=None)
            assert await v.got() == {"ok": True}
            v.send(text="Let me look.")
            for _ in range(2):                                     # two tools at once: said once
                v.send(pause=True, tool=True)
            await until(lambda: len(early) == 3)
            readers.append(asyncio.create_task(stream(console, None, late)))       # the line had dropped
            await until(lambda: len(late) == 2)
            assert late[0] == early[2] == {"type": "chat.looking", "turn_id": "row-1", "on": True}
            for m in ({"text": "Found it."}, {"pause": True, "tool": True}, {"end": True}):
                v.send(**m)
            assert (await v.got())["why"] == "said"
            v.send(noted=True)
            await until(lambda: len(early) == 7)
            assert [e.get("text", e.get("on")) for e in early[1:]] == [
                "Let me look.", True, False, "Let me look. Found it.", True, False]
            for t in readers:
                t.cancel()

    run(go())


@pytest.mark.parametrize("mode", ["conversation", "table", None])
def test_without_a_status_page_only_conversation_mode_is_told_too(console, monkeypatch, mode):
    got = []
    monkeypatch.setattr(console, "_CHAT_HUB", types.SimpleNamespace(
        publish=lambda e: got.append(e) if e["type"] == "chat.looking" else None, open_drafts=lambda _t: []))
    monkeypatch.setattr(console, "_store_alice_row", lambda *a, **k: {})
    monkeypatch.setattr(console, "_store_trace", lambda *a: None)
    st = console._TurnState()
    st.turn_id, st.done = "t", True
    was = console._VOICE_MODE.set(mode)
    try:
        for name in ("Bash", "mcp__alice__send_message"):
            console._handle_client_event({"type": "tool_call_start", "name": name}, st)
        console._finish_turn(st, 0, "")
    finally:
        console._VOICE_MODE.reset(was)
    assert [e["on"] for e in got] == ([True, False] if mode == "conversation" else [])


@pytest.mark.parametrize("heard", ["", "It is …"])
def test_he_speaks_again_in_the_browser(console, monkeypatch, tmp_path, heard):
    told = []
    monkeypatch.setattr(console, "_CALLS", types.SimpleNamespace(tell=lambda **m: told.append(m) or True))
    monkeypatch.setattr(console, "_chat_thread", lambda s: s["thread"])
    (tmp_path / ".chat.jsonl").write_text(json.dumps({"from": "jason", "at": "T1", "client_id": "c1"}) + "\n")
    (tmp_path / ".chat-sam.jsonl").write_text(json.dumps({"from": "sam", "at": "T2", "client_id": "c2"}) + "\n")

    def cut(thread, **body):
        async def json_():
            return {"heard": heard, **body}

        return console.chat_cut(types.SimpleNamespace(json=json_), {"thread": thread})

    async def go():
        got = []
        reader = asyncio.create_task(stream(console, None, got))
        draft = console._live_answer(None, "T1", "row-1")
        assert await cut("sam", client_id="c1") == {"ok": True, "stopped": False}       # not Sam's message
        assert told == [] and not draft.result.done()
        assert await cut("", client_id="c1") == {"ok": True, "stopped": True}
        assert told == [{"op": "cut", "at": "T1"}]
        assert draft.result.result() == {"why": "cut", "heard": heard}
        await draft.feed("too late")
        await asyncio.sleep(0.05)
        assert [e["type"] for e in got[1:]] == ([] if heard else ["chat.draft_cancel"])  # what he heard stays
        monkeypatch.setattr(console, "CHAT_MODE", "podman-exec")
        assert (await cut("", client_id="c1"))["stopped"] is False                       # can't end a turn there
        reader.cancel()

    run(go())


@pytest.mark.parametrize("raw,note", [
    (None, []), ("x", []), ({"before": 3}, []), ({"before": [], "heard": ""}, ["before anything"]),
    ({"before": ["is it locked"], "heard": "It is …"}, ["It is …", "is it locked"]),
])
def test_what_he_spoke_over_reaches_her_without_a_status_page_too(console, raw, note):
    text = console._podman_prompt("and the garage", None, voice=True, spoken_over=console._spoken_over(raw))
    assert text.endswith("and the garage") and all(n in text for n in note)
    assert bool(note) or "answer" not in text.split("\n")[-2]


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


def turn_end(partials, final, wait=800):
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
run({t: "start", at: 0, interrupt: "word", wait: %d});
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
""" % (json.dumps((Path(session.__file__).parent / "turn_driver.mjs").as_uri()), json.dumps([partials, final]), wait)
    r = subprocess.run(["node", "--input-type=module"], input=script, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
@pytest.mark.parametrize("partials,final,end,sent", [
    # Sounds finished, whatever word it ends with.
    ([(400, "is the front door locked?")], "Is the front door locked?", 800, 800),
    ([(400, "what is it like?")], "What is it like?", 800, 800),
    ([(400, "where is that?")], "Where is that?", 800, 800),
    ([(400, "yeah uh another idea.")], "Yeah, uh, another idea.", 800, 800),
    # The recogniser forgot the full stop, but nothing is left open.
    ([(400, "is the front door locked")], "Is the front door locked", 800, 800),
    # Trails off, also when it is given a full stop.
    ([(400, "can you turn on the")], "Can you turn on the", 1500, 1500),
    ([(400, "I went to the shop and.")], "I went to the shop and.", 1500, 1500),
    ([(400, "I would like to")], "I would like to", 1500, 1500),
    ([(400, "it is pretty uh")], "It is pretty, uh", 2000, 2000),
    # The whole sentence reads differently from what was heard while they spoke.
    ([(400, "turn it off.")], "Turn it off and", 800, 1500),
])
def test_how_long_she_waits_after_the_last_word(partials, final, end, sent):
    got = turn_end(partials, final)
    assert abs(got["end"] - end) <= 40 and abs(got["sent"] - sent) <= 40, got


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_wait_is_a_setting(tmp_path, monkeypatch):
    done, left_open = ([(400, "is it open?")], "Is it open?"), ([(400, "is it the")], "Is it the")
    # Before 600 ms the recogniser's own passes, every 400 ms here, are what takes the time.
    assert abs(turn_end(*done, wait=400)["end"] - 400) <= 40 and abs(turn_end(*done, wait=1800)["end"] - 1800) <= 40
    assert abs(turn_end(*left_open, wait=400)["end"] - 1500) <= 40 and abs(turn_end(*left_open, wait=1800)["end"] - 1800) <= 40
    monkeypatch.setattr(session.voice, "SETTINGS_FILE", tmp_path / "voice.json")
    for says, ms in ((None, 800), ("no json", 800), ('{"call_wait_ms": 400}', 400), ('{"call_wait_ms": 1}', 200),
                     ('{"call_wait_ms": "x"}', 800), ('{"call_wait_ms": null}', 800), ("[]", 800)):
        if says is not None:
            (tmp_path / "voice.json").write_text(says)
        assert session.voice.call_wait_ms() == ms, says


def test_a_short_last_word_is_not_forgotten(tmp_path):
    """The recogniser leaves it out of the passes after the one that heard it."""
    outs = [("s1", "Thanks Alice, that is all.", 1.2), ("s1", "Thanks Alice, that is", 0), ("s1", "Thanks Alice, that is", 0),
            ("s1", "Thanks Alice, that is a", 1.4),           # it listened again: that counts
            ("s2", "Thanks", 0)]                              # and another utterance starts afresh
    told = []

    async def go():
        call = session.Call(session.Caller("robin", "Robin", None, (ROBIN,)), session.Deps(None, None, None), tmp_path, None, call_id=7)

        async def ask(_t, id, msg):
            told.append(msg["text"])
            return []

        call._turns = types.SimpleNamespace(ask=ask)
        for sid, text, model_s in outs:
            await call._partial(types.SimpleNamespace(
                id=sid, closed=False, busy=True, due=lambda: False, words=[],
                partial=lambda text=text, model_s=model_s: {"text": text, "model_s": model_s, "settled": False}))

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


@pytest.mark.parametrize("says", ["hello", "", "somebody else"])
def test_who_calls_while_she_is_calling_them_gets_through(house, hears, no_fillers, spoken, says):
    """Hers is dropped, and what she wanted to say comes after the hellos. Anybody else is busy as ever."""
    async def go():
        async with house as h:
            h.reply, h.signal.answers = "", False
            first, r = await h.request(op="call", to="robin", opening=OPENING)
            assert first["ok"]
            line = await h.signal.ring(7, number=SAM if says == "somebody else" else ROBIN)
            if says == "somebody else":
                await until(lambda: h.signal.did("rejectCall") == [{"callId": 7}])
                assert h.bridge.call.outgoing and h.signal.did("hangupCall") == []
                return
            await until(lambda: h.signal.did("acceptCall") == [{"callId": 7}])
            assert h.signal.did("rejectCall") == []
            await until(lambda: h.signal.did("hangupCall") == [{"callId": 900}])
            assert json.loads(await r.readline()) == {"status": "answered"}      # so she writes nothing instead
            await h.answered(line)
            if says:
                hears(says)
                line.say(words(says))
            await until(lambda: len(spoken) == 2)
            assert [k for _, k, _ in spoken] == ["greeting", "answer"] and spoken[1][2] == OPENING
            assert h.bridge.call.call_id == 7

    run(go())


def test_who_calls_before_her_call_has_rung_gets_through(house, spoken, monkeypatch):
    monkeypatch.setattr(bridge, "LINE_CHECK_S", (0.4,))

    async def go():
        async with house as h:
            asked = asyncio.create_task(h.request(op="call", to="robin", opening=OPENING))
            await until(lambda: h.bridge.call is not None)
            await h.signal.ring(7, number=ROBIN)
            first, r = await asked
            assert first["ok"] and json.loads(await r.readline()) == {"status": "answered"}
            assert h.signal.did("startCall") == [] and h.bridge.call.call_id == 7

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


OPENING = "Hello Robin, the shed is still open and it is going to rain."


async def she_calls(h):
    """She has called Robin, who has just picked up. A moment of the room, and nothing was said yet."""
    h.reply = ""

    async def ready():
        return True

    h.bridge._deps = dataclasses.replace(h.bridge._deps, quick_ready=ready)
    await h.request(op="call", to="robin", opening=OPENING)
    line = h.signal.lines[900]
    await until(lambda: len(line.heard) > 30)
    return line


@pytest.mark.parametrize("said", ["hello", "hey alice", "robin speaking"])
def test_who_is_called_speaks_first(house, hears, no_fillers, spoken, said):
    async def go():
        async with house as h:
            line = await she_calls(h)
            await asyncio.sleep(0.3)
            assert spoken == []
            hears(said)
            line.say(words(said))
            over = time.monotonic() + 0.32 * len(said.split())
            await until(lambda: spoken)
            assert 0.3 < spoken[0][0] - over < 1.0 and spoken[0][2] == OPENING    # not after the end of a turn
            await until(lambda: h.posts)
            assert h.posts == [(said, None)] and h.about == [{"quick": {"hold": True}}]      # for nobody to answer
            await until(lambda: not line.loud)
            await asyncio.sleep(1.5)
            assert len(h.posts) == 1 and len(spoken) == 1 and not h.bridge.call._owed
            hears("then please close it")                      # an ordinary call from here on
            line.say(words("then please close it"))
            await until(lambda: len(h.posts) == 2)
            assert h.about[1] == {"before": []}
            await h.speaks("Closed.")
            await until(lambda: answers(spoken)[1:] == ["Closed."])

    run(go())


@pytest.mark.parametrize("noise", [False, True])
def test_if_nobody_speaks_she_begins(house, no_fillers, spoken, noise):
    async def go():
        async with house as h:
            line = await she_calls(h)
            t = time.monotonic()
            if noise:
                line.say(tone(12, hz=3200))
            await until(lambda: spoken)
            assert 1.9 < spoken[0][0] - t < (4.2 if noise else 2.7) and spoken[0][2] in phrases.THERE
            await until(lambda: len(spoken) == 2)
            assert 2.4 < spoken[1][0] - spoken[0][0] < (5.0 if noise else 3.6)
            await asyncio.sleep(1)
            assert h.posts == [] and answers(spoken) == [OPENING] and len(spoken) == 2

    run(go())


def test_she_asks_whether_they_are_there_and_they_are(house, hears, no_fillers, spoken):
    async def go():
        async with house as h:
            line = await she_calls(h)
            await until(lambda: spoken and not line.loud)
            assert spoken[0][2] in phrases.THERE
            hears("yes I'm here")
            line.say(words("yes I'm here"))
            await until(lambda: len(spoken) == 2)
            await asyncio.sleep(1.5)
            assert spoken[1][2] == OPENING and len(spoken) == 2
            assert h.posts == [("yes I'm here", None)] and h.about == [{"quick": {"hold": True}}]

    run(go())


def test_what_they_ask_at_once_is_answered_after_the_opening(house, hears, no_fillers, spoken):
    async def go():
        async with house as h:
            line = await she_calls(h)
            hears("hey alice what about the shed")
            line.say(words("hey alice what about the shed"))
            await until(lambda: h.posts)
            assert h.posts == [("hey alice what about the shed", None)] and h.about == [{"before": []}]
            await h.speaks("It is open.")
            await until(lambda: len(spoken) == 2)
            assert answers(spoken) == [OPENING, "It is open."]

    run(go())


def test_a_late_hello_only_holds_her_up(house, hears, no_fillers, spoken):
    async def go():
        async with house as h:
            line = await she_calls(h)
            await until(lambda: answers(spoken))
            hears("hello")
            line.say(tone(0.5))
            await until(lambda: h.bridge.call._answers[0].settled)
            assert h.bridge.call._answers[0].result.result() == {"why": "said", "heard": OPENING}
            assert h.posts == [] and answers(spoken) == [OPENING]

    run(go())


def test_talking_over_the_opening_she_knows_how_much_was_heard(house, hears, no_fillers, spoken, monkeypatch):
    monkeypatch.setitem(globals(), "OPENING", " ".join(LONG))

    async def go():
        async with house as h:
            line = await she_calls(h)
            await until(lambda: answers(spoken))
            line.heard.clear()
            await until(lambda: sum(x > 300 for x in line.heard) > 30)     # 0.3 s: a few words of it
            hears("not now I am driving")
            line.say(words("not now I am driving"))
            await until(lambda: h.posts)
            assert h.about[0]["heard"].startswith("This is") and h.about[0]["heard"].endswith("…")

    run(go())


@pytest.mark.parametrize("text,yes", [
    ("Hello?", True), ("Hey, Alice!", True), ("Robin.", True), ("Yes, hello, this is Robin Miller.", True),
    ("Hi, it's Sam.", True), ("Yellow", True), ("Hey Alice, what's up?", True), ("Good morning.", True),
    ("Katie speaking", True), ("Hello? Are you there?", True), ("Yes, I am here.", True), ("Yes, I can hear you.", True),
    ("I'm here with Sam.", False), ("I can call you later.", False),
    ("Hey Alice, what's up with the garage?", False), ("Not now.", False), ("No.", False), ("Stop!", False),
    ("Hi Alice, how are you?", False), ("Call me later", False), ("This is terrible.", False), ("", False),
    ("Hello, you have reached the mailbox of Robin Miller.", False)])
def test_only_a_hello(text, yes):
    assert phrases.is_hello(text, "Robin Miller") is yes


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


def test_a_call_that_begins_while_the_console_tidies_up_keeps_its_sound(house, caplog, monkeypatch):
    """Its socket is there before anybody has heard that it rings."""
    caplog.set_level(logging.INFO)
    real = Signal._answer

    async def just_then(self, method, p):
        if method == "listCalls":
            await self.line(7)
        return await real(self, method, p)

    monkeypatch.setattr(Signal, "_answer", just_then)

    async def go():
        async with house as h:
            await until(lambda: "listening for calls" in caplog.text)      # it has tidied up
            h.signal.event(7, "RINGING_INCOMING", number=ROBIN)
            h.signal.path_news(7, "RINGING_INCOMING", number=ROBIN)
            await h.answered(h.signal.lines[7])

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
        call = session.Call(session.Caller("robin", "Robin", None, (ROBIN,)), session.Deps(None, None, None), tmp_path, None, call_id=7)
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


# -- whose voice it is ---------------------------------------------------------
# A pitch is a person here (diarize.FakeDiarizer thinks so too).

ROBINS, KATES, NOBODYS = 220, 520, 1500


@pytest.fixture
def enrolled(house, monkeypatch):
    def by_pitch(_self, x):
        hz = np.fft.rfftfreq(len(x), 1 / 16000)[np.abs(np.fft.rfft(x)).argmax()]
        return np.eye(3, dtype="float32")[int(np.argmin([abs(hz - p) for p in (ROBINS, KATES, NOBODYS)]))]

    monkeypatch.setattr(speaker.FakeEmbedder, "embed", by_pitch)
    monkeypatch.setattr(voice, "CALL_NAME_WAIT_S", 10)        # a busy machine is no reason to fail
    for name, hz in (("robin", ROBINS), ("kate", KATES)):
        emb = speaker.FakeEmbedder().embed(audio.to_stt(tone(2, hz)).astype("float32") / 32768)
        speaker.save_speaker(name, emb, 5, 1.0)
    return speaker.SPEAKERS_FILE.read_bytes()


def test_names_on_a_call(house, enrolled, tmp_path):
    async def go():
        async with house as h:
            line = await h.signal.ring(7, number=ROBIN)
            await h.answered(line)
            for n, hz in enumerate((ROBINS, KATES, KATES, NOBODYS), 1):
                line.say(tone(1.8, hz))
                await until(lambda: not len(line.talk))       # all of it is on the line
                await until(lambda n=n: len(h.posts) == n)
                await until(lambda: line.loud)
                await until(lambda: not line.loud)

    run(go())
    assert house.voices == [{"speaker": "robin"}, {"speaker": "kate", "speaker_new": "kate"},
                            {"speaker": "kate"}, {}]          # too little to say that nobody knows them
    # Nothing learned, nobody collected, no sound.
    assert speaker.SPEAKERS_FILE.read_bytes() == enrolled
    assert not (tmp_path / "clips").exists() and not list(tmp_path.glob("**/*cluster*"))
    assert "embedding" not in speaker.SCORES_LOG.read_text()


def test_two_people_in_one_sentence(house, enrolled):
    async def go():
        async with house as h:
            line = await h.signal.ring(7, number=ROBIN)
            await h.answered(line)
            line.say(np.concatenate([tone(3, ROBINS), np.zeros(9600, "<i2"), tone(3, KATES)]))
            await until(lambda: h.posts)

    run(go())
    [(text, _)] = house.posts
    assert [x.split(":")[0] for x in text.split("\n")] == ["Robin", "Kate"]
    assert house.voices == [{"speaker": "multiple", "speaker_new": "kate"}]


def test_nobody_enrolled_means_nobody_is_compared(house, monkeypatch):
    monkeypatch.setattr(speaker.FakeEmbedder, "embed", lambda *_a: pytest.fail("compared"))

    async def go():
        async with house as h:
            line = await h.signal.ring(7, number=ROBIN)
            await h.answered(line)
            line.say(tone(1.6))
            await until(lambda: h.posts)

    run(go())
    assert house.voices == [{}]


def hear(x, mode, judge=None):
    """A sentence through the recogniser that calls and the browser share."""
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
        f.write(voice.wav_bytes(audio.to_stt(x).astype("float32") / 32768, 16000))
    t0 = time.monotonic()
    out = asyncio.run(voice.transcribe_file(Path(f.name), ".wav", 1, json.dumps({"mode": mode}), judge))
    return out, time.monotonic() - t0


@pytest.fixture
def sems(monkeypatch):
    monkeypatch.setattr(speaker, "_SEM", asyncio.Semaphore(1))


def test_the_name_may_take_a_tenth_of_a_second_longer():
    assert voice.CALL_NAME_WAIT_S == 0.1


@pytest.mark.parametrize("how", ["slow", "broken"])
def test_a_name_that_isnt_there_is_left_out(house, enrolled, sems, monkeypatch, how):
    wait_s = voice.CALL_NAME_WAIT_S if how == "broken" else 0.1

    def judge(*_a):
        if how == "broken":
            raise RuntimeError("no model")
        time.sleep(1.0)

    monkeypatch.setattr(voice, "CALL_NAME_WAIT_S", wait_s)
    t0 = time.monotonic()
    waited = []
    real = asyncio.wait

    async def wait(*a, **kw):
        t = time.monotonic()
        out = await real(*a, **kw)
        waited.append(time.monotonic() - t)
        return out

    monkeypatch.setattr(voice.asyncio, "wait", wait)
    out, _ = hear(tone(1.6, ROBINS), "call", judge)
    assert out["text"] and max(waited) < 0.3 and time.monotonic() - t0 < 3
    assert session.Voices("robin").who([{"token": out["voice_token"]}], out["text"]) == {}


def test_who_spoke_when_a_message_has_several_sentences(house, enrolled):
    def who(*verdicts):
        tokens = [{"token": speaker.issue_token({"speaker": v, "text": "hi"})} for v in verdicts]
        return session.Voices("robin", "Robin").who(tokens, "hi").get("speaker")

    assert who("kate", "kate") == who("kate", "short") == "kate"
    assert who("kate", "probably:kate") == "probably:kate"
    assert who("kate", "unknown") == who("kate", "robin") == "unknown"
    assert who("short") is None and who() is None


def test_a_guess_is_not_greeted(house, enrolled):
    v = session.Voices("robin", "Robin")
    say = lambda verdict, text="hi": v.who([{"token": speaker.issue_token({"speaker": verdict, "text": text})}], text)  # noqa: E731
    assert "speaker_new" not in say("probably:kate")
    assert "speaker_new" not in say("multiple", "Robin: hi\nKate?: hello\nUnrecognized voice: Kate: ha")
    assert say("multiple", "Robin: hi\nKate: hello")["speaker_new"] == "kate"
    assert say("robin")["speaker_new"] == "kate"              # nothing of an answer was heard yet
    v.answered()
    assert "speaker_new" not in say("kate")


def test_words_nobody_answered_yet_keep_their_voice_and_the_greeting(house, enrolled):
    async def go():
        async with house as h:
            h.reply = ""
            line = await h.signal.ring(7, number=ROBIN)
            await h.answered(line)
            line.say(tone(1.8, KATES))
            await until(lambda: len(h.posts) == 1)
            line.say(tone(1.8, ROBINS))
            await until(lambda: len(h.posts) == 2)

    run(go())
    assert house.voices == [{"speaker": "kate", "speaker_new": "kate"}, {"speaker": "robin", "speaker_new": "kate"}]
    assert house.about[1]["before_by"] == ["kate"]


# -- the folder belongs to one console ---------------------------------------


@pytest.mark.parametrize("how", ["deleted", "replaced"])
def test_a_lost_socket_is_made_again(house, caplog, how):
    """Something else has deleted bridge.sock, or put its own there."""
    path = house.folder / "bridge.sock"

    async def go():
        async with house as h:
            await until(path.exists)
            mine = h.bridge._socket_id
            path.unlink()
            if how == "replaced":
                other = socket.socket(socket.AF_UNIX)
                other.bind(str(path))
            await until(lambda: h.bridge._socket_id not in (None, mine))
            assert (await h.request(op="hang_up"))[0] == {"ok": False}
            assert len(h.signal.did("subscribeCallEvents")) == 1      # nothing else began anew
        assert not path.exists()

    run(go())
    assert "making it again" in caplog.text


def test_a_call_goes_on_while_the_socket_is_made_again(house):
    async def go():
        async with house as h:
            line = await h.signal.ring(7, number=ROBIN)
            await h.answered(line)
            (h.folder / "bridge.sock").unlink()
            await until((h.folder / "bridge.sock").exists)
            assert h.bridge.call is not None and not h.bridge.call.ended
            assert (await h.request(op="hang_up"))[0] == {"ok": True}
            await h.over()

    run(go())


def test_a_console_that_stops_leaves_the_socket_of_another(house, monkeypatch):
    path = house.folder / "bridge.sock"

    async def go():
        async with house as h:
            await until(path.exists)
            monkeypatch.setattr(h.bridge, "_keep_socket", lambda: asyncio.sleep(0))     # stopped before it could look
            path.unlink()
            other = socket.socket(socket.AF_UNIX)
            other.bind(str(path))
        assert path.exists()
        other.close()

    run(go())


def test_a_second_console_keeps_out(house, caplog):
    """It neither takes the socket nor hangs up what the first one is saying."""

    async def go():
        async with house as h:
            line = await h.signal.ring(7, number=ROBIN)
            await h.answered(line)
            h.signal.left_over = [{"callId": 7}]
            mine = h.bridge._file()
            second = bridge.Bridge(h.folder, h.bridge._deps)
            job = asyncio.create_task(second.run())
            await asyncio.sleep(0.5)
            assert second._listening is None and h.bridge._file() == mine and not h.signal.did("hangupCall")
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)
            assert h.bridge._file() == mine and not h.bridge.call.ended
        third = bridge.Bridge(house.folder, house.bridge._deps)      # the first has gone: now it may
        third._policy = bridge.read_policy(house.folder / "policy.json")
        assert third._claim()
        await third._close("test")

    run(go())
    assert caplog.text.count("another console attends") == 1


def test_a_console_started_by_a_test_stays_away_from_the_real_calls(tmp_path):
    """The console's app as other tests start it, with calls switched on in its home."""
    pytest.importorskip("fastapi")
    pytest.importorskip("ruamel.yaml")
    home = Path(tempfile.mkdtemp(prefix="home-", dir="/tmp"))
    try:
        folder = home / ".local/state/alice/calls"
        folder.mkdir(parents=True)
        (folder / "policy.json").write_text(json.dumps(POLICY))
        with socket.socket(socket.AF_UNIX) as real:
            real.bind(str(folder / "bridge.sock"))
            before = sorted((p.name, p.stat().st_mtime_ns) for p in folder.iterdir())
            env = {k: v for k, v in os.environ.items() if k != "ALICE_CONSOLE_CALLS_DIR"}
            code = ("import time\nfrom fastapi.testclient import TestClient\nfrom backend import main\n"
                    "with TestClient(main.app):\n    time.sleep(0.5)\nassert main._CALLS is None")
            subprocess.run([sys.executable, "-c", code], cwd=_CONSOLE_DIR, check=True, timeout=60,
                           env={**env, "HOME": str(home), "ALICE_CONSOLE_VOICE": "fake"})
            assert sorted((p.name, p.stat().st_mtime_ns) for p in folder.iterdir()) == before
    finally:
        shutil.rmtree(home, ignore_errors=True)


def test_the_service_names_the_calls_folder():
    unit = (_CONSOLE_DIR / "systemd/alice-console.service").read_text()
    assert "Environment=ALICE_CONSOLE_CALLS_DIR=%h/.local/state/alice/calls\n" in unit


# -- private mode, the console by itself (the rest is in test_calls_private.py) ---------------


@pytest.mark.parametrize("quick", [False, True])
def test_a_call_is_private_until_he_greets_somebody(house, enrolled, no_fillers, monkeypatch, quick):
    """With real sound and no daemon, so that it runs wherever the console does."""
    asked = []

    async def model(_name, system, _messages):
        asked.append(system)
        yield "The marzipan is in the cellar. " if "This conversation is private" in system else "Hello there. "

    async def yes():
        return True

    async def go():
        async with house as h:
            people = [{**p, "private": p["id"] == "robin"} for p in POLICY["people"]]
            h.reply = ""
            h.bridge._deps = dataclasses.replace(h.bridge._deps, quick=model, quick_ready=yes, about_us=lambda who: f"OWN {who}")
            h.policy({**POLICY, "people": people, **({"quick": "m"} if quick else {})})
            await until(lambda: h.bridge._quick_ok is quick and h.bridge._policy.people["robin"].private)
            now = time.time()
            for wrong in ({"person": "sam", "at": now}, {"person": "robin"}, {"person": "robin", "at": now - 3600}):
                assert (await h.request(op="private", on=True, **wrong))[0]["ok"] is False
            line = await h.signal.ring(7, number=ROBIN)
            await h.answered(line)
            call = h.bridge.call
            line.say(tone(1.8, ROBINS))
            await until(lambda: h.posts)
            assert call.private
            taken = await h.request(op="direct" if quick else "speak", at=h.at, id="r")
            assert taken[0]["ok"] and taken[0]["private"] is True
            if quick:
                assert "OWN robin" in asked[-1] and "This conversation is private" in asked[-1]
                await until(lambda: call._answers and all(a.settled for a in call._answers.values()))
            line.say(tone(1.8, KATES))                       # another voice alone ends nothing
            await until(lambda: len(h.posts) == 2)
            assert call.private
            if quick:
                await until(lambda: all(a.settled for a in call._answers.values()) and not call._busy)
            monkeypatch.setenv("ALICE_CONSOLE_VOICE_FAKE_TEXT", "hello Kate how was the party last night")
            line.say(tone(2.4, ROBINS))
            await until(lambda: not call.private)
            await until(lambda: len(h.posts) == 3)
            assert "marzipan" not in json.dumps(h.about)
            if quick:
                await until(lambda: "This conversation is private" not in asked[-1])
                assert "OWN robin" not in asked[-1] and "marzipan" not in asked[-1]

    run(go())
