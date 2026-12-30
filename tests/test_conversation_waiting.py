"""Left on: she waits for her name, and what is said meanwhile is nobody's business."""
from __future__ import annotations

import asyncio
import json
import logging

import pytest

pytest.importorskip("numpy")

from tests import simulated_time  # noqa: E402
from tests.test_alice_console_calls import KATES, ROBINS, enrolled, house, run, session, tone, until, voice  # noqa: E402,F401
from tests.test_console_conversation import Desk, greeted  # noqa: E402
from backend import speaker  # noqa: E402
from backend.calls import called  # noqa: E402
from backend.conversation import waiting  # noqa: E402

SECRET = "the present for her birthday is in the shed"


@pytest.mark.parametrize("text,is_meant,only", [
    ("Alice, what's the time?", True, False), ("Hey Ellis can you hear me", True, False), ("Alice?", True, True),
    ("Okay, Alice.", True, True), ("Alice said she'd come.", False, False), ("Alice's shoes are here.", False, False),
    ("I told Alice that.", False, False), ("Is Alice on?", False, False), (SECRET, False, False), ("", False, False),
])
def test_is_she_meant(text, is_meant, only):
    assert (called.meant(text), called.only_called(text)) == (is_meant, only)


def test_it_is_off_unless_named(house):
    for doc, on in ((None, 0), ({}, 0), ({"for": "robin"}, 0), ({"for": ["kate"]}, 0), ({"for": ["robin"]}, 180),
                    ({"for": ["robin"], "after_min": 5}, 300), ({"for": ["robin"], "after_min": "x"}, 0)):
        voice.SETTINGS_FILE.write_text(json.dumps({"waiting": doc} if doc is not None else {}))
        assert waiting.after_s("robin")[0] == on
    assert waiting.after_s("")[0] == 0


def test_waiting_for_her_name(house, enrolled, monkeypatch, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(waiting, "after_s", lambda _p: (1.0, ("robin",)))
    spoken = []
    say = session.Call.say
    monkeypatch.setattr(session.Call, "say", lambda self, t, *a: (spoken.append(t), say(self, t, *a))[1])

    async def go():
        async with Desk(house, "It's three.", quick=True) as d:
            c = await d.client()
            talk = d.talk()
            chat = d.h.log(None)
            await greeted(d, c)
            spoken.clear()
            shown, tell = [], talk.sound.tell
            talk.sound.tell = lambda **m: (shown.append(m) if m["type"] == "heard" else None, tell(**m))
            del c.states[:-1]

            async def they_say(text, secs=3.0, hz=ROBINS):
                monkeypatch.setenv("ALICE_CONSOLE_VOICE_FAKE_TEXT", text)
                c.say(tone(secs, hz)[::3].tobytes())
                await until(lambda: not c.mic)
                await asyncio.sleep(2.0)                             # her turn, if it is one

            await until(lambda: c.states[-1] == "waiting")
            scores = speaker.SCORES_LOG.read_bytes() if speaker.SCORES_LOG.exists() else b""
            await they_say(SECRET)
            await they_say("Alice told me about " + SECRET)          # about her, not to her
            await they_say("Alice what is the time", hz=KATES)       # somebody it isn't on for
            assert d.h.posts == d.asked == spoken == [] and not c.loud and not chat.exists() and talk.waiting
            assert "sound" not in c.first and set(c.states) <= {"listening", "waiting"}
            assert not shown                                          # nor sent to a screen
            await until(lambda: not talk._finals)
            assert [k for k, v in {**vars(talk), **vars(talk.duo), **vars(talk._voices)}.items() if "birthday" in repr(v)] == []
            after = speaker.SCORES_LOG.read_bytes() if speaker.SCORES_LOG.exists() else b""
            assert after.count(b"\n") - scores.count(b"\n") <= 2     # only the one with her name, in its pause and whole

            await they_say("Alice what is the time")
            await until(lambda: d.h.posts)
            assert "Alice what is the time" in d.h.posts[0][0] and not talk.waiting and "It's three." in " ".join(spoken)
            assert all("birthday" not in q for q in d.asked)
            await until(lambda: c.states[-1] == "waiting", 15)       # and after a while again

            n = len(d.h.posts)
            await they_say("Alice", 0.6)                             # too short to know a voice by
            await until(lambda: waiting.YES in spoken)
            assert len(d.h.posts) == n
            await they_say("what is the time")
            await until(lambda: len(d.h.posts) == n + 1)

            await until(lambda: talk.waiting, 15)
            await they_say("Alice are you listening", hz=KATES)      # she may know
            await until(lambda: waiting.HONEST in spoken)
            assert talk.waiting and len(d.h.posts) == n + 1
            n_yes = spoken.count(waiting.YES)
            await they_say("are you listening")                      # not to her
            assert len(spoken) == spoken.index(waiting.HONEST) + 1
            await they_say("Alice can you hear me")
            await until(lambda: spoken.count(waiting.YES) == n_yes + 1)
            await c.tell(type="wake")
            await until(lambda: not talk.waiting)

    simulated_time.run(go(), 150)
    assert "birthday" not in caplog.text and not (tmp_path / "clips").exists()


def test_without_an_enrolled_voice_there_is_no_waiting(house, monkeypatch, caplog):
    monkeypatch.setattr(waiting, "after_s", lambda _p: (0.5, ("robin",)))

    async def go():
        async with Desk(house) as d:
            c = await d.client()
            await asyncio.sleep(1.5)
            assert "waiting" not in c.states

    run(go())
    assert "isn't enrolled" in caplog.text
