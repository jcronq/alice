"""An old smart speaker in the room (apps/alice-console/backend/echo).

No Echo, no network beyond this machine, no speech model, no Alice: a simulated Echo
(apps/alice-console/scripts/echo_sim.py) on a real socket and in real time, the console's
fake speech engines, a chat file, and voices that are what the test says they are. The turn
taking is the real thing, in Node. People are made up.
"""
from __future__ import annotations

import asyncio
import contextlib
import importlib
import json
import logging
import os
import shutil
import sys
import time
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")

_CONSOLE_DIR = Path(__file__).resolve().parents[1] / "apps" / "alice-console"
sys.path[:0] = [str(_CONSOLE_DIR), str(_CONSOLE_DIR / "scripts")]

try:
    speaker = importlib.import_module("backend.speaker")
    vad = importlib.import_module("backend.vad")
    voice = importlib.import_module("backend.voice")
    session = importlib.import_module("backend.calls.session")
    house_module = importlib.import_module("backend.echo.house")
    link_module = importlib.import_module("backend.echo.link")
    sound = importlib.import_module("backend.echo.sound")
    visit_module = importlib.import_module("backend.echo.visit")
    who_module = importlib.import_module("backend.echo.who")
    guest = importlib.import_module("backend.echo.guest")
    wyoming = importlib.import_module("backend.echo.wyoming")
    bridge = importlib.import_module("backend.calls.bridge")
    sim = importlib.import_module("echo_sim")
except ImportError as e:
    pytest.skip(f"alice-console deps missing: {e}", allow_module_level=True)

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="no node")
IDLE, LISTENING, THINKING, SPEAKING = sim.IDLE, sim.LISTENING, sim.THINKING, sim.SPEAKING


async def until(what, secs=30.0):
    end = time.monotonic() + secs
    while not what():
        assert time.monotonic() < end, "it didn't happen"
        await asyncio.sleep(0.01)


class World:
    """A house with Echos in it, and a chat Alice answers in."""

    def __init__(self, folder: Path) -> None:
        self.folder, self.config = folder, folder / "echo.yaml"
        self.posts: list[dict] = []
        self.reply: str | None = "All good here."
        self.reply_after = 0.0
        self.known = True                      # does the status page know rooms?
        self.asked: list[tuple[str, list]] = []      # of the quick model
        self.guest_says = ["Hello there. ", "Nice to hear you."]
        self.told: list[dict] = []
        self.echos: dict[str, object] = {}
        self.deps = session.Deps(post=None, chat_log=self.log, server_ready=None, quick=self._quick,
                                 about_her=lambda: "THE PUBLIC PAGE")
        self.house = house_module.House(self.config, self.deps, post=self._post,
                                        thread_of={"robin": None, "sam": "sam"}.__getitem__,
                                        tell=lambda **m: bool(self.told.append(m)) or True)
        self._later: set[asyncio.Task] = set()

    def log(self, thread) -> Path:
        return self.folder / f"chat-{thread or 'owner'}.jsonl"

    def write(self, thread, **row) -> dict:
        row = {"id": os.urandom(4).hex(), "at": str(time.time()), **row}
        with self.log(thread).open("a") as fh:
            fh.write(json.dumps(row) + "\n")
        return row

    async def _post(self, text, thread, client_id, room, about, speaker_) -> None:
        if not self.known:
            raise RuntimeError
        row = self.write(thread, **{"from": thread or "owner"}, text=text, client_id=client_id)
        self.posts.append({"text": text, "thread": thread, "room": room, "speaker": speaker_, "about": about, "at": row["at"]})
        if self.reply is not None:
            async def answer(reply=self.reply):
                await asyncio.sleep(self.reply_after)
                self.write(thread, **{"from": "alice"}, kind="reply", text=reply, in_reply_to=row["at"])
            t = asyncio.create_task(answer())
            self._later.add(t)

    async def _quick(self, model, system, messages):
        self.asked.append((system, messages))
        for d in self.guest_says:
            await asyncio.sleep(0.01)
            yield d

    async def __aenter__(self) -> "World":
        return self

    async def on(self, *rooms, follow=2.0, model="quick-1", people=("robin", "sam"), word="", **kw) -> list:
        for room in rooms:
            self.echos[room] = await sim.SimEcho(f"Echo {room}", **kw).open()
        self.config.write_text(json.dumps({
            "enabled": True, "people": list(people), "guest_model": model, "follow_up_seconds": follow, "wake_word": word,
            "echos": [{"room": r, "address": "127.0.0.1", "port": e.port} for r, e in self.echos.items()]}))
        self._run = asyncio.create_task(self.house.run())
        await until(lambda: all(e.running for e in self.echos.values()))
        return list(self.echos.values())

    async def __aexit__(self, *_exc) -> None:
        self._run.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._run
        for e in self.echos.values():
            await e.close()


@pytest.fixture
def world(monkeypatch, tmp_path):
    monkeypatch.setattr(voice, "VOICE_BACKEND", "fake")
    monkeypatch.setattr(voice, "VOICE_DIR", tmp_path / "voice")
    monkeypatch.setattr(voice, "VOICE_CFG", tmp_path / "voice.json", raising=False)
    monkeypatch.setattr(speaker, "SPEAKERS_FILE", tmp_path / "speakers.json")
    monkeypatch.setattr(speaker, "SCORES_LOG", tmp_path / "scores.jsonl")
    monkeypatch.setattr(speaker, "_recent", [])
    monkeypatch.setattr(voice, "_ENGINES", {})
    monkeypatch.setattr(vad, "_VAD", {})
    monkeypatch.setattr(house_module, "LOOK_S", 0.1)
    return World(tmp_path)


@pytest.fixture
def hears(monkeypatch):
    """What the recogniser hears, and in whose voice. The real gate decides what that means."""
    now = {"text": "what is the capital of france", "speaker": "robin"}
    monkeypatch.setattr(speaker, "enrolled", lambda: {"robin": {"display": "Robin"}, "sam": {"display": "Sam"}})

    async def transcribe_file(path, suffix, n, meta, judge=None):
        now["meta"] = json.loads(meta)
        path.unlink(missing_ok=True)
        res = {"speaker": now["speaker"], "text": now["text"], **now.get("more", {})}
        return {"text": now["text"], "speech_s": 1.5, "speaker": res, "voice_token": speaker.issue_token(res)}

    monkeypatch.setattr(voice, "transcribe_file", transcribe_file)
    monkeypatch.setenv("ALICE_CONSOLE_VOICE_FAKE_TEXT", now["text"])
    return now


@pytest.fixture
def no_fillers(monkeypatch):
    monkeypatch.setattr(visit_module, "FILL_AFTER_S", ())


def run(coro):
    asyncio.run(asyncio.wait_for(coro, 60))


async def said(echo, secs=1.5):
    echo.say(sim.tone(secs))
    await until(lambda: not echo.talking)


# ── the protocol ──


def test_what_goes_out_can_be_read_back():
    async def go():
        r = asyncio.StreamReader()
        r.feed_data(wyoming.encode("audio-chunk", {"rate": 16000}, b"\1\2") + wyoming.encode("played"))
        r.feed_eof()
        assert await wyoming.read(r) == wyoming.Event("audio-chunk", {"rate": 16000}, b"\1\2")
        assert (await wyoming.read(r)).type == "played"
        assert await wyoming.read(r) is None

    run(go())


@pytest.mark.parametrize("raw", [
    b"not json\n", b"[1]\n", b'{"type": 3}\n', b'{"type": "x", "data_length": -1}\n',
    b'{"type": "x", "payload_length": 99999999}\n', b'{"type": "x", "data_length": "9"}\n',
    b'{"type": "x", "data_length": true}\n', b'{"type": "x", "data_length": 3}\nabc', b"x" * 20000 + b"\n",
])
def test_nonsense_from_the_network_is_refused(raw):
    async def go():
        r = asyncio.StreamReader(limit=wyoming.MAX_HEADER)
        r.feed_data(raw)
        r.feed_eof()
        with pytest.raises(wyoming.BadEvent):
            await wyoming.read(r)

    run(go())


def test_the_echo_can_find_its_fields():
    """hassmic looks for a key by its name in header and data together."""
    raw = wyoming.encode("audio-start", {"rate": 24000, "width": 2, "channels": 1})
    head, _, data = raw.partition(b"\n")
    assert head.startswith(b'{"type": "audio-start"') and b"type" not in data and len(raw) < 8192


# ── the settings ──


GOOD = {"enabled": True, "people": ["robin"], "echos": [{"room": "kitchen", "address": "192.168.7.20"}]}


@pytest.mark.parametrize("change,off", [
    ({}, False), ({"enabled": "yes"}, True), ({"enabled": False}, True),
])
def test_off_unless_it_says_so(change, off):
    assert (house_module.parse(json.dumps({**GOOD, **change})) is None) is off


@pytest.mark.parametrize("change", [
    {"echos": [{"room": "kitchen", "address": "8.8.8.8"}]},          # not at home
    {"echos": [{"room": "kitchen", "address": "echo.example.com"}]},    # a name can lead anywhere
    {"echos": [{"room": "kitchen", "address": "0.0.0.0"}]},
    {"echos": [{"room": "a\nb: c", "address": "192.168.7.20"}]},
    {"echos": [{"room": "a", "address": "192.168.7.20"}, {"room": "a", "address": "192.168.7.21"}]},
    {"echos": [{"room": "a", "address": "192.168.7.20"}, {"room": "b", "address": "192.168.7.20"}]},
    {"people": ["unknown"]}, {"people": ["multiple"]}, {"people": ["probably:robin"]},
    {"follow_up_seconds": 3600}, {"wake_word": "a.*b"},
])
def test_what_cannot_be_right_is_refused(change):
    with pytest.raises((ValueError, KeyError)):
        house_module.parse(json.dumps({**GOOD, **change}))


# ── who ──


def token(who, **more):
    return {"token": speaker.issue_token({"speaker": who, "text": "x", **more})}


LINES = [{"speaker": "robin", "text": "a"}, {"speaker": "sam", "text": "b"}]


@pytest.mark.parametrize("tokens,may", [
    ([("robin", {})], "robin"),
    ([("sam", {})], "sam"),
    ([("unknown", {})], ""), ([("short", {})], ""), ([("probably:robin", {})], ""), ([("unconfirmed:kim", {})], ""),
    ([("junie", {})], ""),                                     # enrolled, but not in the settings
    ([("robin", {}), ("short", {})], "robin"),
    ([("robin", {}), ("unknown", {})], ""),                    # a guest adds something to it
    ([("robin", {}), ("probably:sam", {})], ""),
    ([("robin", {}), ("sam", {})], ""),
    ([("multiple", {"turns": LINES})], "multiple"),
    ([("multiple", {"turns": [*LINES, {"speaker": "unknown", "text": "c"}]})], ""),
    ([("multiple", {"turns": [*LINES, {"speaker": "(overlapping)", "text": "c"}]})], ""),
    ([("multiple", {})], ""),
    ([], ""),
])
def test_what_a_voice_allows(hears, monkeypatch, tokens, may):
    monkeypatch.setattr(speaker, "enrolled", lambda: {n: {} for n in ("robin", "sam", "junie")})
    v = who_module.RoomVoices(["robin", "sam"])
    assert v.who([token(w, **m) for w, m in tokens], "x")["may"] == may


@pytest.mark.parametrize("between,then,may", [
    ([], "short", "robin"),                    # "yes"
    ([], "unknown", ""),                       # enough to tell, and it isn't them
    ([], "probably:robin", ""),
    (["sam"], "short", "sam"),
])
def test_a_short_word_counts_as_the_last_ones(hears, monkeypatch, between, then, may):
    monkeypatch.setattr(speaker, "_recent", [])
    v = who_module.RoomVoices(["robin", "sam"])
    for w in ("robin", *between):
        assert v.who([token(w)], "x")["may"] == w
    assert v.who([token(then)], "x")["may"] == may


def test_a_used_or_invented_token_is_worth_nothing(hears):
    v = who_module.RoomVoices(["robin"])
    t = token("robin")
    assert v.who([dict(t)], "x")["may"] == "robin"
    assert v.who([dict(t)], "x")["may"] == "" and v.who([{"token": "made up"}], "x")["may"] == ""


# ── a conversation ──


@needs_node
def test_wake_talk_answer_and_a_follow_up_without_the_wake_word(world, hears, no_fillers, caplog):
    caplog.set_level(logging.INFO)

    async def go():
        async with world as w:
            [echo] = await w.on("kitchen")
            echo.wake()
            await said(echo)
            await until(lambda: echo.loud)
            first = echo.first_sound_after(echo.said_until)
            assert w.posts[0] == {**w.posts[0], "text": hears["text"], "thread": None, "room": "kitchen", "speaker": "robin"}
            await until(lambda: echo.state == LISTENING and not echo.loud)     # the ring says so
            await said(echo)
            await until(lambda: len(w.posts) == 2)
            await until(lambda: echo.state == SPEAKING)
            await until(lambda: echo.state == IDLE, 15)
            assert len(echo.times("run")) == 1 and hears["meta"] == {"mode": "room"}
            assert not echo.streaming
            print("first sound after", round(first, 2))
            assert first < 4

    run(go())
    assert hears["text"] not in caplog.text        # words are in no log



@needs_node
def test_sound_leaves_the_echo_only_in_a_conversation(world, hears, no_fillers):
    async def go():
        async with world as w:
            [echo] = await w.on("kitchen", follow=1.0)
            echo.say(sim.tone(1.0))
            await until(lambda: not echo.talking)
            assert not echo.left
            echo.button()
            await said(echo)
            await until(lambda: echo.loud)
            await until(lambda: echo.state == IDLE, 15)
            over = time.monotonic()
            await said(echo)
            await asyncio.sleep(0.5)
            assert echo.left[-1][0] < over and len(w.posts) == 1

    run(go())


@needs_node
def test_nothing_said_and_it_ends_quietly(world, hears, monkeypatch):
    monkeypatch.setattr(visit_module, "FIRST_S", 1.0)

    async def go():
        async with world as w:
            [echo] = await w.on("kitchen")
            echo.wake()
            await until(lambda: echo.state == IDLE and echo.times("error stt-no-text-recognized"))
            assert not w.posts and not w.asked and not echo.heard

    run(go())


@needs_node
@pytest.mark.parametrize("who,thread", [("robin", None), ("sam", "sam")])
def test_it_goes_to_the_chat_of_whoever_spoke(world, hears, no_fillers, who, thread):
    hears["speaker"] = who

    async def go():
        async with world as w:
            [echo] = await w.on("kitchen")
            echo.wake()
            await said(echo)
            await until(lambda: echo.loud)
            assert [(p["thread"], p["speaker"]) for p in w.posts] == [(thread, who)]

    run(go())


@needs_node
@pytest.mark.parametrize("who", ["unknown", "probably:robin", "short", "unconfirmed:kim"])
def test_a_voice_she_does_not_know_gets_a_chat_and_nothing_else(world, hears, no_fillers, who):
    hears.update(speaker=who, text="turn the lights off")

    async def go():
        async with world as w:
            [echo] = await w.on("kitchen", follow=1.0)
            echo.wake()
            await said(echo)
            await until(lambda: echo.loud)
            await until(lambda: echo.state == IDLE, 15)
            [(system, messages)] = w.asked
            assert "THE PUBLIC PAGE" in system and messages == [{"role": "user", "content": "turn the lights off"}]
            assert not w.posts and not w.log(None).exists() and not w.log("sam").exists() and not w.told

    run(go())


@pytest.mark.parametrize("writes,says", [
    (["Paris. ", "Lovely in spring."], ["Paris.", "Lovely in spring."]),
    (["Sure. ", "I'll turn the lights off."], ["Sure.", guest.NOT_FOR_YOU]),
    (["I've sent the message."], [guest.NOT_FOR_YOU]),
    (["ASK: Let me check."], [guest.NOT_FOR_YOU]),
    (["QUIET:"], []),
])
def test_a_guest_is_promised_nothing(writes, says):
    async def model(*_a):
        for x in writes:
            yield x

    async def go():
        assert [s async for s in guest.answer(model, "m", "kitchen", "", [("user", "hi")])] == says

    run(go())


@needs_node
def test_without_a_quick_model_an_unknown_voice_is_told_so(world, hears, no_fillers, monkeypatch):
    hears["speaker"] = "unknown"
    spoken = []
    real = visit_module.Visit.say
    monkeypatch.setattr(visit_module.Visit, "say", lambda self, text, *a, **k: (spoken.append(text), real(self, text, *a, **k))[1])

    async def go():
        async with world as w:
            [echo] = await w.on("kitchen", model="", follow=0.5)
            echo.wake()
            await said(echo)
            await until(lambda: echo.loud)
            assert not w.asked and not w.posts

    run(go())
    assert " ".join(spoken) == guest.NO_MODEL


@needs_node
def test_after_somebody_she_knows_the_television_is_not_answered(world, hears, no_fillers):
    async def go():
        async with world as w:
            [echo] = await w.on("kitchen")
            echo.wake()
            await said(echo)
            await until(lambda: echo.loud)
            await until(lambda: echo.state == LISTENING)
            hears["speaker"] = "unknown"
            await said(echo)
            await until(lambda: echo.state == IDLE, 15)
            assert len(w.posts) == 1 and not w.asked

    run(go())


# ── interrupting ──


LONG = " ".join(f"This is sentence number {n} of a long answer." for n in range(12))


@needs_node
def test_talking_over_her_stops_her(world, hears, no_fillers):
    world.reply = LONG

    async def go():
        async with world as w:
            [echo] = await w.on("kitchen")
            echo.wake()
            await said(echo)
            await until(lambda: echo.loud)
            await asyncio.sleep(1.5)
            w.reply, t = "Fine.", time.monotonic()
            echo.say(sim.tone(1.5))
            await until(lambda: not echo.loud and time.monotonic() > t + 0.3, 5)
            quiet = time.monotonic() - t
            print("quiet after", round(quiet, 2))
            assert quiet < 1.6
            await until(lambda: len(w.posts) == 2)
            assert w.posts[1]["about"]["heard"].endswith("…")
            await until(lambda: echo.loud)     # and the new answer is heard

    run(go())


@needs_node
def test_the_button_silences_her_and_the_next_answer_is_heard(world, hears, no_fillers):
    world.reply = LONG

    async def go():
        async with world as w:
            [echo] = await w.on("kitchen")
            echo.wake()
            await said(echo)
            await until(lambda: echo.loud)
            await asyncio.sleep(1.0)
            echo.button()
            await until(lambda: not echo.loud, 0.3)
            w.reply = "Fine."
            await said(echo)
            await until(lambda: len(w.posts) == 2)
            t = time.monotonic()
            await until(lambda: echo.loud)
            assert len(echo.times("run")) == 2 and echo.streaming       # the Echo began a new run by itself
            print("answer after the button", round(time.monotonic() - t, 2))
            await until(lambda: echo.state == LISTENING, 15)
            await until(lambda: echo.state == IDLE, 15)

    run(go())


@needs_node
@pytest.mark.parametrize("text", ["Stop.", "Never mind.", "Okay, thank you, bye.", "Alice, stop."])
def test_enough_ends_it(world, hears, no_fillers, text):
    hears["text"] = text

    async def go():
        async with world as w:
            [echo] = await w.on("kitchen", follow=5)
            echo.wake()
            await said(echo)
            await until(lambda: echo.state == IDLE, 5)
            assert not w.posts and not w.asked and not echo.heard

    run(go())


@pytest.mark.parametrize("text,asked,enough", [
    ("Stop", False, True), ("cancel", True, False), ("that's all, thanks", False, True), ("be quiet", False, True),
    ("stop the music", False, False), ("cancel my appointment", False, False), ("okay", False, False), ("no", False, False),
])
def test_what_is_enough(text, asked, enough):
    assert visit_module.is_enough(text, asked=asked) is enough


@needs_node
def test_muting_takes_back_what_was_being_said(world, hears, monkeypatch):
    monkeypatch.setattr(sound, "STARVED_S", 0.5)

    async def go():
        async with world as w:
            [echo] = await w.on("kitchen")
            echo.wake()
            echo.say(sim.tone(5))
            await asyncio.sleep(2)
            echo.mute()
            muted = time.monotonic()
            await until(lambda: not w.house.visits, 5)
            await asyncio.sleep(0.5)
            assert not w.posts and not w.asked and echo.left[-1][0] <= muted + 0.01
            echo.wake()
            echo.button()
            await asyncio.sleep(0.3)
            assert echo.state == IDLE

    run(go())


@needs_node
def test_muting_while_she_answers_lets_her_finish(world, hears, no_fillers, monkeypatch):
    monkeypatch.setattr(sound, "STARVED_S", 0.5)
    world.reply = "One sentence. And a second one. And a third one."

    async def go():
        async with world as w:
            [echo] = await w.on("kitchen", follow=5)
            echo.wake()
            await said(echo)
            await until(lambda: echo.loud)
            echo.mute()
            t = time.monotonic()
            await until(lambda: echo.state == IDLE, 10)
            assert max(at for at, db in echo.heard if db > sim.LOUD) > t + 0.7 and echo.times("played")

    run(go())


# ── was it the wake word, and was she meant? ──


@pytest.mark.parametrize("text,to_her", [
    ("Alice, what time is it?", True), ("Hey Alice, turn the lights off.", True), ("Alice what time is it", True),
    ("Ellis, what time is it?", True), ("Okay, Alice, stop.", True), ("Alice.", True), ("Alice, was it raining?", True),
    ("Alice can you hear me", True), ("Alice is it raining?", True),
    ("Alice said it would rain.", False), ("Alice\u2019s got it on her list.", False), ("Alice told me about it.", False),
    ("At least it didn't rain.", False), ("A list of things.", False), ("Alex, come here.", False),
    ("Dallas is hot.", False), ("I asked Alice about it.", False), ("", False),
])
def test_was_she_meant(text, to_her):
    assert importlib.import_module("backend.echo.word").meant(text, "alice") is to_her


@needs_node
@pytest.mark.parametrize("text,button,posted", [
    ("Alice, what time is it?", False, 1), ("At least it didn't rain.", False, 0),
    ("Alice said it would rain.", False, 0), ("What time is it?", True, 1),
])
def test_a_false_alarm_becomes_nothing(world, hears, no_fillers, text, button, posted):
    hears["text"] = text

    async def go():
        async with world as w:
            [echo] = await w.on("kitchen", follow=0.5, word="alice")
            echo.button() if button else echo.wake(sim.tone(0.6))
            await said(echo)
            await until(lambda: echo.state == IDLE, 15)
            assert len(w.posts) == posted and not w.asked and bool(echo.heard) is bool(posted)

    run(go())


@needs_node
def test_her_name_and_then_a_pause(world, hears, no_fillers):
    hears["text"] = "Alice."

    async def go():
        async with world as w:
            [echo] = await w.on("kitchen", word="alice")
            echo.wake(sim.tone(0.6))
            await asyncio.sleep(2.5)
            assert not w.posts and echo.state == LISTENING
            hears["text"] = "What time is it?"
            await said(echo)
            await until(lambda: echo.loud)
            assert [p["text"] for p in w.posts] == ["What time is it?"]

    run(go())


# ── the line ──


@needs_node
def test_a_broken_line_ends_it_and_the_echo_is_found_again(world, hears, no_fillers):
    world.reply = LONG

    async def go():
        async with world as w:
            [echo] = await w.on("kitchen")
            echo.wake()
            await said(echo)
            await until(lambda: echo.loud)
            echo.drop()
            await until(lambda: not w.house.visits, 5)
            await until(lambda: len(echo.times("connected")) == 2 and echo.running, 5)
            w.reply = "Back again."
            echo.wake()
            await said(echo)
            await until(lambda: len(w.posts) == 2 and echo.loud, 15)

    run(go())


@needs_node
def test_a_broken_line_in_the_middle_of_a_sentence_sends_nothing(world, hears):
    async def go():
        async with world as w:
            [echo] = await w.on("kitchen")
            echo.wake()
            echo.say(sim.tone(3))
            await asyncio.sleep(1.5)
            echo.drop()
            await until(lambda: not w.house.visits, 5)
            await asyncio.sleep(0.5)
            assert not w.posts and not w.asked

    run(go())


def test_something_else_at_the_address_is_left_alone(world):
    async def go():
        async with world as w:
            e = await sim.SimEcho("Somebody else's Echo").open()
            heard = []
            link = link_module.Link(link_module.EchoAt("kitchen", "127.0.0.1", e.port, "Echo kitchen"),
                                    lambda _l: heard.append(1), lambda _l: None)
            w._run = asyncio.create_task(link.run())
            await until(lambda: e.times("disconnected"))
            assert not e.running and not heard
            await e.close()

    run(go())


def test_a_person_who_does_not_exist_switches_it_off(world, caplog):
    async def go():
        async with world as w:
            w._run = asyncio.create_task(w.house.run())
            w.config.write_text(json.dumps({**GOOD, "people": ["nobody"]}))
            await until(lambda: "the settings can't be used" in caplog.text)
            assert not w.house.links

    run(go())


@needs_node
def test_switched_off_in_the_settings(world, hears, no_fillers):
    world.reply = LONG

    async def go():
        async with world as w:
            [echo] = await w.on("kitchen")
            echo.wake()
            await said(echo)
            await until(lambda: echo.loud)
            w.config.write_text("enabled: false")
            await until(lambda: not echo.running and not w.house.links, 5)
            await until(lambda: not w.house.visits, 5)

    run(go())


# ── several Echos ──


@needs_node
@pytest.mark.parametrize("order", [("near", "far"), ("far", "near")])
def test_of_two_that_hear_the_same_word_the_clearer_one_answers(world, hears, no_fillers, order):
    async def go():
        async with world as w:
            await w.on("near", "far")
            near, far = w.echos["near"], w.echos["far"]
            far._noise = 700.0                 # the same voice, but more of the room
            for name in order:
                w.echos[name].wake()
                await asyncio.sleep(0.1)
            near.say(sim.tone(1.5))
            far.say(sim.tone(1.5, amp=0.2))
            await until(lambda: near.loud, 15)
            await until(lambda: far.state == IDLE)
            assert [p["room"] for p in w.posts] == ["near"] and not far.heard

    run(go())


@needs_node
def test_two_rooms_at_different_times_are_two_conversations(world, hears, no_fillers):
    async def go():
        async with world as w:
            a, b = await w.on("kitchen", "office")
            a.wake()
            await said(a)
            b.wake()
            await said(b)
            await until(lambda: any(x > 300 for _, x in a.heard) and any(x > 300 for _, x in b.heard), 15)
            assert sorted(p["room"] for p in w.posts) == ["kitchen", "office"]

    run(go())


# ── a long wait, and what isn't said aloud ──


@needs_node
def test_a_long_wait_is_filled_and_then_given_up(world, hears, monkeypatch):
    monkeypatch.setattr(visit_module, "FILL_AFTER_S", (0.5,))
    monkeypatch.setattr(visit_module, "OWED_S", 3.0)
    world.reply = None

    async def go():
        async with world as w:
            [echo] = await w.on("kitchen")
            echo.wake()
            await said(echo)
            await until(lambda: echo.loud)
            await until(lambda: echo.state == THINKING)      # the ring, after the filler
            await until(lambda: echo.state == IDLE, 15)
            assert len(w.posts) == 1

    run(go())


@needs_node
def test_a_status_page_that_does_not_know_rooms_gets_nothing(world, hears, no_fillers):
    world.known = False

    async def go():
        async with world as w:
            [echo] = await w.on("kitchen", follow=0.5)
            echo.wake()
            await said(echo)
            await until(lambda: echo.loud)                    # she says that something is broken
            assert not w.posts

    run(go())


@needs_node
def test_other_messages_in_the_chat_are_not_read_out(world, hears, no_fillers):
    world.reply = None

    async def go():
        async with world as w:
            [echo] = await w.on("kitchen")
            typed = w.write(None, **{"from": "owner"}, text="something private", client_id="browser")
            echo.wake()
            await said(echo)
            await until(lambda: w.posts)
            w.write(None, **{"from": "alice"}, kind="reply", text="Something private.", in_reply_to=typed["at"])
            w.write("sam", **{"from": "alice"}, kind="reply", text="Also private.", in_reply_to=typed["at"])
            await asyncio.sleep(1.0)
            assert not echo.heard

    run(go())


@needs_node
def test_her_answer_is_heard_while_she_still_writes(world, hears, no_fillers, tmp_path_factory):
    """Alice's daemon passes her words on over bridge.sock, as on a call."""
    world.reply = None
    folder = Path("/tmp") / f"echo-{os.getpid()}"
    folder.mkdir(exist_ok=True)

    async def go():
        async with world as w:
            [echo] = await w.on("kitchen", follow=1.0)
            b = bridge.Bridge(folder, session.Deps(post=None, chat_log=None, server_ready=None, room=w.house.visit_of))
            await b._keep_socket()
            echo.wake()
            await said(echo)
            await until(lambda: w.posts)
            r, out = await asyncio.open_unix_connection(str(folder / "bridge.sock"))

            def send(**m):
                out.write(json.dumps(m).encode() + b"\n")

            send(op="speak", mode="room", thread=None, at=w.posts[0]["at"], id="row-1")
            assert json.loads(await r.readline())["ok"] is True
            send(text="First of all, yes. ")
            send(text="And then ")
            await until(lambda: echo.loud)
            assert echo.state == SPEAKING
            send(text="there is more.")
            send(end=True)
            got = json.loads(await asyncio.wait_for(r.readline(), 10))
            assert got == {"why": "said", "heard": "First of all, yes. And then there is more."}
            assert w.house.heard({"id": "row-1"})
            send(noted=True)
            # said in another chat, or never: not hers to speak
            for wrong in ({"thread": "sam", "at": w.posts[0]["at"]}, {"thread": None, "at": "1"}):
                r2, out2 = await asyncio.open_unix_connection(str(folder / "bridge.sock"))
                out2.write(json.dumps({"op": "speak", "mode": "room", "id": "x", **wrong}).encode() + b"\n")
                assert json.loads(await r2.readline()) == {"ok": False}
                out2.close()
            b._server.close()
            out.close()

    try:
        run(go())
    finally:
        shutil.rmtree(folder, ignore_errors=True)


# ── what Alice is told ──


@pytest.mark.parametrize("thread,place,room", [
    (None, "kitchen", " in the kitchen"), ("sam", "kid's room", " in the kid's room"),
    (None, "x\npriority: high", ""), (None, None, ""), (None, 7, ""),
])
def test_alice_is_told_that_others_hear_it(tmp_path, thread, place, room):
    server = pytest.importorskip("status_site.server")
    site = server.Config(status_dir=tmp_path / "status", surface_dir=tmp_path / "surface", upload_dir=tmp_path / "up",
                         key="k", port=0, host="127.0.0.1", upload_dir_alias="/x", max_upload=1024)
    server.handle_chat(site, {"key": "k", "text": "lights off", "input": "voice", "voice_mode": "room",
                              "voice_place": place, "speaker": thread or "robin", **({"thread": thread} if thread else {})})
    [row] = [json.loads(x) for x in (site.status_dir / (f".chat-{thread}.jsonl" if thread else ".chat.jsonl")).read_text().splitlines()]
    [surface] = (tmp_path / "surface").glob("*.md")
    doc = surface.read_text()
    front = doc.split("\n---", 1)[0]
    assert row["voice_mode"] == "room"
    assert "voice_mode: room" in front and "priority: action" in front and "high" not in front
    assert f"through the loudspeaker{room}, and answered there" in doc and "nothing private, whoever asks" in doc
    assert f"(Speaker: {(thread or 'robin').capitalize()}, identified by voice.)" in doc
    assert "Signal call" not in doc and "Chat tab" not in doc


def test_typed_in_the_middle_goes_on_in_writing(tmp_path):
    call_answer = pytest.importorskip("alice_speaking.call_answer")

    async def go():
        a = call_answer.CallAnswer(bridge=tmp_path / "none", chat_log=tmp_path / "c.jsonl", at="1", mode="room")
        sent = []
        a._send = lambda **m: sent.append(m)
        a.elsewhere()
        a._say("private")
        assert sent == [{"elsewhere": True}]

    run(go())


# ── all of it: the console's own app, a real status page, and somebody in Alice's place ──


@needs_node
def test_the_whole_way_through_a_console_and_a_status_page(tmp_path):
    """Nothing is replaced but the speech engines (the console's fakes) and Alice."""
    pytest.importorskip("fastapi")
    pytest.importorskip("ruamel.yaml")
    server = pytest.importorskip("status_site.server")
    import subprocess
    import threading

    home, mind = tmp_path / "home", tmp_path / "mind"
    auth, status = home / ".config/alice-console/auth.json", mind / "inner/status"
    for d in (auth.parent, status, mind / "inner/status-server", mind / "soul", tmp_path / "surface"):
        d.mkdir(parents=True)
    auth.write_text(json.dumps({"username": "robin"}))
    (mind / "inner/status-server/key").write_text("k")
    site = server.Config(status_dir=status, surface_dir=tmp_path / "surface", upload_dir=tmp_path / "up", key="k",
                         port=0, host="127.0.0.1", upload_dir_alias="/x", max_upload=1024)
    http = server.make_server(site)
    threading.Thread(target=http.serve_forever, daemon=True).start()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ALICE_", "STATUS_"))}
    env |= {"HOME": str(home), "ALICE_MIND": str(mind), "ALICE_CONSOLE_AUTH": str(auth), "ALICE_CONSOLE_VOICE": "fake",
            "ALICE_CONSOLE_VOICE_DIR": str(tmp_path / "voice"), "ALICE_CONSOLE_VOICE_CLIPS_DIR": str(tmp_path / "clips"),
            "ALICE_CONSOLE_STATUS_SITE_URL": f"http://127.0.0.1:{http.server_address[1]}",
            "ALICE_CONSOLE_ECHO_CONFIG": str(home / "echo.yaml"), "ALICE_CONSOLE_VOICE_FAKE_TEXT": "turn the kitchen lights off please"}
    enroll = ("import sys, tempfile, pathlib, echo_sim\nfrom backend import speaker, voice\n"
              "ps = []\nfor i in range(3):\n    p = pathlib.Path(tempfile.mkdtemp()) / 'x.wav'\n"
              "    p.write_bytes(voice.wav_bytes(echo_sim.tone(2.5).astype('float32') / 32768, 16000)); ps.append(p)\n"
              "e, c, _ = speaker._enroll(ps)\nspeaker.save_speaker('robin', e, 3, c)\n")
    env["PYTHONPATH"] = os.pathsep.join([str(_CONSOLE_DIR), str(_CONSOLE_DIR / "scripts"), env.get("PYTHONPATH", "")])
    subprocess.run([sys.executable, "-c", enroll], cwd=_CONSOLE_DIR, check=True, timeout=60, env=env)
    app = "import time\nfrom fastapi.testclient import TestClient\nfrom backend import main\nwith TestClient(main.app):\n    time.sleep(90)"

    async def go():
        echo = await sim.SimEcho("Echo kitchen").open()
        (home / "echo.yaml").write_text(json.dumps({
            "enabled": True, "people": ["robin"], "follow_up_seconds": 1,
            "echos": [{"room": "kitchen", "address": "127.0.0.1", "port": echo.port, "name": "Echo kitchen"}]}))
        console = subprocess.Popen([sys.executable, "-c", app], cwd=_CONSOLE_DIR, env=env)
        try:
            await until(lambda: echo.running, 40)
            echo.wake()
            await said(echo, 2.0)
            await until(lambda: list((tmp_path / "surface").glob("*.md")), 15)
            [surface] = (tmp_path / "surface").glob("*.md")
            doc = surface.read_text()
            assert "voice_mode: room" in doc and "speaker: robin" in doc and "in the kitchen" in doc
            log = status / ".chat.jsonl"
            [row] = [json.loads(x) for x in log.read_text().splitlines()]
            assert "voice_clip" not in row and not list((tmp_path / "clips").rglob("*.wav"))
            with log.open("a") as fh:          # Alice
                fh.write(json.dumps({"id": "a1", "from": "alice", "at": "later", "kind": "reply", "text": "Done.",
                                     "in_reply_to": row["at"]}) + "\n")
            await until(lambda: echo.loud)
            await until(lambda: echo.state == IDLE, 15)
            # Somebody else's voice, and there is no quick model: she says so, and nothing is written down.
            n = len(echo.heard)
            echo.wake()
            echo.say(sim.tone(2.0, hz=1100))
            await until(lambda: len(echo.heard) > n and echo.loud, 15)
            assert len(log.read_text().splitlines()) == 2 and len(list((tmp_path / "surface").glob("*.md"))) == 1
        finally:
            console.kill()
            console.wait()
            await echo.close()

    try:
        asyncio.run(asyncio.wait_for(go(), 120))
    finally:
        http.shutdown()


def test_the_service_names_the_settings_and_a_test_console_has_none():
    unit = (_CONSOLE_DIR / "systemd/alice-console.service").read_text()
    assert "Environment=ALICE_CONSOLE_ECHO_CONFIG=%h/.config/alice-console/echo.yaml\n" in unit
    main = (_CONSOLE_DIR / "backend/main.py").read_text()
    assert 'ECHO_CONFIG = Path(d).expanduser() if (d := os.environ.get("ALICE_CONSOLE_ECHO_CONFIG")) else None' in main


def test_the_example_is_off():
    assert house_module.parse((_CONSOLE_DIR / "config/echo.yaml.example").read_text()) is None
