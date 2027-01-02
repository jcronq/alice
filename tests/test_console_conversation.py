"""Conversation mode by the engine of the phone calls (apps/alice-console/backend/conversation).

A real web socket, the real engine and turn taking; the stand-ins of the call tests for
Alice's chat, the speech engines and the quick model. Everything said is invented.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sys
import time
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
websockets = pytest.importorskip("websockets")
uvicorn = pytest.importorskip("uvicorn")

from tests.test_alice_console_calls import (  # noqa: E402,F401
    KATES, ROBIN, ROBINS, House, enrolled, hears, house, in_real_time, no_fillers, run, session, spoken, tone, until,
    voice, words)

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "apps" / "alice-console" / "scripts"))
from backend import listening  # noqa: E402
from backend.calls import audio, phrases  # noqa: E402
from backend.conversation import door, sound  # noqa: E402
from conversation_client import Client  # noqa: E402
from fastapi import FastAPI  # noqa: E402

SAYS = "hello alice this is a voice test"


def mic(secs):
    return tone(secs)[::3].tobytes()


class Desk:
    """A console with calls and conversations on. Robin is its owner."""

    def __init__(self, h: House, says="All right.", quick=False, on=("robin", "sam"), wait=0.0) -> None:
        self.h, self.says, self.quick, self.on = h, says, quick, on
        self.asked, self.wait, self.clients, self.system = [], wait, [], []

    async def model(self, _name, system, messages):
        self.asked.append(messages[-1]["content"])
        self.system.append(system)
        await asyncio.sleep(self.wait)
        for word in self.says.split():
            yield word + " "

    async def __aenter__(self) -> "Desk":
        h = self.h
        voice.SETTINGS_FILE.write_text(json.dumps({"conversation": {"for": list(self.on)}}))
        await h.__aenter__()
        if self.quick:
            h.policy({**json.loads((h.folder / "policy.json").read_text()), "quick": "some-model"})

            async def yes():
                return True

            h.bridge._deps = session.Deps(post=h._post, chat_log=h.log, server_ready=h._server_ready,
                                          quick=self.model, quick_ready=yes)
            await until(lambda: h.bridge._quick_ok)
        app = FastAPI()
        app.include_router(door.build_router(
            lambda who="robin": {"p": who}, lambda s: None if s["p"] == "robin" else s["p"], lambda: h.bridge))
        self.server = uvicorn.Server(uvicorn.Config(app, port=0, log_level="warning"))
        self.serving = asyncio.create_task(self.server.serve())
        await until(lambda: self.server.started)
        self.port = self.server.servers[0].sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *_exc) -> None:
        for c in self.clients:
            with contextlib.suppress(Exception):
                await c.close()
        self.server.should_exit = True
        await self.serving
        await self.h.__aexit__()

    async def client(self, who="robin", **hello) -> Client:
        ws = await websockets.connect(f"ws://127.0.0.1:{self.port}/api/voice/conversation?who={who}")
        c = await Client(ws).begin(**hello)
        self.clients.append(c)
        await until(lambda: c.id or c.why)
        return c

    def talk(self, who="robin"):
        return self.h.bridge.talks.get(who)


async def greeted(d, c, who="robin"):
    """She has said hello, and it is over."""
    await until(lambda: "sound" in c.first)
    await until(lambda: not c.loud and not d.talk(who)._speaking and c.states[-1] in ("listening", "waiting"))
    c.mark()


def hellos(spoken):
    return [text for _, kind, text in spoken if kind == "greeting"]


@pytest.mark.parametrize("run", [run, in_real_time])
def test_he_begins_and_she_says_hello(house, spoken, monkeypatch, run):
    """At once, from sound made beforehand, however slow the voice is. It is no message and no answer."""
    async def go():
        async with Desk(house) as d:
            every = {h for hour in range(24) for h in phrases.hellos(hour)}
            await until(lambda: all(d.h.bridge._phrases.sound(h) is not None for h in every))
            monkeypatch.setattr(voice.FakeTTS, "synth", lambda *_a: time.sleep(30))
            for n in range(1, 5):
                pressed = time.monotonic()
                c = await d.client()
                stands = time.monotonic()
                await until(lambda: "sound" in c.first, 3)
                print(f"greeting: {c.first['sound'] - pressed:.3f} s after connecting, {c.first['sound'] - stands:.3f} s after ready")
                assert c.first["sound"] - stands < 0.6
                await greeted(d, c)
                assert len(hellos(spoken)) == n
            await asyncio.sleep(1)
            said = hellos(spoken)
            assert len(spoken) == 4 and set(said) <= every and all(a != b for a, b in zip(said, said[1:]))
            assert not d.h.posts and not d.talk()._owed and not d.talk()._answers and not d.h.log(None).exists()

    run(go())


def test_hellos_are_short_and_name_nobody():
    for hour in range(24):
        some = phrases.hellos(hour)
        assert len(set(some)) == len(some) >= 4 and all(2 <= len(h.split()) <= 5 for h in some)
    assert "Good morning." in phrases.hellos(8) and "Good morning." not in phrases.hellos(20)


@pytest.mark.parametrize("quick", [False, True])
def test_she_knows_that_she_said_hello(house, hears, no_fillers, spoken, quick):
    async def go():
        house.reply = "" if quick else "All good here."
        async with Desk(house, quick=quick) as d:
            c = await d.client()
            await greeted(d, c)
            [hello] = hellos(spoken)
            for n, text in enumerate(("hello alice how are you", "and the garage door"), 1):
                hears(text)
                c.say(words(text)[::3].tobytes())
                await until(lambda: len(d.h.posts) == n)
                await until(lambda: sum(kind == "answer" for _, kind, _ in spoken) >= n)
                await until(lambda: c.states[-1] == "listening")
            if quick:
                assert d.h.about[0]["quick"]["lines"] == [{"by": "quick", "text": hello, "owed": False}]
                assert d.system[0].count("Don't greet Robin a second time") == 1
            else:
                assert d.h.greeted == [hello, ""]                    # until she has answered

    run(go())


@pytest.mark.parametrize("early", [0.0, 0.5])
def test_he_speaks_at_once(house, hears, no_fillers, spoken, early, monkeypatch):
    """She leaves it out, or stops."""
    if early:
        monkeypatch.setattr(phrases, "hellos", lambda _hour: ("x" * 200, "y" * 200))      # 1.5 s of beep

    async def go():
        async with Desk(house) as d:
            c = await d.client()
            await asyncio.sleep(early)
            hears("what about the garage door")
            c.say(words("what about the garage door")[::3].tobytes())
            if early:
                await until(lambda: "stop" in c.first, 3)
            await until(lambda: d.h.posts)
            await until(lambda: any(kind == "answer" for _, kind, _ in spoken))
            await asyncio.sleep(2)
            assert d.h.posts == [("what about the garage door", None)]
            assert len(hellos(spoken)) == (1 if early else 0) and not any(sp.kind == "greeting" for sp in d.talk()._speech)
            assert d.h.greeted == hellos(spoken) + [""] * (not early)

    run(go())


def test_her_hello_comes_back_from_the_loudspeaker(house, hears, no_fillers, monkeypatch):
    monkeypatch.setattr(phrases, "hellos", lambda _hour: ("Hey, what's up?", "Hey what's up?"))

    async def go():
        async with Desk(house) as d:
            c = await d.client()
            await until(lambda: "sound" in c.first)
            hears("hey what's up")
            c.say(words("hey what's up")[::3].tobytes())
            await asyncio.sleep(4)
            assert not d.h.posts and not d.talk()._owed
            hears("is the door locked")                              # and he is heard as ever
            c.say(words("is the door locked")[::3].tobytes())
            await until(lambda: d.h.posts == [("is the door locked", None)])

    run(go())


def test_no_second_hello_when_the_line_comes_back(house, spoken):
    async def go():
        async with Desk(house) as d:
            c = await d.client()
            await greeted(d, c)
            await c.drop()
            await asyncio.sleep(1)
            again = await d.client(resume=c.id)
            await asyncio.sleep(2)
            assert len(hellos(spoken)) == 1 and "sound" not in again.first
            new = await d.client(again=True)                         # too late for that: the client began anew by itself
            await asyncio.sleep(2)
            assert new.id != c.id and len(hellos(spoken)) == 1 and "sound" not in new.first
            await d.client()                                         # and he has pressed the button
            await until(lambda: len(hellos(spoken)) == 2)

    run(go())


def test_a_question_and_an_answer(house, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)

    async def go():
        async with Desk(house) as d:
            c = await d.client()
            await greeted(d, c)
            c.states[:] = ["listening"]
            c.say(mic(1.6))
            await until(lambda: c.loud)
            assert d.h.posts == [(SAYS, None)] and d.h.about[0]["place"] == "console"
            await until(lambda: c.states[-1] == "listening")
            assert [s for s in c.states if s != "thinking"] == ["listening", "hearing", "speaking", "listening"]
            assert not list(d.h.folder.glob("talk-*.json"))          # no minutes
            await c.tell(type="bye")
            await until(lambda: c.why == "bye" and not d.talk())

    run(go())
    assert not (tmp_path / "clips").exists() and SAYS not in caplog.text


def test_somebody_answers_while_she_is_busy(house):
    """Alice herself says nothing at all here: she is in the middle of something long."""
    async def go():
        house.reply = ""
        async with Desk(house, "Hey, I'm here.", quick=True, wait=0.6) as d:
            c = await d.client()
            c.say(mic(1.6))
            end = time.monotonic() + 1.6
            await until(lambda: c.loud)
            assert c.first["sound"] - end < 2.0
            await until(lambda: d.h.posts)
            assert d.h.about[0]["quick"]["answered"] and "I'm here" in d.h.about[0]["quick"]["said"]     # she'll know

    run(go())


def test_it_is_for_whom_it_is_switched_on(house):
    async def go():
        async with Desk(house, on=("sam",)) as d:
            assert (await d.client("robin")).why == "not_allowed"
            assert (await d.client("sam")).id and d.talk("sam").who.thread == "sam"
            voice.SETTINGS_FILE.write_text('{"conversation": {"for": ["kim"]}}')
            assert (await d.client("kim")).why == "off"               # not on the list for calls
            voice.SETTINGS_FILE.write_text("{")
            assert (await d.client("sam")).why == "not_allowed"
            d.h.policy({"enabled": False, "people": []})
            await until(lambda: not d.h.bridge.talks)                 # calls off: this as well

    run(go())


def test_talking_over_her_and_tapping_stop(house, hears, no_fillers):
    async def go():
        house.reply = " ".join(["This is one of many long sentences that she has to say today."] * 12)
        async with Desk(house) as d:
            c = await d.client()
            await greeted(d, c)

            def say(text):
                hears(text)
                c.say(words(text)[::3].tobytes())

            say("how was your day")
            await until(lambda: c.loud)
            await asyncio.sleep(0.5)
            c.mark()
            say("no wait what about the garage")
            await until(lambda: "stop" in c.first, 4)
            await until(lambda: len(d.h.posts) == 2 and d.talk()._speaking and c.loud)
            assert d.h.about[1]["heard"].endswith("…")
            await c.tell(type="stop")
            await asyncio.sleep(0.4)
            assert not c.loud
            await until(lambda: c.states[-1] == "listening")
            await asyncio.sleep(1)
            assert not c.loud and len(d.h.posts) == 2

    run(go())


def test_the_line_drops_and_comes_back(house, monkeypatch):
    async def go():
        house.reply = " ".join(["This is one of many long sentences that she has to say today."] * 6)
        async with Desk(house) as d:
            c = await d.client()
            await greeted(d, c)
            c.say(mic(1.6))
            await until(lambda: c.loud)
            talk = d.talk()
            await c.drop()
            await asyncio.sleep(1.0)
            again = await d.client(resume=c.id)
            assert again.id == c.id and d.talk() is talk
            await until(lambda: again.loud)                          # she goes on
            await until(lambda: again.states[-1] == "listening", 40)
            assert (await d.client(resume="something old")).why == "unavailable"
            monkeypatch.setattr(sound, "RESUME_S", 0.5)
            await again.drop()
            await until(lambda: not d.h.bridge.talks)
            assert talk.reason == "audio_closed"

    run(go())


def test_one_conversation_per_person(house):
    async def go():
        async with Desk(house) as d:
            a = await d.client()
            b = await d.client()
            await until(lambda: a.why == "elsewhere")
            other = await d.client("sam")
            assert len(d.h.bridge.talks) == 2 and not b.why
            other.say(mic(1.6))
            await until(lambda: d.h.posts)
            v = await d.h.speaks()                                   # hers is found among the two
            assert v.taken
            line = await d.h.signal.ring(7, number=ROBIN)            # he picks up the phone instead
            await until(lambda: b.why == "on_the_phone")
            await d.h.answered(line)
            assert not other.why

    run(go())


def test_what_he_says_last_goes_out(house):
    async def go():
        async with Desk(house) as d:
            c = await d.client()
            c.say(mic(1.6))
            await asyncio.sleep(0.8)
            await c.tell(type="bye")
            await until(lambda: d.h.posts)
            assert d.h.about[0]["ended"] and d.h.posts[0][0].startswith("hello")

    run(go())


def test_muted_and_without_echo_cancelling():
    async def go():
        a = sound.ClientAudio()
        a.attach()
        got = []

        async def read():
            async for x in a.frames():
                got.append(x)

        t = asyncio.create_task(read())
        loud = lambda: any(np.abs(x).max() > 1000 for x in got)      # noqa: E731
        a.feed(mic(0.2))
        await until(loud)
        got.clear()
        a.muted = True
        a.feed(mic(0.2))
        await until(lambda: len(got) > 5)
        assert not any(np.abs(x).max() > 1000 for x in got[1:])      # but time goes on, after the last bit of before
        a.muted, a.echoes, a._pcm = False, True, np.ones(10, "<i2")
        a.feed(mic(0.2))
        await asyncio.sleep(0.1)
        assert sum(np.abs(x).max() > 1000 for x in got) <= 1         # what was left of before
        for _ in range(1000):
            a.feed(mic(0.1))
        assert a._waiting <= (sound.MOST_S + 1) * 32000              # a client can't fill the memory
        await a.close()
        await asyncio.wait_for(t, 2)

    run(go())


@pytest.mark.parametrize("where,on,voice_,are", [
    ("page", ["robin"], ROBINS, True), ("phone", ["robin"], ROBINS, True),
    ("page", [], ROBINS, False), ("phone", [], ROBINS, False), ("phone", ["kate"], ROBINS, False),     # not for him
    ("page", ["robin"], KATES, False), ("phone", ["robin"], KATES, False)])                           # another voice
def test_listening_sounds(house, enrolled, hears, monkeypatch, where, on, voice_, are):
    """The browser's own rules, and she plays what they choose: for whom it is on, on every device,
    and only while it is their voice. They are no speech and cost no turn."""
    played = []
    aside = audio.CallAudio.aside
    monkeypatch.setattr(audio.CallAudio, "aside", lambda self, x: (played.append(len(x) / audio.RATE), aside(self, x))[1])
    monkeypatch.setattr(voice, "current_voice", lambda: json.loads((listening.FOLDER / "sounds.json").read_text())["voice"])

    async def go():
        house.reply = ""
        async with Desk(house) as d:
            settings = json.loads(voice.SETTINGS_FILE.read_text())
            voice.SETTINGS_FILE.write_text(json.dumps({**settings, "listening_sounds": {"for": on}}))
            if where == "page":
                c = await d.client()
                talk = d.talk()
                say = lambda s=3.0: c.say(tone(s, voice_)[::3].tobytes())  # noqa: E731
            else:
                line = await d.h.signal.ring(7, number=ROBIN)
                await d.h.answered(line)
                talk = d.h.bridge.call
                say = lambda s=3.0: line.say(tone(s, voice_))              # noqa: E731

            async def they_speak(*s):
                n = len(d.h.posts)
                say(*s)
                await until(lambda: len(d.h.posts) > n, 40)

            await they_speak()
            assert not played                                    # nobody has been recognised yet
            for _ in range(4 if are else 2):                     # a busy machine can miss the pause
                await until(lambda: not talk._turns.hearing)
                await d.h.speaks("It is locked, and it was locked all night long, as far as I can tell. " * 4)
                await until(lambda: talk._speaking)              # the echo canceller has to hear her
                await until(lambda: not talk._busy)
                known = any(v.get("speaker", "").endswith(("robin", "kate")) for v in d.h.voices[:-1])
                if played if are else known:
                    break
                hears("and")                                      # something long, and they pause on the "and"
                await they_speak(11.0)
                await asyncio.sleep(1)
            assert bool(played) is are and all(x < 0.7 for x in played)

    run(go())


def test_something_else_takes_the_sound(house, hears, no_fillers):
    """She waits meanwhile and then goes on; and an empty room costs next to nothing."""
    async def go():
        house.reply = " ".join(["This is one of many long sentences that she has to say today."] * 5)
        async with Desk(house) as d:
            c = await d.client()
            await greeted(d, c)
            hears("how was your day")
            c.say(words("how was your day")[::3].tobytes())
            await until(lambda: c.loud)
            c.mark()
            await c.tell(type="interrupted", on=True)
            await until(lambda: "stop" in c.first and not c.loud)
            await asyncio.sleep(1.5)
            assert not c.loud and len(d.h.posts) == 1 and not c.why
            await c.tell(type="interrupted", on=False)
            await until(lambda: c.loud)
            await until(lambda: c.states[-1] == "listening", 40)
            talk = d.talk()
            waiting = talk.sound._waiting
            talk.sound.muted = False
            talk.sound.still(1000)
            assert talk.sound._waiting == waiting + 32000
            for nonsense in (None, -5, 1e9, "x"):
                talk.sound.still(nonsense)
            assert talk.sound._waiting <= waiting + 32000
            await c.tell(type="echo", on=False)
            await until(lambda: talk.sound.echoes)
            talk._active_at -= 9 * 3600                          # hours of quiet
            await asyncio.sleep(0.3)
            assert not c.why

    run(go())


@pytest.mark.parametrize("begins", [0, 100, 227, 300, 455, 600])     # samples: it has to be found in every third of a frame
@pytest.mark.parametrize("stalls", [False, True])
def test_his_sound_comes_as_the_page_sent_it(house, monkeypatch, begins, stalls):
    """To the last bit, whenever he begins to speak and whether or not the network has stalled before. The
    engine works with 48 kHz; a page's 16 have to come out of that as they went in, or every "s" is dull."""
    kept = []
    monkeypatch.setattr(session.Call, "_keep_sound", lambda self, _s, x, *a: kept.append(np.rint(x * 32768).astype("<i2")))
    monkeypatch.setattr(session.stream_stt.StreamSession, "keep", True, raising=False)
    monkeypatch.setattr(session.Call, "_final", (lambda real: lambda self, s, early: (setattr(s, "keep", True), real(self, s, early))[1])(session.Call._final))
    rng = np.random.default_rng(begins)
    said = (np.frombuffer(mic(1.6), "<i2") * 0.7 + rng.integers(-40, 40, 25600)).astype("<i2")      # no two samples alike

    async def go():
        async with Desk(house) as d:
            c = await d.client()
            await greeted(d, c)
            if stalls:
                line, sock = d.talk().sound, d.talk().sound.feed
                line.feed = lambda pcm: None
                await asyncio.sleep(sound.STARVED_S + 0.3)
                line.feed = sock
            c.say(bytes(begins * 2) + said.tobytes())
            await until(lambda: kept)

    run(go())
    x = kept[0]
    at = next(i for i in range(len(x)) if np.array_equal(x[i:i + 40], said[4000:4040]))
    n = min(len(x) - at, len(said) - 4000)
    assert n > 16000 and np.array_equal(x[at:at + n], said[4000:4000 + n])


def test_how_much_of_the_microphone_came(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(sound.time, "monotonic", lambda: now[0])
    a = sound.ClientAudio()
    for i in range(100):
        now[0] += 0.05
        if i % 10:                             # the browser loses every tenth piece
            a.feed(mic(0.05))
    now[0] += 60                               # muted: nothing was expected
    a.feed(mic(0.05))
    came, secs = a.mic_s
    assert 4.4 < came < 4.6 and 4.9 < secs < 5.1
