"""What Alice says, kept beside what they say to her (apps/alice-console/backend/kept_audio.py): the
same people and places, the same conversation, and up to where she was cut off."""
from __future__ import annotations

import asyncio

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("ruamel.yaml")

from tests.test_alice_console_calls import (  # noqa: E402,F401
    KATES, ROBIN, ROBINS, SAM, enrolled, hears, house, in_real_time, no_fillers, run, tone, until, voice)
from tests.test_console_conversation import Desk, mic  # noqa: E402
from tests.test_console_kept_audio import (  # noqa: E402,F401
    console, forget, here, nas, on_the_phone, pcm, records, samples, say, sound_of, switch, there, words)
from backend import clips, kept_audio as kept  # noqa: E402
from backend.calls import keep  # noqa: E402
from backend.conversation import waiting  # noqa: E402


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(kept, "_talks", {})


def split():
    return records(), records(by="alice")


def speak(c, text="All right.", **body):
    r = c.post("/api/voice/speak", json={"text": text, **body})
    assert r.status_code == 200
    if cid := r.headers.get("x-voice-clip"):
        c.portal.call(settled)
    return cid, r.content


async def settled():
    while voice._keeping:
        await asyncio.sleep(0.01)


# ── the page and the app ──

def test_on_the_page(nas, console, enrolled):  # noqa: F811
    his = say(console)["clip_id"]
    cid, sound = speak(console, mode="conv")
    r = console.post(f"/api/voice/clips/{cid}/outcome", json={"outcome": "cut", "heard_ms": 420})
    assert r.status_code == 200
    [him], [her] = split()
    assert him["id"] == his and her["id"] == cid
    assert her["conversation"] == him["conversation"] != "" and her["ts"] >= him["ts"]
    assert (her["text"], her["person"], her["client"], her["mode"]) == ("All right.", "robin", "web", "conv")
    assert (her["outcome"], her["heard_ms"]) == ("cut", 420)
    assert samples(sound_of(her)) == sound[44:]                       # the very sound the page was given
    assert [(c["id"], c.get("by")) for c in console.get("/api/voice/clips/list").json()["clips"]] in (
        [(cid, "alice"), (his, None)], [(his, None), (cid, "alice")])
    assert console.get(f"/api/voice/clips/{cid}/audio").status_code == 200
    # Nobody's voice is learned from hers.
    assert clips.record(cid) is None and clips.record(his) is not None
    kept.sweep(her["ts"] + 10 ** 7)
    assert not here() and len(there(nas)) == 4


def test_in_the_app(nas, console):  # noqa: F811
    """It says no mode, and only ever speaks in a conversation."""
    del console.headers["origin"]
    assert speak(console)[0] is None                                  # nobody has said anything to her
    say(console, "conversation")
    assert speak(console)[0]
    [him], [her] = split()
    assert her["client"] == "app" and her["conversation"] == him["conversation"]


@pytest.mark.parametrize("mode", ["fireside", "table", "transcript", "unheardof", "", None])
def test_not_among_people(nas, console, mode):  # noqa: F811
    """Neither where the page says that it is one of these, nor after one of them if it says nothing of it."""
    say(console)
    assert speak(console, **({} if mode is None else {"mode": mode}))[0] is None
    if mode:
        say(console, mode)
        assert speak(console, mode="conv")[0] is None and speak(console, mode="ptt")[0] is None
        assert not split()[1]
        say(console)
    assert speak(console, mode="conv")[0]


def test_not_to_somebody_else_and_not_for_them(nas, console, enrolled):  # noqa: F811
    say(console, x=pcm(hz=KATES))                                     # Kate, on Robin's page
    assert speak(console, mode="conv")[0] is None
    console.person = "kate"
    say(console, x=pcm(hz=KATES))
    assert speak(console, mode="conv")[0] is None
    console.person = "robin"
    say(console)
    switch(nas, people=())
    assert speak(console, mode="conv")[0] is None
    assert not split()[1]


def test_after_a_long_pause_it_is_another_conversation(nas, console, monkeypatch):  # noqa: F811
    say(console)
    kept._talks["robin", "web"]["at"] -= kept.PAUSE_S + 1
    assert speak(console, mode="conv")[0] is None
    say(console)
    a, b = split()[0]
    assert a["conversation"] != b["conversation"]


def test_she_speaks_even_if_it_cannot_be_kept(nas, console, monkeypatch):  # noqa: F811
    say(console)
    monkeypatch.setattr(kept, "she_speaks", lambda *_a: 1 / 0)
    assert speak(console, mode="conv")[1][:4] == b"RIFF"


# ── calls and conversations by the engine ──

def test_on_his_call(nas, house, enrolled):  # noqa: F811
    async def go():
        async with house as h:
            await on_the_phone(h, ROBIN, tone(1.8, ROBINS))

    run(go())
    [him], hers = split()
    assert hers and {(r["call"], r["whose"], r["conversation"], r["mode"]) for r in hers} == {
        (him["call"], him["whose"], him["call"], "call")}
    [answer] = [r for r in hers if r["kind"] == "answer" and r["outcome"] == "played"][:1]
    assert "heard" not in answer and answer["ts"] > him["ts"] - 5
    x = np.frombuffer(samples(sound_of(answer)), "<i2")
    assert abs(len(x) / 48000 - answer["secs"]) < 0.01 and np.abs(x).max() > 1000


def test_not_on_calls_with_others(nas, house):  # noqa: F811
    switch(nas, people=("robin", "sam"))

    async def go():
        async with house as h:
            await on_the_phone(h, SAM, tone(1.8, ROBINS))

    run(go())
    assert not here()


def test_where_she_was_cut_off(nas, house, hears, no_fillers, monkeypatch):  # noqa: F811
    async def go():
        async with Desk(house) as d:
            switch(nas)
            c = await d.client()
            c.say(mic(1.6))
            await until(lambda: c.loud)
            sp = d.talk()._now
            await until(lambda: d.talk()._audio.sent > 4000)
            await c.tell(type="stop")
            await until(lambda: any(r["outcome"] == "cut" for r in split()[1]))
            assert sp.dropped

    run(go())
    [cut] = [r for r in split()[1] if r["outcome"] == "cut"]
    x = samples(sound_of(cut))
    assert 0 < len(x) / 2 / 48 == pytest.approx(cut["heard_ms"], abs=1)
    assert len(cut["heard"]) <= len(cut["text"]) and cut["client"] == "app"


def test_not_while_she_waits_for_her_name(nas, house, enrolled, monkeypatch):  # noqa: F811
    monkeypatch.setattr(waiting, "after_s", lambda _p: (0.5, ("robin",)))

    async def go():
        async with Desk(house) as d:
            switch(nas)
            c = await d.client()
            await until(lambda: d.talk().waiting)
            d.talk().say("I'm here.")
            await until(lambda: c.loud)
            await until(lambda: not d.talk()._busy)
            await asyncio.sleep(0.5)
            assert d.talk().waiting and not d.talk()._keep._hers and not keep._jobs

    run(go())
    assert not here()


def test_a_deleted_call_takes_her_side_with_it(nas, house, console, words, enrolled):  # noqa: F811
    async def go():
        async with house as h:
            await on_the_phone(h, ROBIN, tone(1.8, ROBINS))

    in_real_time(go())                                                # it is deleted after that, by the same clock
    [him], hers = split()
    assert hers
    kept.delete_calls("robin", [him["call"]])
    assert not here()


def test_which_sentences_of_hers(nas, house, monkeypatch):  # noqa: F811
    """Not to somebody else, not in a voice lesson, not one that she is still saying."""
    from backend.calls.answer import Speech

    async def go():
        k, x = keep.Keep("robin", own=True, call="call-1", whose="robin"), np.ones(4800, "<i2")
        monkeypatch.setattr(kept, "somebody_else", lambda who, _me: bool(who))
        a, b, c, d = (Speech(t, "answer", made=True, length=4800) for t in "abcd")
        k.hers(a, x, private=True)
        a.done = 4800
        k.mind(a)
        assert a in k._hers                                           # its last piece may still be playing
        k.mind(None)
        k.hers(b, x, skip=True)
        k.sentence(np.zeros(16000, "float32"), {"text": "hm", "speaker": {"speaker": "kate"}}, "robin")
        k.hers(c, x)
        k.sentence(np.zeros(16000, "float32"), {"text": "me again"}, "robin")
        k.hers(d, x[:2400])
        d.part = 2400
        k.close()
        await until(lambda: not keep._jobs)

    run(go())
    a, d = sorted(split()[1], key=lambda r: r["text"])
    assert (a["text"], a["outcome"], a["private"]) == ("a", "played", True)
    assert (d["text"], d["outcome"], d["heard_ms"], d["private"]) == ("d", "cut", 50, False)
