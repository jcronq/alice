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
import sys
import tempfile
import time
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


class Signal:
    """signal-cli's JSON-RPC socket. Remembers what it was asked."""

    def __init__(self, folder: Path) -> None:
        self.folder, self.asked, self.lines, self.left_over = folder, [], {}, []
        self.answers = True                # does the person pick up when called?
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
                self.send({"id": q["id"], "result": await self._answer(q["method"], p)})

    async def _answer(self, method, p):
        if method == "listCalls":
            return self.left_over
        if method == "acceptCall":
            self.event(p["callId"], "CONNECTING")
            asyncio.get_running_loop().call_later(0.05, self.event, p["callId"], "CONNECTED")
        elif method == "startCall":
            await self.line(900)
            self.event(900, "RINGING_OUTGOING", out=True)
            if self.answers:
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
        return line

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
        self.folder, self.posts, self.reply, self.present = folder, [], "All good here.", []

    async def __aenter__(self) -> "House":
        self.signal = await Signal(self.folder).open()
        self.policy(POLICY)
        self.bridge = bridge.Bridge(self.folder, session.Deps(
            post=self._post, chat_log=self.log, present=self.present.append))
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

    def write(self, thread, **row) -> None:
        with self.log(thread).open("a") as fh:
            fh.write(json.dumps({"id": os.urandom(4).hex(), "at": str(time.time()), **row}) + "\n")

    async def _post(self, text, thread, client_id) -> None:
        self.posts.append((text, thread))
        self.write(thread, **{"from": thread or "jason"}, text=text, client_id=client_id)
        if self.reply:
            self.write(thread, **{"from": "alice"}, kind="reply", text=self.reply)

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
            assert h.present and set(h.present) == {"sam"}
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
            assert not h.bridge.call._ready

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


def test_a_long_wait_is_bridged_once_and_other_posts_stay_silent(house, monkeypatch):
    monkeypatch.setattr(session, "HOLD_S", 0.6)

    async def go():
        async with house as h:
            h.reply = ""
            line = await h.signal.ring(7, number=ROBIN)
            await h.answered(line)
            said = []
            say = h.bridge.call.say
            monkeypatch.setattr(h.bridge.call, "say", lambda t: (said.append(t), say(t)))
            line.say(tone(1.6))
            await until(lambda: h.posts)
            await until(lambda: said == ["One moment."])
            h.write(None, **{"from": "alice"}, kind="status", text="A job is finished.")
            await asyncio.sleep(1.5)
            h.write(None, **{"from": "alice"}, kind="reply", text="Here it is.")
            await until(lambda: len(said) == 2)
            assert said == ["One moment.", "Here it is."]

    run(go())


def test_she_says_so_when_the_chat_is_down(house, monkeypatch):
    async def go():
        async with house as h:
            async def broken(*_a):
                raise OSError("down")

            line = await h.signal.ring(7, number=ROBIN)
            await h.answered(line)
            h.bridge.call._deps = session.Deps(post=broken, chat_log=h.log)
            line.say(tone(1.6))
            await until(lambda: line.loud)
            assert h.bridge.call is not None

    run(go())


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
        b = bridge.Bridge(house.folder, session.Deps(post=None, chat_log=house.log))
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
            h.write("sam", **{"from": "alice"}, kind="reply", text="Goodbye Sam, talk to you soon.")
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
