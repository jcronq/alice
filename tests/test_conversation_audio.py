"""Books, music and sounds in a conversation (apps/alice-console/backend/playing).

A real web socket or phone line, the real engine and the real decoder. The files are made
here: a tone whose pitch says which second of the book it is.
"""
from __future__ import annotations

import asyncio
import json
import time
import wave
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
av = pytest.importorskip("av")
pytest.importorskip("websockets")

from tests.test_alice_console_calls import (  # noqa: E402,F401
    KATES, POLICY, ROBIN, ROBINS, enrolled, hears, house, no_fillers, run, session, tone, until, voice, words)
from tests.test_calls_quick import Duo  # noqa: E402
from tests.test_console_conversation import Desk, greeted  # noqa: E402

from backend.calls import duo as duo_module, pair, quick  # noqa: E402
from backend.calls.audio import RATE, CallAudio  # noqa: E402
from backend.calls.delay import Echo  # noqa: E402
from backend.calls.session import Call  # noqa: E402
from backend.conversation import waiting  # noqa: E402
from backend.playing import player as player_module  # noqa: E402
from backend.playing.library import Library  # noqa: E402
from backend.playing.places import Places, Said  # noqa: E402
from backend.playing.tape import Tape  # noqa: E402
from backend.playing.words import Wish, nearly, next_one, understand  # noqa: E402

SECONDS = 40


def steps(secs=SECONDS, first=0, rate=RATE):
    """A tone of 400 Hz in the first second, 450 in the next, and so on."""
    hz = np.repeat(400 + 50 * (first + np.arange(secs)), rate)
    return (0.2 * 32767 * np.sin(2 * np.pi * np.cumsum(hz) / rate)).astype("<i2")


def second(x, rate=24000):
    """Which second is it?"""
    x = np.asarray(x, "float64")
    f = np.abs(np.fft.rfft(x * np.hanning(len(x)), 1 << 16))
    return (np.argmax(f) * rate / (1 << 16) - 400) / 50


def save(path: Path, x, rate=RATE, codec="pcm_s16le", **meta):
    path.parent.mkdir(parents=True, exist_ok=True)
    if codec == "pcm_s16le":
        with wave.open(str(path), "wb") as w:
            w.setparams((1, 2, rate, 0, "NONE", ""))
            w.writeframes(x.tobytes())
        return path
    with av.open(str(path), "w", format={"mp3": "mp3", "aac": "ipod", "flac": "flac"}[codec]) as box:
        box.metadata.update(meta)
        s = box.add_stream(codec, rate=rate, layout="mono")
        s.codec_context.open()
        fit = av.AudioResampler(format=s.format, layout="mono", rate=rate, frame_size=s.codec_context.frame_size or None)
        for i in range(0, len(x), rate):
            f = av.AudioFrame.from_ndarray(x[None, i:i + rate], format="s16", layout="mono")
            f.sample_rate, f.pts = rate, i
            for y in fit.resample(f):
                box.mux(s.encode(y))
        for y in fit.resample(None):
            box.mux(s.encode(y))
        box.mux(s.encode(None))
    return path


@pytest.fixture
def media(tmp_path):
    m = tmp_path / "media"
    save(m / "books/Ann Author - The Long Walk/The Long Walk.wav", steps())
    for n in (1, 2, 10):
        save(m / f"books/Bo Writer/Short Days/Chapter {n}.wav", steps(4, first=n))
    save(m / "music/Quiet Songs/01 Rain.wav", steps(20))
    save(m / "music/Quiet Songs/02 Snow.wav", steps(20))
    for n in range(3):
        save(m / f"sounds/hm/hm {n}.wav", steps(1, first=4 * n)[:RATE * 2 // 5])
    save(m / "secret/diary.wav", steps(2))
    (m / "books/notes.txt").write_text("no sound")
    (m / "books/way out.wav").symlink_to(m / "secret/diary.wav")
    (m / "books/away").symlink_to(m / "secret")
    return m


def folders(m):
    return {"books": [str(m / "books")], "music": [str(m / "music")], "sounds": [str(m / "sounds")]}


def allow(h, m, people=("robin",)):
    p = json.loads((h.folder / "policy.json").read_text())
    h.policy({**p, "folders": folders(m), "people": [{**x, "audio": x["id"] in people} for x in p["people"]]})


async def desk_with(d, m, **hello):
    allow(d.h, m)
    await until(lambda: d.h.bridge.library is not None and d.h.bridge.person_of(None).audio)
    c = await d.client(**hello)
    await greeted(d, c)
    return c


async def ask(h, **req):
    got, _ = await h.request(**{"op": "audio", "person": "robin", "live": True, "at": "", **req})
    return got


def now(c, secs=0.3):
    """Which second of the file is heard at the client."""
    return second(np.frombuffer(bytes(c.heard[-int(24000 * secs) * 2:]), "<i2"))


# ── which files ──


def test_only_what_lies_in_the_folders(media):
    lib = Library(folders(media))
    ids = lib.names()
    assert ids == ["books/Ann Author - The Long Walk", "books/Bo Writer/Short Days", "music/Quiet Songs",
                   "music/Quiet Songs/01 Rain.wav", "music/Quiet Songs/02 Snow.wav",
                   "sounds/hm", "sounds/hm/hm 0.wav", "sounds/hm/hm 1.wav", "sounds/hm/hm 2.wav"]
    assert [f.stem for f in lib.get("books/Bo Writer/Short Days").files] == ["Chapter 1", "Chapter 2", "Chapter 10"]
    for bad in ("../secret/diary.wav", "books/../secret/diary.wav", str(media / "secret/diary.wav"), "/etc/passwd",
                "books/way out.wav", "books/away/diary.wav", "books/notes.txt", ""):
        assert lib.get(bad) is None, bad
        assert all(i.id in ids for i in lib.find(bad))
    assert lib.pick("the long walk")[0].id.endswith("Long Walk")
    assert lib.pick("quiet songs")[0].id == "music/Quiet Songs"
    assert lib.pick("snow")[0].title == "02 Snow"
    assert lib.pick("something else")[1] == []
    assert lib.pick("the long goodbye") == (None, [lib.get("books/Ann Author - The Long Walk")])      # half of it: ask
    # Swapped for a link after it was found:
    song = lib.get("music/Quiet Songs/01 Rain.wav")
    song.files[0].unlink()
    song.files[0].symlink_to(media / "secret/diary.wav")
    with pytest.raises(PermissionError):
        song.file(0)


def test_a_playlist_is_no_sound(tmp_path):
    good = save(tmp_path / "good.wav", steps(1))
    bad = tmp_path / "bad.mp3"
    for text in (f"#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\nfile://{good}\n#EXT-X-ENDLIST\n",
                 f"ffconcat version 1.0\nfile '{good}'\n"):
        bad.write_text(text)
        with pytest.raises(Exception):
            Tape(bad).open()


@pytest.mark.parametrize("name,codec,rate", [("a.wav", "pcm_s16le", 44100), ("a.mp3", "mp3", 44100), ("a.m4b", "aac", 44100),
                                             ("a.flac", "flac", 48000)])
def test_any_place_in_a_file(tmp_path, name, codec, rate):
    t = Tape(save(tmp_path / name, steps(rate=rate), rate, codec)).open()
    try:
        assert abs(t.duration - SECONDS) < 0.2
        for at in (0.5, 33.5, 12.5, 12.1, 38.5):
            i, end = int(at * RATE), time.monotonic() + 5
            while len(x := t.take(i, RATE // 5)) < RATE // 5:
                assert time.monotonic() < end
                time.sleep(0.01)
            assert int(at) - 0.3 < second(x, RATE) < int(at) + 0.3
        t.take(int(39.5 * RATE), 1)
        while not t.over(41 * RATE):
            time.sleep(0.01)
    finally:
        t.close()


# ── what they say ──


@pytest.mark.parametrize("text,wish", [
    ("Go on.", Wish("resume")), ("Okay, go on with the book, please.", Wish("resume")), ("Alice, continue.", Wish("resume")),
    ("Keep reading", Wish("resume")), ("Alright, you can play the audiobook again.", Wish("resume")),
    ("Pause.", Wish("pause")), ("Stop the music.", Wish("pause")), ("pause the book for a moment", Wish("pause")),
    ("Go back thirty seconds.", Wish("seek", by_s=-30)), ("go back a bit", Wish("seek", by_s=-30)), ("Rewind 2 minutes", Wish("seek", by_s=-120)),
    ("skip ahead a minute and a half", Wish("seek", by_s=90)), ("skip forward twenty five seconds", Wish("seek", by_s=25)),
    ("Next chapter.", Wish("seek", chapter=1)), ("Skip to the next chapter, please", Wish("seek", chapter=1)),
    ("previous chapter", Wish("seek", chapter=-1)), ("Start this chapter over", Wish("seek", chapter=0)),
    ("Yes.", None), ("Go on a diet", None), ("Can you go on and tell me about the garage?", None), ("Don't go on.", None),
    ("Not yet, go on later", None), ("Stop at the store", None), ("Did he play the piano?", None), ("What happens in the next chapter?", None),
    ("Play something by Bach", None), ("go back home", None), ("skip", None), ("What is the book called?", None)])
def test_what_counts_as_a_wish(text, wish):
    assert understand(text, near=True) == wish


def test_go_on_may_mean_her():
    assert understand("Go on.", near=False) is None and understand("Stop.", near=False) is None
    assert understand("Go on with the book.", near=False) == Wish("resume")
    assert understand("Yes, please.", near=True, she_said="Shall I go on with the book?") == Wish("resume")
    assert understand("Yes.", near=True, she_said="Do you want to continue the book? Or is the garage more urgent?") is None


# ── in a conversation ──


@pytest.mark.parametrize("client", ["mixed", "own"])
def test_he_speaks_and_it_stops_until_he_says_go_on(house, hears, no_fillers, media, client):  # noqa: F811
    async def go():
        house.reply = "It was the uncle."
        async with Desk(house) as d:
            c = await desk_with(d, media, player=client == "own")
            t = FilePlayer(c) if client == "own" else None
            got = await ask(d.h, do="play", what="long walk")
            assert got["ok"] and "The Long Walk" in got["now"]
            p = d.talk().player
            await until(lambda: p.playing and p._now > 3 * RATE)
            if not t:
                assert 1.5 < now(c) < 4
            hears("who was that man")
            c.say(words("who was that man")[::3].tobytes())
            began = time.monotonic()
            await until(lambda: not p.playing)
            assert time.monotonic() - began < 0.6
            at = p._at
            await until(lambda: d.h.posts)
            assert d.h.posts[0][0] == "who was that man" and "is paused" in d.h.about[0]["audio"]
            await until(lambda: d.talk()._speaking)
            await until(lambda: not d.talk()._busy)
            await asyncio.sleep(3)                               # her answer is over, and it doesn't begin again
            assert not p.playing and not c.loud and abs(p._at - at) < RATE * 0.3
            at = p._at
            hears("okay go on")
            c.say(words("okay go on")[::3].tobytes())
            await until(lambda: p.playing and d.talk().sound.rolling)
            assert abs(p._audio._tape_sent - at) < RATE or t
            await asyncio.sleep(0.8)
            assert at < p._now < at + 2 * RATE
            if t:
                assert t.did[:3] == ["load", "volume", "play"] and t.at0 == pytest.approx(at / RATE, abs=0.01)
            else:
                assert at / RATE - 1.2 < now(c, 0.2) < at / RATE + 1.5
            assert len(d.h.posts) == 1                           # that was no message for her
            await c.tell(type="stop")
            await until(lambda: not p.playing)
            await asyncio.sleep(0.5)
            assert not c.loud

    run(go())


class FilePlayer:
    """A client that plays files itself."""

    def __init__(self, c):
        self.c, self.did, self.at0, self.since, self.id = c, [], 0.0, None, ""
        c.on_player = self.on

    @property
    def at(self):
        return self.at0 + (time.monotonic() - self.since if self.since else 0)

    async def on(self, d):
        if d["op"] == "load":
            self.did, self.id, self.at0, self.since, self.url = [], d["id"], d["at_ms"] / 1000, None, d["url"]
        self.did.append(d["op"])
        if d["op"] == "play":
            self.since = time.monotonic()
        if d["op"] == "pause":
            self.at0, self.since = self.at, None
        if d["op"] in ("play", "pause"):
            await self.c.tell(type="player", id=self.id, state="playing" if self.since else "paused", at_ms=int(self.at * 1000))


def test_the_file_goes_to_whom_it_is_played_and_to_nobody_else(house, media):  # noqa: F811
    import urllib.error
    import urllib.request

    async def go():
        async with Desk(house) as d:
            c = await desk_with(d, media, player=True)
            t = FilePlayer(c)
            assert (await ask(d.h, do="play", what="long walk"))["ok"]
            await until(lambda: "play" in t.did)
            await d.client("sam")

            def get(url, who="robin", **headers):
                try:
                    with urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{d.port}{url}?who={who}", headers=headers)) as r:
                        return r.status, r.read()
                except urllib.error.HTTPError as e:
                    return e.code, b""

            whole = (media / "books/Ann Author - The Long Walk/The Long Walk.wav").read_bytes()
            assert await asyncio.to_thread(get, t.url) == (200, whole)
            assert await asyncio.to_thread(lambda: get(t.url, Range="bytes=100-199")) == (206, whole[100:200])
            assert (await asyncio.to_thread(get, t.url, "sam"))[0] == 404
            assert (await asyncio.to_thread(get, t.url[:-3] + "abc"))[0] == 404
            t.at0, t.since = 7.0, None                           # its system took the sound
            await c.tell(type="player", id=t.id, state="paused", at_ms=7000)
            p = d.talk().player
            await until(lambda: not p.playing and p._at == 7 * RATE)

    run(go())


def test_the_place_holds_on_another_device_and_for_each_person(house, hears, no_fillers, media):  # noqa: F811
    async def go():
        async with Desk(house) as d:
            c = await desk_with(d, media)
            assert (await ask(d.h, do="play", what="short days"))["ok"]
            p = d.talk().player
            await until(lambda: p.playing and p.n == 1 and p._now > RATE)       # over the end of a file
            await c.drop()
            await until(lambda: not p.playing)                   # the line is gone
            at = p._at
            b = await d.client()                                 # another device
            q = d.talk().player
            assert q is not p
            await until(lambda: q.item is not None)
            assert (q.n, q._at) == (1, pytest.approx(at, abs=RATE // 100)) and not q.playing
            await asyncio.sleep(1)
            assert not q.playing and not b.loud
            hears("go on")                                       # that could be about anything
            b.say(words("go on")[::3].tobytes())
            await until(lambda: d.h.posts)
            assert not q.playing
            await until(lambda: not d.talk()._busy and b.states[-1] == "listening")
            hears("go on with the book")
            b.say(words("go on with the book")[::3].tobytes())
            await until(lambda: q.playing and q._audio.rolling)
            assert q.n == 1
            q.pause()
            assert (await ask(d.h, do="seek", by_s=-600))["ok"] and (q.n, q._from) == (0, 0)
            assert "Chapter 10" in (await ask(d.h, do="seek", chapter="10"))["now"]
            assert (await ask(d.h, do="seek", chapter="44"))["error"] == "no_chapter"
            q.pause()
            player_module._notes.submit(lambda: None).result()
            assert Places(player_module.folder(), "robin").get(q.item.id)["file"] == 2
            assert Places(player_module.folder(), "sam").get(q.item.id) == {}

    run(go())


def test_who_may_start_it_and_when(house, hears, no_fillers, media):  # noqa: F811
    async def go():
        house.reply = ""
        async with Desk(house) as d:
            c = await desk_with(d, media)
            await d.client("sam")
            assert (await ask(d.h, do="play", what="walk", person="sam"))["error"] == "off"
            assert (await ask(d.h, do="play", what="walk", person="kim"))["error"] == "no_conversation"
            assert (await ask(d.h, do="play", what="walk", live=False))["error"] == "not_asked"      # a job that is done
            assert (await ask(d.h, do="play", what="../secret/diary.wav"))["error"] == "not_found"
            hears("play the long walk")
            c.say(words("play the long walk")[::3].tobytes())
            await until(lambda: d.h.posts)
            first = d.h.at
            await until(lambda: first in d.talk()._ours)
            assert (await ask(d.h, do="play", what="long walk", at=first))["ok"]
            p = d.talk().player
            await until(lambda: p.playing and p._audio.rolling)
            await asyncio.sleep(2.5)                             # a tone without a pause counts as the room's own noise
            hears("no wait what time is it")
            c.say(words("no wait what time is it")[::3].tobytes())
            await until(lambda: len(d.h.posts) == 2)
            # She comes to it only now.
            assert (await ask(d.h, do="resume", at=first))["error"] == "spoke_again" and not p.playing
            await c.tell(type="echo", on=False)
            await until(lambda: d.talk().sound.echoes)
            assert (await ask(d.h, do="resume", at=d.h.at))["error"] == "echo"

    run(go())


def test_she_speaks_and_it_waits_for_her(house, no_fillers, media):  # noqa: F811
    """It was she who interrupted it, so it goes on by itself, where it was."""
    async def go():
        async with Desk(house) as d:
            c = await desk_with(d, media)
            assert (await ask(d.h, do="play", what="long walk"))["ok"]
            talk = d.talk()
            p = talk.player
            await until(lambda: p.playing and p._now > RATE)
            talk.say("x" * 100)
            await until(lambda: talk._speaking)
            at = p._at
            assert not p.playing and "waits until you have spoken" in p.line()
            await asyncio.sleep(0.5)
            x = np.frombuffer(bytes(c.heard[-12000:]), "<i2").astype(float)
            f = np.abs(np.fft.rfft(x * np.hanning(len(x)), 24000))
            assert f[480:560].max() < 0.02 * f[430:451].max()    # only she is heard
            await until(lambda: not talk._speaking)
            done = time.monotonic()
            await until(lambda: p.playing and p._audio.rolling)
            assert 0.4 < time.monotonic() - done < 0.9 and abs(p._from - at) < RATE // 10

    run(go())


def test_on_a_call(house, hears, no_fillers, media):  # noqa: F811
    async def go():
        async with house as h:
            allow(h, media)
            await until(lambda: h.bridge.library is not None)
            h.reply = ""
            line = await h.signal.ring(7, number=ROBIN)
            await h.answered(line)
            assert (await ask(h, do="play", what="rain"))["ok"]
            p = h.bridge.call.player
            await until(lambda: p.playing and p._now > RATE and line.loud)
            hears("what is this")
            line.say(words("what is this"))
            await until(lambda: not p.playing)
            await asyncio.sleep(0.15)
            assert not line.loud                                 # also what was written ahead
            await until(lambda: h.posts)
            await asyncio.sleep(1.5)
            assert not line.loud
            h.signal.end(7, "remote_hangup")
            await h.over()

    run(go())


def test_no_spoilers(house, media, monkeypatch):  # noqa: F811
    """Only what was read out is written down, and each knows it as far as they have come."""
    monkeypatch.setattr(player_module, "STRETCH_S", 2.0)
    monkeypatch.setattr(player_module, "CUT_S", 0.5)

    async def go():
        async with Desk(house) as d:
            await desk_with(d, media)
            assert (await ask(d.h, do="play", what="long walk"))["ok"]
            p = d.talk().player
            await until(lambda: p._now > 5 * RATE)
            p.pause()
            at = p._at / RATE
            await until(lambda: p._said._parts and p._said._parts[-1][2] == pytest.approx(at, abs=0.05))
            got = await ask(d.h, do="text")
            assert got["text"].startswith("[0 s] hello alice") and "is paused" in got["now"]
            assert "hello alice" in p.lately()
            # Somebody else has heard all of it.
            Said(player_module.folder(), p.item.id).add(0, 20, 30, "the butler did it")
            p._said = Said(player_module.folder(), p.item.id)
            assert "butler" not in (await ask(d.h, do="text", what="butler"))["text"] + p.lately()
            p._reached = (0, 31.0)
            assert "butler did it" in (await ask(d.h, do="text", what="butler"))["text"]

    run(go())


def test_somebody_elses_go_on_doesnt_count(house, enrolled, hears, no_fillers, media):  # noqa: F811
    async def go():
        house.reply = ""
        async with Desk(house) as d:
            c = await desk_with(d, media)
            await ask(d.h, do="play", what="long walk")
            p = d.talk().player
            await until(lambda: p.playing and p._now > RATE)
            hears("go on with the book please alice")
            c.say(tone(2.0, KATES)[::3].tobytes())
            await until(lambda: d.h.posts)
            assert not p.playing
            await until(lambda: not d.talk()._turns.hearing)
            c.say(tone(2.0, ROBINS)[::3].tobytes())
            await until(lambda: p.playing)
            assert len(d.h.posts) == 1

    run(go())


def test_off_there_is_nothing(house):  # noqa: F811
    async def go():
        async with Desk(house) as d:
            await d.client()
            assert (await ask(d.h, do="play", what="x"))["error"] == "off"
            assert d.talk().player.line() == "" and not player_module.folder().exists()

    assert all("audio" not in p for p in POLICY["people"])
    run(go())


@pytest.mark.parametrize("client", ["mixed", "own"])
def test_going_through_short_sounds(house, hears, no_fillers, media, client):  # noqa: F811
    async def go():
        house.reply = ""
        async with Desk(house) as d:
            c = await desk_with(d, media, player=client == "own")
            talk = d.talk()
            p = talk.player

            async def heard(what):
                """What the client plays meanwhile: (when, how long, which second) of each sound."""
                c.heard.clear()
                got = await what()
                await until(lambda: p._row is not None and p._row.over.is_set())
                await asyncio.sleep(0.5)
                x = np.abs(np.frombuffer(bytes(c.heard), "<i2").astype(float))
                on = np.flatnonzero(np.convolve(x, np.ones(48) / 48, "same") > 100)
                parts = np.split(on, np.flatnonzero(np.diff(on) > 1200) + 1) if len(on) else []
                raw = np.frombuffer(bytes(c.heard), "<i2")
                return got, [(k[0] / 24000, len(k) / 24000, round(second(raw[k[0]:k[-1]])), np.abs(raw[k[0]:k[-1]]).max()) for k in parts]

            t = time.monotonic()
            got, one = await heard(lambda: ask(d.h, do="play", sounds=["sounds/hm/hm 1.wav"]))
            assert got["ok"] and "hm 1.wav" in got["now"]
            assert len(one) == 1 and one[0][0] < 0.6 and time.monotonic() - t < 2.5
            assert one[0][1] == pytest.approx(0.4, abs=0.02) and one[0][2] == 4      # all of it…
            assert one[0][3] == pytest.approx(0.2 * 32767, rel=0.02)                 # …and as loud as it is

            hears("keep")                                        # at once after it: an answer
            c.say(words("keep")[::3].tobytes())
            await until(lambda: d.h.posts)
            assert d.h.posts[0][0] == "keep" and "hm 1.wav" in d.h.about[0]["audio"]

            async def two():
                asked = asyncio.create_task(ask(d.h, do="play", sounds=["hm 0", "hm 2"], gap_s=0.8))
                await until(lambda: p.alone)
                talk.say("x" * 100)                              # she waits with that
                return await asked

            got, both = await heard(two)
            assert got["ok"] and [k[2] for k in both[:2]] == [0, 8]
            assert both[1][0] - both[0][0] == pytest.approx(0.4 + 0.8, abs=0.12)
            assert all(k[3] == pytest.approx(0.2 * 32767, rel=0.02) for k in both[:2])
            await until(lambda: not talk._busy and not talk._turns.hearing)
            await asyncio.sleep(0.5)

            async def again():
                was = p._row
                hears("again")
                c.say(words("play it")[::3].tobytes())
                await until(lambda: p._row is not was)

            hears("again")
            _, more = await heard(again)
            assert [k[2] for k in more[-2:]] == [0, 8] and len(d.h.posts) == 1       # nobody had to answer that
            assert (await ask(d.h, do="play", sounds=["hm 0", "the long walk"]))["error"] == "not_found"

    run(go())


def test_a_book_keeps_its_place_while_sounds_are_played(house, no_fillers, media):  # noqa: F811
    async def go():
        async with Desk(house) as d:
            await desk_with(d, media)
            await ask(d.h, do="play", what="long walk")
            p = d.talk().player
            await until(lambda: p.playing and p._now > RATE)
            assert (await ask(d.h, do="play", what="hm 2"))["ok"] and not p.playing
            at = p._at
            await until(lambda: p._row.over.is_set())
            assert not p.playing and p._at == at
            assert p.understand("go on", "", False) is None      # that means the next sound
            assert p.understand("go on with the book", "", False) == Wish("resume")
            assert (await ask(d.h, do="resume"))["ok"] and p._from == at

    run(go())


def test_while_she_waits_for_her_name(house, enrolled, hears, monkeypatch, media):  # noqa: F811
    """What is said in the room stops the book and goes nowhere; "Alice, go on" is enough."""
    monkeypatch.setattr(waiting, "after_s", lambda _p: (1.0, ("robin",)))

    async def go():
        async with Desk(house) as d:
            c = await desk_with(d, media)
            talk = d.talk()
            await ask(d.h, do="play", what="long walk")
            p = talk.player
            await until(lambda: p.playing and p._now > RATE and talk.waiting)

            async def they_say(text):
                hears(text)
                c.say(tone(2.4, ROBINS)[::3].tobytes())
                await until(lambda: not c.mic)
                await asyncio.sleep(2.0)

            await they_say("did you lock the garage door tonight")
            assert not p.playing
            await they_say("go on")
            assert not p.playing
            await they_say("Alice go on with the book")
            assert p.playing and talk.waiting and d.h.posts == []

    run(go())


# ── one order for all they hear, and no wait ──


def order(monkeypatch):
    """What is heard, one after the other: her sentences, and the names of the sounds."""
    heard, play, file_play = [], CallAudio.play, CallAudio.file_play
    first = Call._first_sound

    def sentence(self, sp):
        if not sp.begun:
            heard.extend([sp.text.strip()] if sp.kind != "greeting" else [])
        first(self, sp)

    async def file(self, tape, at):
        heard.append(Path(tape.path).name)
        return await file_play(self, tape, at)

    monkeypatch.setattr(Call, "_first_sound", sentence)
    monkeypatch.setattr(CallAudio, "file_play", file)
    assert play
    return heard


@pytest.mark.parametrize("wait", [0.0, 0.3])
def test_what_she_says_after_a_sound_is_heard_after_it(house, no_fillers, media, monkeypatch, wait):  # noqa: F811
    """She was still speaking when the sound was asked for, and then said something about it."""
    heard = order(monkeypatch)

    async def go():
        house.reply = ""
        async with Desk(house) as d:
            await desk_with(d, media)
            talk = d.talk()
            talk.say("Before the sound. " + "x" * 300)
            await until(lambda: talk._speaking)
            asked = asyncio.create_task(ask(d.h, do="play", sounds=["hm 1"]))
            await asyncio.sleep(0.8 + wait)                      # the file is read
            early = asked.done()                                  # is it said to be over before it was heard?
            talk.say("After the sound.")
            got = await asked
            await until(lambda: not talk._busy)
            assert [h.split(" x")[0] for h in heard] == ["Before the sound.", "hm 1.wav", "After the sound."]
            assert got["ok"] and "played" in got["now"] and not early

    run(go())


async def say(d, c, hear, text):
    """They say it. Returns when their voice ends."""
    hear(text)
    c.say(words(text)[::3].tobytes())
    return time.monotonic() + 0.32 * len(text.split())


ROWS = [{"announce": "Number one.", "sounds": ["hm 0"]}, {"announce": "Number two.", "sounds": ["hm 1"]},
        {"announce": "Number three.", "sounds": ["hm 2"]}]


def test_next_starts_at_once_and_is_announced(house, hears, no_fillers, media, monkeypatch):  # noqa: F811
    heard = order(monkeypatch)

    async def go():
        house.reply = ""
        async with Desk(house) as d:
            c = await desk_with(d, media)
            p = d.talk().player
            got = await ask(d.h, do="prepare", next_up=ROWS)
            assert got["ok"] and "hm 0.wav, and 2 more" in got["now"]
            await until(lambda: all(r.voice for r in p.next_up))
            await asyncio.sleep(0.5)
            assert heard == [] and not c.loud                    # nothing plays before they say so
            for n, word in enumerate(("go", "next")):
                end = await say(d, c, hears, word)
                await until(lambda: len(heard) == 2 * n + 2)
                assert time.monotonic() - end < 2.5
                assert heard[-2:] == [ROWS[n]["announce"], f"hm {n}.wav"]
                await until(lambda: p._row.over.is_set())
                await asyncio.sleep(0.4)
            assert d.h.posts == [] or all(a.get("quick", {}).get("hold") for a in d.h.about)      # no turn of hers
            await say(d, c, hears, "that one sounds a bit too sharp")
            await until(lambda: len(d.h.posts) == 1)
            assert "played just now: sounds/hm/hm 1.wav" in d.h.about[-1]["audio"] and "Next up" in d.h.about[-1]["audio"]
            await asyncio.sleep(1)
            assert len(heard) == 4                               # that wasn't "next"
            assert (await ask(d.h, do="prepare", next_up=[{"sounds": ["hm 0"]}])) == {"ok": False, "error": "no_announcement", "n": 1}
            assert len(p.next_up) == 1
            await ask(d.h, do="stop")
            assert not p.next_up

    run(go())


def test_the_announcement_and_the_sound_are_one(house, hears, no_fillers, media, monkeypatch):  # noqa: F811
    heard = order(monkeypatch)

    async def go():
        house.reply = ""
        async with Desk(house) as d:
            c = await desk_with(d, media)
            talk = d.talk()
            got = await ask(d.h, do="play", sounds=["hm 2"], announce="The last one.", next_up=ROWS[:1])
            assert "played just now: sounds/hm/hm 2.wav" in got["now"] and len(talk.player.next_up) == 1
            assert heard == ["The last one.", "hm 2.wav"]
            # They speak while it is announced: neither, and she is told so.
            asked = asyncio.create_task(ask(d.h, do="play", sounds=["hm 1"], announce="And now " + "x" * 200))
            await until(lambda: talk._speaking)
            await say(d, c, hears, "wait a moment please what time is it")
            got = await asked
            assert not got["ok"] and got["error"] == "not_heard" and "hm 1.wav" not in heard
            assert "not heard, because they spoke" in got["now"]

    run(go())


@pytest.mark.parametrize("text,she_said,first,wish", [
    ("Go.", "", True, "next"), ("Next one, please.", "", False, "next"), ("Okay, play it.", "", True, "next"), ("Ready.", "", True, "next"),
    ("Yes.", "Ready for the first one?", True, "next"), ("Yes.", "", True, None), ("So.", "Say go when you're ready.", True, "next"),
    ("No.", "Say go when you're ready.", True, "sure"), ("No.", "Say go when you're ready.", False, None), ("No.", "", True, None),
    ("Keep. Next.", "", False, "more"), ("Too robotic, next one.", "", False, "more"), ("I like that and go on", "", False, "more"),
    ("Which one is next?", "", False, None), ("Not the next one", "", False, None), ("What comes next, the bell?", "", False, None),
    ("Keep", "", False, None)])
def test_what_starts_the_next_one(text, she_said, first, wish):
    got = next_one(text, she_said=she_said, first=first)
    assert got == (None if wish is None else Wish("next", more=True) if wish == "more" else Wish(wish))


def test_a_no_that_may_have_been_go(house, hears, no_fillers, media, monkeypatch):  # noqa: F811
    heard = order(monkeypatch)

    async def go():
        house.reply = ""
        async with Desk(house) as d:
            c = await desk_with(d, media)
            await ask(d.h, do="prepare", next_up=ROWS)
            await asyncio.sleep(0.5)                       # a word in the very first moment isn't heard
            d.talk()._saying = "Say go when you're ready."
            await say(d, c, hears, "no")
            await until(lambda: "Go, or no?" in heard)
            await until(lambda: not d.talk()._busy)
            await asyncio.sleep(0.4)
            await say(d, c, hears, "yes")
            await until(lambda: "hm 0.wav" in heard)

    run(go())


@pytest.mark.parametrize("text,do", [("Puzzle.", "pause"), ("Paws", "pause"), ("Pose.", "pause"), ("Stopped.", "pause"), ("Clay.", "resume"),
                                     ("Gone.", "resume"), ("Please.", None), ("Puzzle me", None), ("Puzzle?", None), ("No.", None), ("Hello", None)])
def test_a_short_word_that_was_misheard(text, do):
    assert nearly(text) == (Wish(do) if do else None)
    assert understand("I said go on.", near=True) == understand("No, I said go on", near=True) == Wish("resume")


@pytest.mark.parametrize("word", ["pause", "puzzle"])
def test_pause_is_answered_at_once(house, hears, no_fillers, media, monkeypatch, word):  # noqa: F811
    monkeypatch.setattr(session, "BRIEF_S", 0.0, raising=False)

    async def go():
        async with Desk(house) as d:
            c = await desk_with(d, media)
            talk = d.talk()
            ready = {t: np.full(RATE // 2, 9000 + n, "<i2") for n, t in enumerate(player_module.PAUSED)}
            monkeypatch.setattr(talk._phrases, "sound", ready.get)
            said, aside = [], talk._audio.aside

            async def noted(pcm):
                said.append(time.monotonic())
                await aside(pcm)

            monkeypatch.setattr(talk._audio, "aside", noted)
            await ask(d.h, do="play", what="long walk")
            p = talk.player
            await until(lambda: p.playing and p._now > 3 * RATE)
            end = await say(d, c, hears, word)
            await until(lambda: said)
            assert said[0] - end < 0.8 and not p.playing
            await asyncio.sleep(1.5)
            assert len(said) == 1 and d.h.posts == [] and not p.playing      # once, and nobody else answers
            await say(d, c, hears, "go on")
            await until(lambda: p.playing and p._audio.rolling)
            assert len(said) == 1                                # the book is the answer
            await asyncio.sleep(2)
            await say(d, c, hears, "did you lock the garage door")
            await until(lambda: d.h.posts)
            assert len(said) == 1 and not p.playing              # nor is anything said to that

    run(go())


@pytest.mark.parametrize("hers", ["made", "being said"])
def test_go_on_right_after_it_stopped(house, hears, no_fillers, media, hers):  # noqa: F811
    """Stopped within its first second, an answer of hers in between, and then "go on"."""
    async def go():
        house.reply = ""
        async with Desk(house) as d:
            c = await desk_with(d, media)
            talk = d.talk()
            p = talk.player
            await ask(d.h, do="play", what="long walk")
            await until(lambda: p.playing and p._audio.rolling)
            await say(d, c, hears, "that is loud")
            await until(lambda: not p.playing)
            assert p._at < 1.5 * RATE
            await until(lambda: d.h.posts)
            if hers == "made":
                talk._turns.can_speak = False
            await d.h.speaks("This is what I think about that. " + "x" * 300)
            await until(lambda: talk._answering and (hers == "made" or talk._speaking))
            await say(d, c, hears, "go on")
            await until(lambda: p.playing and p._audio.rolling)
            assert len(d.h.posts) == 1

    run(go())


@pytest.mark.parametrize("what", ["answers", "interrupts"])
def test_if_they_say_something_it_stays_paused(house, hears, no_fillers, media, what):  # noqa: F811
    async def go():
        house.reply = ""
        async with Desk(house) as d:
            c = await desk_with(d, media)
            talk = d.talk()
            p = talk.player
            await ask(d.h, do="play", what="long walk")
            await until(lambda: p.playing and p._now > RATE)
            talk.say("x" * (60 if what == "answers" else 300))
            await until(lambda: talk._speaking)
            if what == "answers":
                await until(lambda: not talk._speaking)
            await say(d, c, hears, "yes tell him i am coming")
            await until(lambda: d.h.posts)
            await until(lambda: not talk._busy)
            await asyncio.sleep(1.5)
            assert not p.playing and p._held is None

    run(go())


# ── what isn't speech ──


async def listening_to(d, m):
    c = await desk_with(d, m)
    p = d.talk().player
    await ask(d.h, do="play", what="long walk")
    await until(lambda: p.playing and p._now > RATE)
    return c, p


def stops(caplog):
    return [json.loads(r.getMessage().partition("stopped ")[2]) for r in caplog.records if r.getMessage().startswith("playing: stopped")]


@pytest.mark.parametrize("heard", ["", "yeah"])                # nothing, or what a cough is often taken for
def test_a_noise_does_not_stop_it(house, hears, no_fillers, media, monkeypatch, caplog, heard):  # noqa: F811
    caplog.set_level("INFO")
    if not heard:
        monkeypatch.setattr(voice._ENGINES["stt"], "words_of", lambda _x: ("", []))

    async def go():
        async with Desk(house) as d:
            c, p = await listening_to(d, media)
            hears(heard)
            c.say(tone(0.6)[::3].tobytes())
            at = p._now
            await until(lambda: d.talk()._ear.lately)            # it was taken for a voice
            await asyncio.sleep(3)
            assert p.playing and p._now - at > 2.8 * RATE and d.h.posts == [] and stops(caplog) == []
            assert any("goes on over a sound" in r.getMessage() for r in caplog.records)

    run(go())


@pytest.mark.parametrize("client", ["mixed", "own"])
def test_a_stop_for_nothing_ends_by_itself(house, hears, no_fillers, media, monkeypatch, caplog, client):  # noqa: F811
    """A voice that lasts stops it before a word is known. There is none, so it goes on, a little before. The next
    minute that takes a word."""
    caplog.set_level("INFO")
    monkeypatch.setattr(voice._ENGINES["stt"], "words_of", lambda _x: ("", []))

    async def go():
        async with Desk(house) as d:
            c = await desk_with(d, media, player=client == "own")
            if client == "own":
                FilePlayer(c)
            p = d.talk().player
            await ask(d.h, do="play", what="long walk")
            await until(lambda: p.playing and p._now > 3 * RATE)
            hears("")
            c.say(tone(1.5)[::3].tobytes())
            await until(lambda: not p.playing)
            at, t = p._at, time.monotonic()
            assert "goes on by itself" in p.line()
            await until(lambda: p.playing and p._audio.rolling)
            assert 1.9 < time.monotonic() - t < 2.8 and p._from == pytest.approx(at - 1.5 * RATE, abs=RATE * 0.3)
            [why] = stops(caplog)
            assert why["by"] == "voice" and why["level_db"] > -20 and why["voice_ms"] > 700
            c.say(tone(1.5)[::3].tobytes())
            await asyncio.sleep(2)
            assert p.playing and len(stops(caplog)) == 1 and d.h.posts == []

    run(go())


@pytest.mark.parametrize("said,goes_on", [("over there", True), ("stop that", False)])
def test_words_that_turn_out_to_be_none(house, hears, no_fillers, media, monkeypatch, caplog, said, goes_on):  # noqa: F811
    """The final pass finds nothing in it. But "stop" was heard twice, and that is enough."""
    caplog.set_level("INFO")

    async def nothing(*_a):
        return {"text": "", "noise": True}

    monkeypatch.setattr(voice, "transcribe_file", nothing)

    async def go():
        async with Desk(house) as d:
            c, p = await listening_to(d, media)
            hears(said)
            c.say(words(said)[::3].tobytes())
            await until(lambda: not p.playing)
            assert stops(caplog)[0]["by"] == "words" and said not in caplog.text
            if goes_on:
                await until(lambda: p.playing and p._audio.rolling, 6)
            else:
                await asyncio.sleep(4)
                assert not p.playing and p._held is None
            assert d.h.posts == []

    run(go())


@pytest.mark.parametrize("by", ["him", "alice"])
def test_a_cough_does_not_take_go_on_back(house, hears, no_fillers, media, by):  # noqa: F811
    async def go():
        house.reply = ""
        async with Desk(house) as d:
            c, p = await listening_to(d, media)
            talk = d.talk()
            await say(d, c, hears, "who was that man")
            await until(lambda: d.h.posts and not p.playing)
            await until(lambda: d.h.at in talk._ours and not talk._turns.hearing)
            if by == "him":
                await say(d, c, hears, "no i said nothing keep playing it")
                await until(lambda: p.playing)
                hears("yeah")
                c.say(tone(0.5)[::3].tobytes())
            else:
                hears("yeah")
                c.say(tone(0.5)[::3].tobytes())
                await until(lambda: talk._ear.talking)
                assert (await ask(d.h, do="resume", at=d.h.at))["ok"]
            await until(lambda: p.playing and p._audio.rolling)
            await asyncio.sleep(2)
            assert p.playing and len(d.h.posts) == 1

    run(go())


@pytest.mark.parametrize("echo", [True, False])
def test_what_the_book_says_does_not_stop_it(house, hears, no_fillers, media, monkeypatch, echo):  # noqa: F811
    monkeypatch.setattr(Echo, "is_all", property(lambda _self: echo))

    async def go():
        async with Desk(house) as d:
            c, p = await listening_to(d, media)
            hears("the road went on")
            c.say(words("the road went on")[::3].tobytes())
            await until(lambda: d.talk()._ear.lately)
            await asyncio.sleep(1.2)
            assert p.playing == echo

    run(go())


def test_an_echo_is_known_by_its_sound():
    rng = np.random.default_rng(3)

    def voice_like(secs):                                        # noise in syllables
        n = int(secs * RATE)
        x = np.fft.irfft(np.fft.rfft(rng.normal(size=n)) * (np.fft.rfftfreq(n, 1 / RATE) < 4000), n)
        loud = np.repeat(rng.uniform(0, 1, n // 7200 + 1) ** 2, 7200)[:n]
        return x / x.std() * loud * 4000

    def heard(back, book, secs):
        e = Echo()
        for i in range(0, int(secs * RATE) - 683, 683):
            e.hear(back[i:i + 683].astype("<i2"), book[i:i + 683].astype("<i2"))
        return e.is_all

    book, him, late = voice_like(4), voice_like(4), int(0.3 * RATE)
    back = np.concatenate([np.zeros(late), book[:-late]]) / 5 + rng.normal(0, 10, len(book))
    assert heard(back, book, 4) and heard(back, book, 1.5) and heard(back, book, 1.0) is None
    assert [heard(x, book, 4) for x in (him, him + back, book * 0)] == [False] * 3


@pytest.mark.parametrize("text", [
    "No, keep going.", "No. I didn't say anything. Go on.", "Did you stop? Keep playing.", "Why did you stop? Go on with the book.",
    "That was just a noise, keep reading.", "It was the dog. Continue, please.", "Don't stop.", "Turn it back on.", "Press play.",
    "Yeah, go ahead and keep reading.", "Could you start it back up?", "I wasn't talking to you. Keep playing.",
    "That was the dog, though. Carry on.", "I said nothing, though, so continue."])
def test_go_on_after_a_stop_nobody_wanted(text):
    assert understand(text, near=True) == Wish("resume")


@pytest.mark.parametrize("text", ["Did you stop?", "Why did you stop?", "I didn't say anything.", "That was the dog.", "Though I'd rather talk.", "I don't want to go on.",
                                  "Turn the lights back on", "Start the car again", "Don't stop at the store", "Turn off the light again"])
def test_that_alone_is_no_go_on(text):
    assert understand(text, near=True) is None


# ── with the quick one in front ──


def both(h, media, *says):
    d = Duo(h, *says)
    d.settings = {"audio": {"for": ["sam"], **folders(media)}}
    return d


async def plays(d, at="", **req):
    got, _ = await d.h.request(**{"op": "audio", "person": "sam", "live": True, "at": at, "do": "play", **req})
    return got


def test_her_sentences_and_sounds_in_the_order_she_asked_for_them(house, media, monkeypatch):  # noqa: F811
    heard = order(monkeypatch)

    async def go():
        async with both(house, media, "Okay.") as d:
            await d.says_("let me hear the first one")
            _, a = await d.big("<say>This is clip one.</say>", end=False)
            asked = asyncio.create_task(plays(d, a.at, sounds=["hm 1"]))
            await until(lambda: d.call.player._rows)
            assert not asked.done()
            await a.on_text("<say>That was clip one.</say>")
            got = await asked
            assert "played just now" in got["now"]
            d.daemon.answered(a, "sam")
            await d.quiet()
            assert heard[-4:] == ["Okay.", "This is clip one.", "hm 1.wav", "That was clip one."]

    run(go())


def test_what_was_promised_is_done_when_it_plays(house, media, monkeypatch, caplog):  # noqa: F811
    heard = order(monkeypatch)
    caplog.set_level("INFO")

    async def go():
        async with both(house, media, "ASK: One moment.", "ASK: One moment.", "ASK: One moment.") as d:
            await d.says_("put my story on again")
            _, a = await d.big("-", end=False)
            assert d.call.duo.owed
            assert (await plays(d, a.at, what="long walk"))["ok"] and not d.call.duo.owed and not d.call._owed
            d.daemon.answered(a, "sam")
            await until(lambda: d.call.player._now > RATE)
            assert pair.NOTHING not in heard and d.call.player.playing
            # Nothing was done: then they have to hear that, but not over the book.
            await d.says_("and the other thing")
            await until(lambda: d.call.duo.owed)
            d.call.player.pause()
            await d.big("-")
            await until(lambda: pair.NOTHING in heard)

    run(go())


def test_what_can_wait_waits_for_a_pause(house, media, monkeypatch):  # noqa: F811
    heard = order(monkeypatch)

    async def go():
        async with both(house, media, "Sure.", "Hm.", "Hm.") as d:
            await d.says_("play the long walk and look after the shed")
            _, a = await d.big("-", end=False)
            await plays(d, a.at, what="long walk")
            p = d.call.player
            await until(lambda: p._now > RATE)
            await a.on_text("<say>The shed is locked.</say>")
            await asyncio.sleep(1.5)
            assert p.playing and "The shed is locked." not in heard
            await a.on_text("<say now>Somebody is at the door.</say>")
            await until(lambda: "Somebody is at the door." in heard)
            assert not p.playing
            await until(lambda: p.playing and p._audio.rolling)      # …and it goes on
            assert "The shed is locked." not in heard
            d.daemon.answered(a, "sam")
            p.pause()
            await until(lambda: "The shed is locked." in heard)
            # The same, too late: only in the chat.
            await d.says_("go on with the book")
            await until(lambda: p.playing and p._audio.rolling)
            monkeypatch.setattr(duo_module, "OLD_S", 0.5)
            await d.says_("go on with the book")
            await until(lambda: p.playing and p._audio.rolling)
            d.call.duo._later.append(late := duo_module.Say("Old news.", "x", set()))
            await asyncio.sleep(1)
            p.pause()
            await until(lambda: late.done.done())
            assert late.done.result()["why"] == "late" and "Old news." not in heard

    run(go())


def test_what_they_think_of_a_sound_and_the_next_one(house, media, monkeypatch):  # noqa: F811
    """"Keep. Next.": it plays at once, the quick one says nothing, and the big one hears of it."""
    heard = order(monkeypatch)

    async def go():
        async with both(house, media, "Okay.") as d:
            assert (await plays(d, sounds=["hm 0"], announce="Number one.", next_up=ROWS[1:]))["ok"]
            await d.says_("Keep. Next.")
            await until(lambda: "hm 1.wav" in heard)
            doc, a = await d.big("-")
            assert "played just now: sounds/hm/hm 0.wav" in doc and "don't play it: sounds/hm/hm 1.wav" in doc
            assert d.asked == [] and heard[-4:] == ["Number one.", "hm 0.wav", "Number two.", "hm 1.wav"]
            await d.quiet()
            assert pair.NOTHING not in heard

    run(go())


@pytest.mark.parametrize("text,plays,out", [
    ("Here it comes.", True, quick.MOMENT), ("Okay, here's the next one.", True, quick.MOMENT), ("Playing it now.", True, quick.MOMENT),
    ("Here comes number four.", True, quick.MOMENT), ("One moment.", True, "One moment."), ("Okay.", True, "Okay."),
    ("Is it playing now?", True, "Is it playing now?"), ("Here comes the rain.", False, "Here comes the rain.")])
def test_the_quick_one_never_says_that_something_plays(text, plays, out):
    got = quick.check(quick.Sentence(text), known=[], busy=False, plays=plays)
    assert got.text == out and ("ASK" in got.marks) == (out == quick.MOMENT)
    assert ("Sounds, music and books can be played" in quick.prompt(quick.Known("Sam", plays=plays))) == plays
