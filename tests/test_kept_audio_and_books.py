"""Kept audio (apps/alice-console/backend/kept_audio.py) where it meets waiting for her name and files that
play: what was heard and isn't sorted yet, for each way it can go. Everything said is invented."""
from __future__ import annotations

import asyncio
import stat
import time

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("av")

from tests.test_alice_console_calls import (  # noqa: E402,F401
    ROBIN, ROBINS, SAM, enrolled, hears, house, no_fillers, run, tone, until, voice)
from tests.test_console_conversation import Desk  # noqa: E402
from tests.test_console_kept_audio import (  # noqa: E402,F401
    LATER, console, here, nas, on_the_phone, pcm, records, switch)
from tests.test_conversation_audio import FilePlayer, ask, desk_with, media  # noqa: E402,F401
from tests.test_conversation_waiting import SECRET  # noqa: E402
from backend import clips, kept_audio as kept  # noqa: E402
from backend.calls import keep  # noqa: E402
from backend.conversation import waiting  # noqa: E402

GO_ON = "Alice go on with the book"
SOUND = pcm().astype("float32") / 32768


@pytest.fixture
def stored(nas, monkeypatch):  # noqa: F811
    """Whatever is on its way to a disk, also if it is deleted again."""
    out, real = [], kept.save
    monkeypatch.setattr(kept, "save", lambda *a: (out.append(a[2]["text"]), real(*a))[1])
    write = clips._write_600
    monkeypatch.setattr(clips, "_write_600", lambda p, data: (out.append(p.name), write(p, data))[1])
    return out


def asleep(house, media, nas, monkeypatch, then):  # noqa: F811
    """She waits for her name, a book is paused, and one sentence has been heard: ``then(talk, hear, send)``."""
    monkeypatch.setattr(waiting, "after_s", lambda _p: (0.5, ("robin",)))

    async def go():
        async with Desk(house) as d:
            switch(nas)
            await desk_with(d, media)
            talk = d.talk()
            await ask(d.h, do="play", what="long walk")
            await until(lambda: talk.player.playing and talk.waiting)
            await ask(d.h, do="pause")
            assert talk.waiting and not talk.player.playing

            def hear(sentence, text):
                talk._asleep.add(sentence)
                talk._keep_sound(sentence, SOUND, {"text": text, "speaker": {"speaker": "robin"}}, 0, False)

            async def send(text, *ids, voice="robin"):
                talk._voice = voice
                await talk._do([{"do": "send", "text": text, "turn": 1, "ids": list(ids)}])

            await then(talk, hear, send)
            await until(lambda: not keep._jobs)

    run(go())


# ── "Alice, go on", and the ways out of _only_for_the_player ──

@pytest.mark.parametrize("whose", ["robin", "short", "unknown", "probably:kate"])
def test_the_book_goes_on_and_nothing_is_kept(house, enrolled, media, nas, stored, monkeypatch, whose):  # noqa: F811
    async def then(talk, hear, send):
        hear("s1", SECRET)                                            # a sentence before it that led to nothing
        hear("s2", GO_ON)
        await send(GO_ON, "s1", "s2", voice=whose)
        await until(lambda: talk.player.playing)
        assert talk.waiting and not talk._unsure

    asleep(house, media, nas, monkeypatch, then)
    assert not stored and not house.posts and not kept.BUFFER.exists()


@pytest.mark.parametrize("text,whose", [(SECRET, "robin"), ("go on with the book", "robin"),      # not to her
                                        (GO_ON, "kate"), (GO_ON, "multiple")])                      # not for them to say
def test_not_for_the_player_and_not_for_her(house, enrolled, media, nas, stored, monkeypatch, text, whose):  # noqa: F811
    async def then(talk, hear, send):
        hear("s1", text)
        await send(text, "s1", voice=whose)
        assert talk.waiting and not talk._unsure and not talk.player.playing

    asleep(house, media, nas, monkeypatch, then)
    assert not stored and not house.posts and not kept.BUFFER.exists()


def test_not_for_the_player_but_for_her(house, enrolled, media, nas, stored, monkeypatch):  # noqa: F811
    text = "Alice what is the time"

    async def then(talk, hear, send):
        hear("s1", SECRET)
        hear("s2", text)
        await send(text, "s2")                                        # only the sentences of this message
        assert not talk.waiting and not talk._unsure
        talk._keep_sound("s3", SOUND, {"text": "and tomorrow"}, 0, False)    # she is awake
        await until(lambda: len(records()) == 2)

    asleep(house, media, nas, monkeypatch, then)
    assert sorted(r["text"] for r in records()) == ["Alice what is the time", "and tomorrow"] and SECRET not in stored


@pytest.mark.parametrize("how", ["it dies", "it is cancelled"])
def test_it_breaks_off_in_the_middle(house, enrolled, media, nas, stored, monkeypatch, how):  # noqa: F811
    async def then(talk, hear, send):
        real, asked = talk._turns.ask, asyncio.Event()

        async def broken(t, **kw):
            if t != "unsaid":
                return await real(t, **kw)
            asked.set()
            if how == "it dies":
                raise RuntimeError("the turn driver is gone")
            await asyncio.sleep(60)

        talk._turns.ask = broken
        hear("s1", GO_ON)
        job = asyncio.create_task(send(GO_ON, "s1"))
        await asked.wait()
        assert not talk._unsure
        job.cancel()
        with pytest.raises((RuntimeError, asyncio.CancelledError)):
            await job
        talk._turns.ask = real

    asleep(house, media, nas, monkeypatch, then)
    assert not stored and not kept.BUFFER.exists()


@pytest.mark.parametrize("next_one,kept_for_good", [(SECRET, False), ("Alice what is the time", True)])
def test_the_next_sentence_comes_meanwhile(house, enrolled, media, nas, stored, monkeypatch, next_one, kept_for_good):  # noqa: F811
    """It is judged by itself: it is neither kept with "go on" nor lost with it."""
    async def then(talk, hear, send):
        real = talk._turns.ask

        async def slow(t, **kw):
            if t == "unsaid" and "s2" not in talk._asleep:
                hear("s2", next_one)
            return await real(t, **kw)

        talk._turns.ask = slow
        hear("s1", GO_ON)
        await send(GO_ON, "s1")
        assert list(talk._unsure) == ["s2"] and not stored
        await send(next_one, "s2")

    asleep(house, media, nas, monkeypatch, then)
    assert [r["text"] for r in records()] == ([next_one] if kept_for_good else [])


def test_they_tap_to_wake_her_meanwhile(house, enrolled, media, nas, stored, monkeypatch):  # noqa: F811
    """What was said before the tap, or was being said, isn't hers because of it."""
    async def then(talk, hear, send):
        real = talk._turns.ask

        async def tapped(t, **kw):
            if t == "unsaid":
                hear("s2", SECRET)
                talk.wake()
            return await real(t, **kw)

        talk._turns.ask = tapped
        hear("s1", GO_ON)
        await send(GO_ON, "s1")
        assert not talk.waiting and not talk._unsure
        hear("s3", SECRET)                                            # it began before the tap and is written down only now
        await asyncio.sleep(0.1)
        assert not stored
        talk._keep_sound("s4", SOUND, {"text": "what is the time"}, 0, False)

    asleep(house, media, nas, monkeypatch, then)
    assert [r["text"] for r in records()] == ["what is the time"]


def test_the_conversation_is_over_before(house, enrolled, media, nas, stored, monkeypatch):  # noqa: F811
    async def then(talk, hear, send):
        hear("s1", GO_ON)
        talk.over("bye")
        await send(GO_ON, "s1")
        hear("s2", SECRET)
        assert not talk._unsure and not talk.player.playing

    asleep(house, media, nas, monkeypatch, then)
    assert not stored and not house.posts and not kept.BUFFER.exists()


# ── the microphone hears what plays ──

@pytest.mark.parametrize("client", ["mixed", "own"])
def test_a_stretch_with_only_the_book_isnt_kept(house, hears, no_fillers, media, nas, client):  # noqa: F811
    async def go():
        async with Desk(house) as d:
            switch(nas)
            c = await desk_with(d, media, player=client == "own")
            t = FilePlayer(c) if client == "own" else None
            p = d.talk().player
            await ask(d.h, do="play", what="long walk")
            await until(lambda: p.playing and p._now > 2 * 48000)
            hears("he walked into the garden")
            c.say(tone(0.45)[::3].tobytes())                          # the reader, back from the loudspeaker until it stops
            await until(lambda: not p.playing)
            await until(lambda: d.h.posts)                            # as before, she takes it for him
            await until(lambda: not d.talk()._busy and not d.talk()._finals and not keep._jobs)
            await asyncio.sleep(0.5)
            assert not records()
            await ask(d.h, do="resume", at=d.h.at)
            await until(lambda: p.playing and d.talk().sound.rolling)
            await asyncio.sleep(1)
            hears("who was that man")
            c.say(tone(2.0)[::3].tobytes())                           # he speaks while it plays, and goes on
            await until(lambda: records(), 20)
            assert t is None or t.did

    run(go())
    [rec] = records()
    assert rec["text"] == "who was that man" and rec["secs"] > 1.9    # from his first word on


def test_which_stretch_is_only_the_file(house):  # noqa: F811
    quiet, loud = np.zeros(16000, "float32"), SOUND[:16000]
    x = np.concatenate([loud, quiet, loud])
    assert not keep._only_the_file(x, 0)                              # nothing was playing
    assert not keep._only_the_file(x, 16000)
    assert keep._only_the_file(x[:32000], 16000) and keep._only_the_file(x, 10 ** 7)
    assert not keep._only_the_file(x[:32000], 8000)                   # he spoke on when it was silent


# ── what of a call lies beside its sound ──

@pytest.mark.parametrize("number,whose", [(ROBIN, ["rob"]), (SAM, [])])
def test_the_owner_has_another_name_on_calls(nas, house, enrolled, monkeypatch, number, whose):  # noqa: F811
    """He signs in as "rob", and the settings name that. On calls he is "robin"; Sam's calls stay out of it."""
    voice.SETTINGS_FILE.with_name("auth.json").write_text('{"username": "rob"}')
    monkeypatch.delenv("ALICE_CONSOLE_PRINCIPALS", raising=False)
    switch(nas, people=("rob",))

    async def go():
        async with house as h:
            await on_the_phone(h, number, tone(1.8, ROBINS))

    run(go())
    assert [r["person"] for r in records()] == whose
    assert kept.owner("robin") == "rob"
    switch(nas, people=("kate",))
    assert kept.owner("robin") == "robin" and not kept.on_for("robin")


def test_only_ones_own_list_leads_to_the_words_of_a_call(nas, house, console, enrolled, hears):  # noqa: F811
    """A call may be private. Its words and its sound are for whose call it was, and nothing learns from them."""
    hears(SECRET)

    async def go():
        async with house as h:
            await on_the_phone(h, ROBIN, tone(1.8, ROBINS))

    run(go())
    [rec] = records()
    n = 1 + len(records(by="alice"))
    assert rec["text"] == SECRET and rec["mode"] in kept.SPOKEN and "clip_id" not in str(house.about)
    for root in (kept.BUFFER, nas):
        if root == nas:
            assert kept.sweep(time.time() + LATER) == n
        files = [p for p in root.glob("robin/*/*")]
        assert len(files) == 2 * n and all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in files)
        assert stat.S_IMODE(files[0].parent.stat().st_mode) == 0o700
        for who in ("robin", "kate"):
            console.person = who
            for path in ("/api/voice/clips", "/api/voice/clusters", "/api/voice/status", f"/api/voice/clips/{rec['id']}",
                         f"/api/voice/clips/{rec['id']}/speaker", f"/api/voice/clips/{rec['id']}/outcome"):
                r = console.get(path)
                assert "birthday" not in r.text and rec["id"] not in r.text
            r = console.post(f"/api/voice/clips/{rec['id']}/speaker", json={"display": "Robin"})
            assert r.status_code == 404                               # nor is a voiceprint made of it
            mine, sound = console.get("/api/voice/clips/list"), console.get(f"/api/voice/clips/{rec['id']}/audio")
            assert (SECRET in mine.text, rec["id"] in mine.text, sound.status_code) == (
                (True, True, 200) if who == "robin" else (False, False, 404))
