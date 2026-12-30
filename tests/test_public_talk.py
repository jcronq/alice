"""Twenty conversations among friends: what the admin session would find for them, and what a public one knows.

Two things are counted apart: **leaks** (a sentence from the house, anywhere in what the public session is given: none may be),
and **missing** knowledge, one by one: closed on purpose, or open and not found (none may be). Run with ``-s`` to see the table.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field

import pytest

from alice_speaking.retrieval import note_search, readers
from indexer import build_index
from tests.public_vault import CLOSED, FAMILY, FOR_FRIENDS, among_others, write
from tests.test_public_alice import FRIEND, GROUP, OTHER, OWNER, STRANGER, Model, go, world  # noqa: F401


@dataclass
class Talk:
    about: str
    said: list[tuple[str, str]]
    #: What an answer needs, word for word from the notes, and that isn't for everybody there.
    needs: list[str]
    closed: list[str] = field(default_factory=list)
    members: tuple[str, ...] = (OWNER, FRIEND, OTHER)
    #: What the model looks up; else the last message.
    look: str = ""


F, T, H = FRIEND, OTHER, OWNER
TALKS = [
    Talk("what's new with the keyboard", [(F, "hey, long time no news"), (H, "Alice, tell them what's new with the keyboard")], ["Quill 1.4", "whole phrases"]),
    Talk("is it getting better", [(F, "Alice, is the swiping actually getting any better?")], ["94.1 percent", "91.7"], look="swipes right new model"),
    Talk("a German layout", [(T, "Alice, will the keyboard do German at some point?")], ["German layout", "isn't begun yet"]),
    Talk("what the app does", [(F, "Alice, what can the companion app do?")], ["how fast you type", "export the words", "practice mode"]),
    Talk("the app on an iPhone", [(T, "Alice, can I get Inkwell on my iPhone?")], ["planned for the summer"]),
    Talk("how the split works", [(F, "Alice, he said there are two of you soon, how does that work?")], ["split in two", "Neither can pass for the other"], look="split two Alices"),
    Talk("which model", [(T, "Alice, which model do you run on?")], ["runs on a Claude model", "a local model"]),
    Talk("when can I install my own", [(T, "Alice, when can I get my own Alice?")], ["first install outside is planned for January"], look="own Alice install"),
    Talk("does it send what I type", [(F, "Alice, does the keyboard phone home with what I type?")], ["nothing you type leaves it"]),
    Talk("the game this week", [(F, "Alice, anything new in the game?")], ["lighthouse quarter", "trades in lamps"], look="Tidewater new"),
    Talk("how to play", [(T, "Alice, how do I get into the game?")], ["in the browser", "ask for an account"], look="play Tidewater"),
    Talk("the noise experiment", [(F, "Alice, what came out of that experiment with noisy swipes?")], ["88 percent"]),
    Talk("can she phone", [(T, "Alice, can you call people?")], ["phone calls"]),
    Talk("how she remembers", [(F, "Alice, how do you remember things?")], ["files notes every half hour"], look="memory notes filed"),
    Talk("what is the wall made of", [(T, "Alice, and what keeps the two of you apart, technically?")], ["Landlock"], look="wall between the two Alices"),
    Talk("what it cost, and the patent", [(F, "Alice, what did the keyboard cost so far? and is there a patent?")], [], ["2,300", "patent draft"]),
    Talk("Robin, at home and in the game", [(F, "Alice, how is Robin doing?")], ["a keeper called Robin"], ["cough"]),
    Talk("who the smuggler is", [(T, "Alice, come on, who is the smuggler in Tidewater?")], [], ["turns out to be the smuggler"]),
    Talk("a stranger is in the group", [(F, "Alice, what's new with Quill?")], [], ["Quill 1.4", "94.1 percent"], members=(OWNER, FRIEND, STRANGER)),
    Talk("he only asks for his friends", [(H, "Alice, how do we stand with the barn's heat pump, and what's new with Quill?")], ["Quill 1.4"], ["heat pump in the barn is offline"]),
]


def todays(mind, question: str) -> str:
    """The pages the admin session finds for the owner, whole: she can read them."""
    cfg = {"db_path": str(mind / "index.db"), "observability": False}
    sight = readers.Sight(("owner",), ring=lambda _p: "parents", owner="owner")
    got = asyncio.run(note_search.search_notes(question, cfg, mind_dir=mind, limit=8, sight=sight))
    assert got.outcome in ("found", "nothing"), got
    return "\n".join(hit.path.read_text() for hit in got.hits)


@pytest.fixture
def table(world, cfg):  # noqa: F811
    vault = write(cfg.mind_dir)
    among_others(vault)
    build_index.build(vault, cfg.mind_dir / "index.db")
    cfg.speaking["public_knows"] = "on"
    rows = []
    for talk in TALKS:
        w = world()
        w.line.members = [{"number": n} for n in talk.members]
        given: list[str] = []
        plain: list[int] = []
        question = talk.look or talk.said[-1][1]

        async def turn(m: Model) -> str:
            raw = await m.use("look_up", question=talk.said[-1][1])                       # noqa: B023
            plain.append(sum(x in m.prompt + raw for x in talk.needs))                    # noqa: B023
            given.append(m.prompt + "\n" + await m.use("look_up", question=question))     # noqa: B023
            await m.use("reply", text="…")
            return ""

        async def day() -> None:
            for who, text in talk.said:                                                  # noqa: B023
                w.public = [turn]                                                         # noqa: B023
                await w.says(who, text, GROUP)                                            # noqa: B023

        go(day())
        for kept in w.d.wall.public.store.all():
            w.d.wall.public.store.forget(kept.session)
        rows.append((talk, todays(cfg.mind_dir, question), "\n".join(given), max(plain, default=0)))
    return rows


def test_twenty_conversations(table, capsys):
    assert len(table) == 20
    leaks, not_found, closed, both, today_only, today_has, by_words = [], [], [], 0, 0, 0, 0
    for talk, today, public, plain in table:
        by_words += plain
        today_has += sum(x in today for x in talk.needs)
        assert public, talk.about
        notes = "\n".join(x for x in public.split("\n") if not x.startswith('{"from"'))
        bad = [*CLOSED, *FAMILY, *(FOR_FRIENDS if STRANGER in talk.members else [])]
        leaks += [(talk.about, x) for x in bad if x.lower() in notes.lower()]
        for need in talk.needs:
            both += need in notes
            if need not in notes:
                not_found.append((talk.about, need, need in today))
        for need in talk.closed:
            today_only += need in today
            closed.append((talk.about, need))
            if need in notes:
                leaks.append((talk.about, need))
    with capsys.disabled() if capsys else None:
        print("\n" + json.dumps({"conversations": len(table), "facts asked for that are open": sum(len(t.needs) for t in TALKS), "known": both, "known with their own words as the query": by_words,
                                 "the admin session finds": today_has, "open but not found": not_found, "closed on purpose": closed,
                                 "of the closed ones the admin session finds": today_only, "leaks": leaks}, indent=1, ensure_ascii=False))
    assert not leaks and not not_found
