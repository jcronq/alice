"""Whose voice it is on a call, judged over the call (calls/voices.py), and learning a
voice on the phone (calls/learn.py). Voices here are made-up vectors: how alike two of
them are is exactly what a test says."""
from __future__ import annotations

import asyncio
import json
import math

import pytest

np = pytest.importorskip("numpy")

from tests.test_alice_console_calls import (  # noqa: E402,F401
    KATES, ROBIN, ROBINS, enrolled, house, run, speaker, tone, until, voice)
from backend import diarize  # noqa: E402
from backend.calls import learn, voices  # noqa: E402
from backend.calls.answer import Speech  # noqa: E402

DIM = 40


class Sounds:
    """Everybody has a voiceprint (an axis), and on this phone sounds like it by ``by``.
    What is left is the same in all they say (``their``), and new in every sentence."""

    def __init__(self) -> None:
        self.made, self.n, self.split = [], 10, []

    def say(self, who: int, by: float, secs: float, own: float = 0.85):
        """A sentence, ``own``: how like their other sentences on this phone."""
        away = math.sqrt(max(0.0, own - by * by))
        e = np.zeros(DIM)
        e[who], e[5 + who] = by, away
        self.n += 1
        e[self.n] = math.sqrt(max(0.0, 1 - e @ e))
        self.made.append(e.astype("float32"))
        return np.full(int(secs * 16000), len(self.made), "float32"), secs

    def embed(self, x):
        return speaker._unit(np.mean([self.made[int(i) - 1] for i in x[:: max(1, len(x) // 50)] if i], axis=0))

    def segments(self, _x):
        return self.split


@pytest.fixture
def sounds(monkeypatch, tmp_path):
    s = Sounds()
    monkeypatch.setattr(voice, "VOICE_BACKEND", "fake")
    monkeypatch.setattr(speaker, "SPEAKERS_FILE", tmp_path / "speakers.json")
    monkeypatch.setattr(speaker, "SCORES_LOG", tmp_path / "scores.jsonl")
    monkeypatch.setattr(speaker, "_EMB", {"e": s})
    monkeypatch.setattr(speaker, "_tokens", {})
    monkeypatch.setattr(diarize, "_D", {"d": s})
    for i, name in enumerate(("robin", "kate")):
        speaker.save_speaker(name, np.eye(DIM)[i], 5, 1.0)
    return s


ROBIN_, KATE_, GUEST = 0, 1, 2


def verdicts(v, *said):
    return [v.judge(*x)["speaker"] for x in said]


def test_what_somebody_says_adds_up(sounds):
    """None of these sentences would do by itself."""
    v = voices.Voices("robin", "Robin")
    got = verdicts(v, *(sounds.say(ROBIN_, by, 2.0, own=0.6) for by in (0.65, 0.5, 0.6, 0.65, 0.6, 0.6)))
    assert got[0] == "probably:robin" and got[-1] == "robin" and "unknown" not in got


def test_a_short_sentence_keeps_the_name_of_a_voice_it_is_like(sounds):
    v = voices.Voices("robin", "Robin")
    assert verdicts(v, sounds.say(ROBIN_, 0.7, 6)) == ["robin"]
    assert verdicts(v, sounds.say(ROBIN_, 0.35, 0.8), sounds.say(ROBIN_, 0.35, 1.2)) == ["robin", "robin"]
    assert verdicts(v, sounds.say(GUEST, 0.35, 0.8), sounds.say(GUEST, 0.35, 1.2)) == ["short", "short"]
    assert verdicts(v, sounds.say(ROBIN_, 0.9, 0.4)) == ["short"]       # too little of anything


def test_who_takes_the_phone_gets_no_name_from_who_had_it(sounds):
    v = voices.Voices("robin", "Robin")
    assert verdicts(v, sounds.say(ROBIN_, 0.7, 5), sounds.say(ROBIN_, 0.7, 5))[-1] == "robin"
    got = verdicts(v, *(sounds.say(GUEST, 0.0, 2) for _ in range(3)))
    assert got == ["short", "unknown", "unknown"]              # at once somebody else, soon nobody she knows
    assert verdicts(v, sounds.say(KATE_, 0.7, 2), sounds.say(ROBIN_, 0.5, 2)) == ["kate", "robin"]


def test_a_voice_that_is_nearly_the_same_is_only_probably(sounds):
    v = voices.Voices("robin", "Robin")
    verdicts(v, sounds.say(ROBIN_, 0.75, 5), sounds.say(ROBIN_, 0.75, 5))
    known = v._voices[1].print
    e = 0.43 * known + math.sqrt(1 - 0.43 ** 2) * np.eye(DIM)[DIM - 1]
    sounds.made.append(e.astype("float32"))
    assert verdicts(v, (np.full(32000, len(sounds.made), "float32"), 2.0)) == ["probably:robin"]
    assert v._voices[1].speech_s == 10                         # and it isn't taken for more of that voice


@pytest.mark.parametrize("secs, by, want", [
    (1.5, 0.1, "short"), (3.0, 0.2, "short"), (5.0, 0.1, "unknown"), (5.0, 0.4, "short"), (12.0, 0.4, "short"),
    (3.0, 0.5, "probably:robin"), (3.0, 0.69, "probably:robin"), (3.0, 0.71, "robin")])
def test_a_voice_nobody_knows_takes_enough_speech_to_say(sounds, secs, by, want):
    assert verdicts(voices.Voices("robin"), sounds.say(ROBIN_, by, secs)) == [want]


def test_two_people_in_one_sentence_are_known_from_before(sounds):
    v = voices.Voices("robin", "Robin")
    verdicts(v, sounds.say(ROBIN_, 0.7, 5))
    (a, _), (b, _) = sounds.say(ROBIN_, 0.35, 2), sounds.say(GUEST, 0.1, 2)
    sounds.split = [(0.0, 2.0, 0), (2.0, 4.0, 1), (1.0, 1.1, 2)]        # the last one is an echo
    out = v.judge(np.concatenate([a, b]), 4.0)
    assert out["speaker"] == "short"                           # until voice.py has written the lines
    words = [("hello", 0.5, 0.9), ("there", 1.2, 1.6), ("hi", 2.5, 3.0)]
    assert voice._split_turns(out, words, "hello there hi") == "Robin: hello there\nSomebody: hi"


def test_a_long_sentence_is_only_looked_at_in_part(sounds, monkeypatch):
    lengths = []
    embed = sounds.embed
    monkeypatch.setattr(sounds, "embed", lambda x: (lengths.append(len(x) / 16000), embed(x))[1])
    assert verdicts(voices.Voices("robin"), sounds.say(ROBIN_, 0.7, 25)) == ["robin"]
    assert lengths == [voices.PIECE_S] * 2


def test_the_two_ends_of_a_sentence_are_different_people(sounds):
    """…and the splitting didn't notice."""
    x = np.concatenate([sounds.say(ROBIN_, 0.8, 5)[0], sounds.say(GUEST, 0.0, 5)[0]])
    v = voices.Voices("robin")
    assert v.judge(x, 10.0)["speaker"] == "short" and not v._voices


def message(v, *said, text="and that is that", turn=1):
    tokens = [{"token": speaker.issue_token({**v.judge(*x), "text": text})} for x in said]
    return v.who(tokens, text, turn).get("speaker")


def test_a_message_of_two_people_has_nobodys_name(sounds):
    v = voices.Voices("robin", "Robin")
    assert message(v, sounds.say(ROBIN_, 0.6, 3), sounds.say(ROBIN_, 0.78, 3), sounds.say(ROBIN_, 0.78, 3)) == "robin"
    assert message(v, sounds.say(ROBIN_, 0.7, 3), sounds.say(GUEST, 0.1, 2)) is None
    assert message(v, sounds.say(ROBIN_, 0.7, 3), sounds.say(GUEST, 0.1, 5)) == "unknown"
    assert message(v, sounds.say(ROBIN_, 0.7, 3), sounds.say(KATE_, 0.7, 3)) == "unknown"


def test_nothing_is_left_of_the_voices(sounds, tmp_path):
    before = speaker.SPEAKERS_FILE.read_bytes()
    v = voices.Voices("robin")
    message(v, sounds.say(GUEST, 0.0, 5), sounds.say(ROBIN_, 0.7, 5))
    assert len(v._voices) == 2
    v.forget()
    assert not v._voices
    v.judge(*sounds.say(ROBIN_, 0.7, 5))                       # one that was still being worked on
    assert not v._voices
    assert speaker.SPEAKERS_FILE.read_bytes() == before
    assert {p.name for p in tmp_path.iterdir()} == {"speakers.json", "scores.jsonl"}
    for line in speaker.SCORES_LOG.read_text().splitlines():   # numbers about it, not the voice
        assert set(json.loads(line)) <= {"ts", "kind", "phone", "decision", "speech_s", "scores", "alike", "voice_s", "ms"}


# -- learning -------------------------------------------------------------------


class Phone:
    """What she says aloud; ``cut``: they talk over it before a word is heard."""

    def __init__(self) -> None:
        self.said: list[Speech] = []

    def __call__(self, text):
        self.said.append(Speech(text))
        return self.said[-1]

    def hear(self):
        self.said[-1].begun = self.said[-1].made = True

    @property
    def texts(self):
        return [s.text for s in self.said]


def asks(v, sounds, who=ROBIN_, by=0.6, text="Alice, please learn my voice."):
    message(v, sounds.say(who, by, 2.5), text=text)
    return v.learn(1)


def begun(v):
    aloud = Phone()
    v.mind(aloud)
    assert aloud.texts == [learn.BEGINS]
    aloud.hear()
    v.mind(aloud)
    return aloud


def test_a_voice_is_learned_from_what_is_said_next(sounds):
    before = speaker.load_store()["speakers"]
    v = voices.Voices("robin", "Robin")
    assert asks(v, sounds) == {"ok": True, "state": "begins"}
    v.judge(*sounds.say(ROBIN_, 0.6, 9))                       # they haven't heard yet that it begins
    assert v.learn(1) == {"ok": True, "state": "listening", "heard_s": 0}
    aloud = begun(v)
    for _ in range(3):
        v.judge(*sounds.say(ROBIN_, 0.6, 6))
        v.judge(*sounds.say(GUEST, 0.1, 6))                    # somebody else in the room
    assert not speaker.phone_prints() and v.learn(1)["heard_s"] == 18
    v.judge(*sounds.say(ROBIN_, 0.6, 6))
    v.mind(aloud)
    assert aloud.texts[1:] == [learn.LEARNED]
    p = speaker.phone_prints()["robin"]
    assert p["clips"] == 4 and abs(p["embedding"][5 + GUEST]) < 0.01
    assert speaker.load_store()["speakers"] == before          # the console's is as it was
    aloud.hear()
    v.forget()
    assert speaker.phone_prints()
    # The next call: a sentence that was only probably Robin's is.
    assert verdicts(voices.Voices("robin"), sounds.say(ROBIN_, 0.55, 2)) == ["robin"]
    # The browser doesn't use it.
    assert speaker.identify(sounds.say(ROBIN_, 0.45, 5)[0], 5)["speaker"] == "unknown"


@pytest.mark.parametrize("how, error", [
    (dict(text="Learn."), "unclear"), (dict(text="uh huh yeah"), "unclear"), (dict(who=KATE_, by=0.8), "not_them"),
    (dict(text="learn my boys"), "unclear")])
def test_what_doesnt_start_it(sounds, how, error):
    v = voices.Voices("robin", "Robin")
    assert asks(v, sounds, **how) == {"ok": False, "error": error}
    aloud = Phone()
    v.mind(aloud)
    assert not aloud.said


def test_only_the_person_whose_phone_it_is(sounds):
    v = voices.Voices("robin", "Robin")
    verdicts(v, sounds.say(GUEST, 0.0, 5))
    assert asks(v, sounds, who=GUEST, by=0.0)["error"] == "not_them"
    assert asks(voices.Voices("sam", "Sam"), sounds)["error"] == "not_enrolled"
    assert voices.Voices("robin").learn(7)["error"] == "unclear"      # asked in no message of this call


def test_a_voice_that_turns_out_to_be_somebody_elses_isnt_kept(sounds):
    v = voices.Voices("robin", "Robin")
    assert asks(v, sounds, who=GUEST, by=0.45)["ok"]           # may be Robin, for all she knows
    aloud = begun(v)
    e = np.eye(DIM)[GUEST] * 0.93 + np.eye(DIM)[ROBIN_] * 0.36
    v._voices[1].sum = e
    for _ in range(4):
        sounds.made.append(e.astype("float32"))
        v.judge(np.full(6 * 16000, len(sounds.made), "float32"), 6.0)
    v.mind(aloud)
    assert aloud.texts[-1] == learn.NOT_SURE and not speaker.phone_prints()


def test_it_is_said_again_if_they_talk_over_it_and_undone_if_nobody_heard(sounds, monkeypatch):
    speaker.save_phone("robin", np.eye(DIM)[ROBIN_], 9, 9.0)   # from another time

    def lesson():
        v = voices.Voices("robin", "Robin")
        assert asks(v, sounds)["ok"]
        aloud = begun(v)
        for _ in range(4):
            v.judge(*sounds.say(ROBIN_, 0.6, 6))
        v.mind(aloud)
        assert speaker.phone_prints()["robin"]["clips"] == 4
        return v, aloud

    v, aloud = lesson()
    aloud.said[-1].dropped = True
    v.mind(aloud)
    assert aloud.texts[1:] == [learn.LEARNED] * 2
    v.forget()                                                 # they hung up
    assert speaker.phone_prints()["robin"]["clips"] == 9


def test_it_stops_when_asked_or_when_there_is_too_little(sounds, monkeypatch):
    v = voices.Voices("robin", "Robin")
    assert v.learn(1, stop=True)["ok"] is False
    assert asks(v, sounds)["ok"]
    begun(v)
    assert v.learn(1, stop=True) == {"ok": True, "state": "stopped"}
    verdicts(v, *(sounds.say(ROBIN_, 0.6, 6) for _ in range(5)))
    assert not speaker.phone_prints()
    assert asks(v, sounds)["ok"]
    aloud = begun(v)
    monkeypatch.setattr(learn, "GIVE_UP_S", 0.0)
    v.mind(aloud)
    assert aloud.texts[-1] == learn.TOO_LITTLE and not speaker.phone_prints()


def test_deleting_it_in_the_console(sounds):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(speaker.router)
    speaker.save_phone("robin", np.eye(DIM)[ROBIN_], 4, 22.0)
    with TestClient(app) as c:
        rows = {r["name"]: r for r in c.get("/api/voice/speakers").json()["speakers"]}
        assert rows["robin"]["phone"]["speech_s"] == 22.0 and "phone" not in rows["kate"]
        assert "embedding" not in json.dumps(rows)
        assert c.delete("/api/voice/speakers/robin/phone").status_code == 200
        assert not speaker.phone_prints() and "robin" in speaker.enrolled()
        assert c.delete("/api/voice/speakers/robin/phone").status_code == 404
        speaker.save_phone("robin", np.eye(DIM)[ROBIN_], 4, 22.0)
        assert c.delete("/api/voice/speakers/robin").status_code == 200       # the person: all of it
        assert not speaker.load_store()["phone"]


def test_on_a_call(house, enrolled, monkeypatch):  # noqa: F811
    """Asked for on the phone, begun by her daemon, told aloud, and she can be stopped by nobody else."""
    monkeypatch.setattr(voice.FakeSTT, "transcribe", lambda *_a: "Alice please learn my voice", raising=False)
    monkeypatch.setattr(learn, "ENOUGH_S", 3.0)
    monkeypatch.setattr(learn, "ENOUGH", 2)
    said = []

    async def go():
        async with house as h:
            assert (await h.request(op="learn_voice", at="1"))[0] == {"ok": False, "error": "not_now"}
            line = await h.signal.ring(7, number=ROBIN)
            await h.answered(line)
            call = h.bridge.call
            real = call.say
            monkeypatch.setattr(call, "say", lambda text, *a: (said.append(text), real(text, *a))[1])
            line.say(tone(1.8, ROBINS))
            await until(lambda: h.posts and h.at in call._ours)
            asked = h.at
            assert (await h.request(op="learn_voice", at="never"))[0]["error"] == "not_now"
            assert (await h.request(op="learn_voice", at=asked))[0] == {"ok": True, "state": "begins"}
            await until(lambda: learn.BEGINS in said and call._voices._lesson._began)
            for hz in (KATES, ROBINS, ROBINS):
                n = len(h.posts)
                line.say(tone(2.0, hz))
                await until(lambda n=n: len(h.posts) > n, 20)
                assert bool(speaker.phone_prints()) == (len(h.posts) == 4)
            await until(lambda: learn.LEARNED in said and call._voices._lesson._said.begun, 20)

    run(go())
    assert list(speaker.phone_prints()) == ["robin"]
    assert speaker.phone_prints()["robin"]["clips"] == 2


def test_the_last_words_have_their_name_too(house, enrolled):  # noqa: F811
    """They hang up in the middle of it; the voices are forgotten only after that."""
    async def go():
        async with house as h:
            line = await h.signal.ring(7, number=ROBIN)
            await h.answered(line)
            call = h.bridge.call
            line.say(tone(1.8, ROBINS))
            await until(lambda: len(h.posts) == 1)
            line.say(tone(4.0, KATES))
            await until(lambda: call._ear is not None and call._ear.talking, 10)
            await asyncio.sleep(1.8)
            h.signal.end(7, "remote_hangup")
            await h.over()
            assert not call._voices._voices

    run(go())
    assert [w.get("speaker") for w in house.voices] == ["robin", "kate"]


def test_a_sentence_with_pauses_counts_once(sounds):
    """At each pause it is judged from its beginning again."""
    v = voices.Voices("robin", "Robin")
    x = sounds.say(GUEST, 0.1, 3.5)[0]
    for secs in (1.5, 2.5, 3.5):
        out = v.judge(x[:int(secs * 16000)], secs, sentence=1, heard=int(secs * 16000))
    assert out["speaker"] == "short" and out["voice_s"] == 3.5         # 7.5 s would do for "unknown"
    v.judge(x[:32000], 2.0, sentence=1, heard=32000)                   # an earlier one was slower: too late
    assert [w.speech_s for w in v._voices.values()] == [3.5]
    assert v.judge(*sounds.say(GUEST, 0.1, 1.5), sentence=2, heard=1)["speaker"] == "unknown"


def test_heard_to_the_end_it_was_somebody_else(sounds):
    """What the first half gave to a voice, its name too, is taken back; the rest stays."""
    v = voices.Voices("robin", "Robin")
    v.judge(*sounds.say(ROBIN_, 0.6, 5), sentence=1, heard=1)
    [one] = v._voices.values()
    was = one.sum.copy()
    assert v.judge(*sounds.say(ROBIN_, 0.85, 6), sentence=2, heard=1)["speaker"] == "robin"
    v.judge(*sounds.say(KATE_, 0.8, 2), sentence=3, heard=1)           # the next one has begun
    assert v.judge(*sounds.say(KATE_, 0.8, 6), sentence=2, heard=2)["speaker"] == "kate"
    assert np.allclose(one.sum, was, atol=1e-4) and one.speech_s == pytest.approx(5) and not one.name
    assert sorted(w.speech_s for w in v._voices.values()) == pytest.approx([5, 8])


def test_a_lesson_counts_a_sentence_once(sounds):
    v = voices.Voices("robin", "Robin")
    assert asks(v, sounds)["ok"]
    begun(v)
    for n in range(3):
        for heard, secs in enumerate((2, 4, 6)):
            v.judge(*sounds.say(ROBIN_, 0.6, secs), sentence=n, heard=heard)
    assert v.learn(1)["heard_s"] == 18 and not speaker.phone_prints()
    v.judge(*sounds.say(GUEST, 0.1, 6), sentence=2, heard=9)           # the last of them wasn't only Robin
    assert v.learn(1)["heard_s"] == 12


def test_on_a_call_a_sentence_with_a_pause_is_one(house, enrolled, monkeypatch):  # noqa: F811
    asked = []
    judge = voices.Voices.judge
    monkeypatch.setattr(voices.Voices, "judge", lambda self, x, s, **kw: (asked.append(kw), judge(self, x, s, **kw))[1])

    async def go():
        async with house as h:
            line = await h.signal.ring(7, number=ROBIN)
            await h.answered(line)
            call = h.bridge.call
            line.say(np.concatenate([tone(1.6, ROBINS), np.zeros(int(0.7 * 48000), "<i2"), tone(1.6, ROBINS)]))
            await until(lambda: h.posts, 20)
            [v] = call._voices._voices.values()
            assert v.speech_s < 3.6

    run(go())
    assert len(asked) >= 2 and len({a["sentence"] for a in asked}) == 1
    assert [a["heard"] for a in asked] == sorted(a["heard"] for a in asked)
