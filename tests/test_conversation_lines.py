"""One conversation, whatever carries the sound: the page, the phone app, a Signal call.

Every feature is tried on every line through the real engine, with stand-ins for the models. A line that
lacks one fails here, unless :data:`EXCEPT` names it with a reason; and an exception that isn't true any more
fails too. The same for the words of the protocol: what the server sends and understands, the page and
the app have to know. The table for people is docs/components/conversation_lines.md.
"""
from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
websockets = pytest.importorskip("websockets")
pytest.importorskip("uvicorn")
pytest.importorskip("ruamel.yaml")

from tests.test_alice_console_calls import (  # noqa: E402,F401
    ROBIN, ROBINS, enrolled, hears, house, run, session, spoken, tone, until, voice, words)
from tests.test_console_conversation import Desk  # noqa: E402
from tests.test_console_kept_audio import nas, records, switch  # noqa: E402,F401
from tests.test_conversation_audio import allow, ask, media  # noqa: E402,F401
from backend import listening  # noqa: E402
from backend.calls import keep  # noqa: E402
from backend.conversation import waiting  # noqa: E402
from conversation_client import Client  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
CONVERSATION = ROOT / "apps/alice-console/backend/conversation"
PAGE = ROOT / "web_components/alice_chat/src/conversation-line.js"
LINES = ("page", "app", "call")
LONG = " ".join(["This is one of many long sentences that she has to say today."] * 12)

NO_SCREEN = "a phone call has no screen"
NOT_YET = "only in the page's own engine so far: how it would work on the server is to be decided"
#: (line, feature) → why it is without it.
EXCEPT = {
    ("call", "his words as he speaks"): NO_SCREEN,
    ("call", "her words as she speaks them"): NO_SCREEN,
    ("call", "states"): NO_SCREEN,
    ("call", "a tap quiets her"): NO_SCREEN,
    ("call", "mute"): "the phone's own mute button; it comes here as silence",
    ("call", "a broken line is held"): "Signal connects again by itself, or ends the call",
    ("call", "waiting for her name"): "a call that nobody talks on is ended after five minutes",
    ("app", "Fireside and table mode"): NOT_YET,
    ("page", "Fireside and table mode"): NOT_YET,
    ("call", "Fireside and table mode"): "others in the room haven't agreed to a phone call listening",
}

#: What the phone app says and knows (jcronq/alice-ios c6bfa55, AliceCore/Thin.swift and App/Engine.swift).
#: It can't be read from here: whoever changes the app's client changes this.
APP_SAYS = {"hello", "still", "interrupted", "stop", "wake", "bye"}
APP_KNOWS = {"ready", "stop", "state", "over"}
FILES = "books and music come mixed into her voice, in mono at 24 kHz"
#: (line, who says it, word) → why it can do without.
WORDS_EXCEPT = {
    ("page", "server", "player"): FILES,
    ("page", "client", "player"): FILES,
    ("app", "server", "player"): FILES,
    ("app", "client", "player"): FILES,
    ("app", "server", "heard"): "to come with its next version; until then his words appear when he has finished",
    ("app", "server", "words"): "to come with its next version (jcronq/alice-ios, feat/words-as-spoken); until then they appear evenly",
    ("app", "client", "mute"): "it has no mute button yet",
    ("app", "client", "echo"): "says it once in its hello; it doesn't change during a conversation there",
}


class On:
    """A conversation with Robin on one kind of line."""

    def __init__(self, d: Desk, kind: str) -> None:
        self.d, self.kind = d, kind

    async def begin(self) -> "On":
        if self.kind == "call":
            self.line = await self.d.h.signal.ring(7, number=ROBIN)
        else:
            url = f"127.0.0.1:{self.d.port}"
            ws = await websockets.connect(f"ws://{url}/api/voice/conversation?who=robin",
                                          **({"origin": f"http://{url}"} if self.kind == "page" else {}))
            self.line = await Client(ws).begin(**({"client": "ios"} if self.kind == "app" else {}))
            self.d.clients.append(self.line)
        await until(lambda: self.talk is not None and self.talk.answered)
        return self

    @property
    def talk(self):
        return self.d.h.bridge.call if self.kind == "call" else self.d.talk()

    @property
    def loud(self) -> bool:
        return self.line.loud

    def say(self, x) -> None:
        self.line.say(x if self.kind == "call" else x[::3].tobytes())

    async def quiet(self) -> None:
        """Her greeting is over."""
        await until(lambda: self.loud)
        await until(lambda: not self.loud and not self.talk._speaking)


class Env:
    def __init__(self, **kw) -> None:
        self.__dict__.update(kw)


# Each: is it there? False or a failed ``until`` means no.

async def greeting(x: On, e: Env) -> bool:
    await until(lambda: x.loud, 3)
    return [k for _, k, _ in e.spoken] == ["greeting"]


async def interrupting(x: On, e: Env) -> bool:
    x.d.h.reply = LONG
    await x.quiet()
    x.say(words("how was your day"))
    await until(lambda: x.d.h.posts and x.loud)
    await asyncio.sleep(0.5)
    e.hears("no wait what about the garage")
    x.say(words("no wait what about the garage"))
    await until(lambda: not x.talk._speaking, 4)
    await until(lambda: len(x.d.h.posts) == 2)
    return x.d.h.about[1]["heard"].endswith("…")


async def still_looking(x: On, e: Env) -> bool:
    """A lookup that takes more than a minute."""
    x.d.h.reply = ""
    await x.quiet()
    x.say(words("how was your day"))
    await until(lambda: x.d.h.posts)
    said = len(e.spoken)
    await asyncio.sleep(75)
    lines = [text for _, kind, text in e.spoken[said:] if kind == "filler"]
    return len(lines) == 4 and all(a != b for a, b in zip(lines, lines[1:]))


async def listening_sounds(x: On, e: Env) -> bool:
    return bool((x.talk._listening_sounds() or {}).get("sounds")) and x.talk._turns.sounds


async def a_file(x: On, e: Env) -> bool:
    await x.quiet()
    got = await ask(x.d.h, do="play", what="long walk")
    await until(lambda: x.loud)
    return got["ok"] and x.talk.player.playing


async def his_sound(x: On, e: Env) -> bool:
    await _one_question(x)
    [him] = records()
    return him["client"] == {"page": "web"}.get(x.kind, x.kind) and him["person"] == "robin"


async def her_sound(x: On, e: Env) -> bool:
    await _one_question(x)
    [him], hers = records(), records(by="alice")
    return len(hers) == 1 and hers[0]["conversation"] == him["conversation"] and hers[0]["outcome"] == "played"


async def _one_question(x: On) -> None:
    await x.quiet()
    x.say(words("how was your day"))
    await until(lambda: x.d.h.posts and x.loud)
    await until(lambda: not x.talk._busy)
    await asyncio.sleep(0.5)
    await asyncio.gather(*keep._jobs)


async def private(x: On, e: Env) -> bool:
    if not x.talk.private:
        return False
    x.talk.careful("somebody is there")
    return not x.talk.private


async def his_words(x: On, e: Env) -> bool:
    got = _frames(x, "heard")
    await x.quiet()
    x.say(words("how was your day"))
    await until(lambda: x.d.h.posts)
    texts = [m["text"] for m in got]
    return got[-1] == {"type": "heard", "text": x.d.h.posts[0][0], "state": "sent"} and any(0 < len(t) < len(texts[-1]) for t in texts)


async def her_words(x: On, e: Env) -> bool:
    x.d.h.reply = "The door is locked. Every window is closed, too."
    got = _frames(x, "words")
    await _one_question(x)
    rows = [json.loads(line) for line in x.d.h.log(None).read_text().splitlines()]
    [row] = [r for r in rows if r["from"] == "alice"]
    mine = [m for m in got if m["id"] == row["id"]]            # …and which message of hers it is
    return "".join(m["text"] for m in mine) == x.d.h.reply and all(len(m["at"]) == len(m["text"].split()) for m in mine)


async def states(x: On, e: Env) -> bool:
    await _one_question(x)
    return {"listening", "hearing", "thinking", "speaking"} <= set(x.line.states)


def _frames(x: On, kind: str) -> list[dict]:
    got, tell = [], x.talk.sound.tell
    x.talk.sound.tell = lambda **m: (got.append(m) if m.get("type") == kind else None, tell(**m))[1]
    return got


async def tap(x: On, e: Env) -> bool:
    x.d.h.reply = LONG
    await x.quiet()
    x.say(words("how was your day"))
    await until(lambda: x.d.h.posts and x.loud)
    await x.line.tell(type="stop")
    await until(lambda: not x.loud, 2)
    await asyncio.sleep(1)
    return not x.loud


async def mute(x: On, e: Env) -> bool:
    await x.quiet()
    await x.line.tell(type="mute", on=True)
    await until(lambda: x.talk.sound.muted)
    x.say(words("how was your day"))
    await asyncio.sleep(4)
    return not x.d.h.posts and not x.talk.ended


async def held(x: On, e: Env) -> bool:
    talk = x.talk
    await x.quiet()
    await x.line.drop()
    await until(lambda: not talk.sound.there.is_set())
    await asyncio.sleep(3)
    c = await x.d.client(resume=talk.id)
    return c.id == talk.id and x.talk is talk


async def waits(x: On, e: Env) -> bool:
    return isinstance(x.talk, waiting.Waits)


async def with_others(x: On, e: Env) -> bool:
    """A client would have to say in its hello which of them it is."""
    return 'hello.get("mode")' in (CONVERSATION / "door.py").read_text()


FEATURES = {
    "greeting": greeting, "interrupting": interrupting, "still looking": still_looking, "listening sounds": listening_sounds,
    "playing files": a_file, "his sound is kept": his_sound, "her sound is kept": her_sound, "private or careful": private,
    "his words as he speaks": his_words, "her words as she speaks them": her_words, "states": states, "a tap quiets her": tap, "mute": mute,
    "a broken line is held": held, "waiting for her name": waits, "Fireside and table mode": with_others,
}


async def tried(house, feature: str, kind: str, e: Env) -> bool:  # noqa: F811
    async with Desk(house) as d:
        doc = json.loads(voice.SETTINGS_FILE.read_text())
        voice.SETTINGS_FILE.write_text(json.dumps({**doc, "listening_sounds": {"for": ["robin"]}}))
        switch(e.nas)
        if feature == "playing files":
            allow(house, e.media)
            await until(lambda: house.bridge.library is not None and house.bridge.person_of(None).audio)
        if feature == "private or careful":
            p = json.loads((house.folder / "policy.json").read_text())
            house.policy({**p, "people": [{**x, "private": True} for x in p["people"]]})
            await until(lambda: house.bridge.person_of(None).private)
        return bool(await FEATURES[feature](await On(d, kind).begin(), e))


@pytest.mark.parametrize("kind", LINES)
@pytest.mark.parametrize("feature", FEATURES)
def test_every_line_has_it(house, enrolled, hears, spoken, nas, media, monkeypatch, feature, kind):  # noqa: F811
    monkeypatch.setattr(voice, "current_voice", lambda: json.loads((listening.FOLDER / "sounds.json").read_text())["voice"])
    hears("how was your day")
    e, reason = Env(hears=hears, spoken=spoken, media=media, nas=nas), EXCEPT.get((kind, feature))
    if reason and kind == "call" and reason == NO_SCREEN:
        return                                 # there is nothing to try
    try:
        there = run(tried(house, feature, kind, e), 150)
    except (AssertionError, AttributeError):
        if not reason:
            raise
        there = False
    assert there or reason, f"{feature!r} is missing on the line {kind!r}: build it in the engine, or name the reason in EXCEPT"
    assert not (there and reason), f"{feature!r} works on the line {kind!r} now: take it out of EXCEPT"


def test_exceptions_have_reasons():
    assert all(line in LINES and what in FEATURES and len(why) > 10 for (line, what), why in EXCEPT.items())
    assert all(line in LINES and by in ("server", "client") and len(why) > 10 for (line, by, _), why in WORDS_EXCEPT.items())


def protocol() -> dict[str, set[str]]:
    """What the server says, and what it understands: from its code."""
    code = "".join(p.read_text() for p in sorted(CONVERSATION.glob("*.py")))
    return {"server": set(re.findall(r'tell\(type="(\w+)"', code)) | set(re.findall(r'\{"type": "(\w+)"', code)),
            "client": set(re.findall(r'\bkind == "(\w+)"', (CONVERSATION / "door.py").read_text())) | {"hello"}}


def test_the_page_and_the_app_know_every_word():
    js = PAGE.read_text()
    known = {"page": {"server": set(re.findall(r'm\.type === "(\w+)"', js)), "client": set(re.findall(r'\{type: "(\w+)"', js))},
             "app": {"server": APP_KNOWS, "client": APP_SAYS}}
    every = protocol()
    assert {"ready", "stop", "state", "heard", "words", "over", "player"} <= every["server"] and {"bye", "mute", "wake", "hello"} <= every["client"]
    for line, sides in known.items():
        for by, words_ in sides.items():
            missing = every[by] - words_
            excused = {w for (li, b, w) in WORDS_EXCEPT if (li, b) == (line, by)}
            assert missing == excused, f"{line}, said by the {by}: missing {missing}, excused {excused}"
            assert words_ <= every[by], f"{line}: nobody understands {words_ - every[by]}"


def test_the_table_names_every_feature():
    table = (ROOT / "docs/components/conversation_lines.md").read_text()
    for feature in FEATURES:
        assert f"| {feature} " in table, feature
