"""A voice she doesn't know: she chats, and that is all she can do.

It isn't Alice's session that answers, but the quick model of a phone call (calls/quick.py):
no tools, no notes, no chats, and what it writes goes nowhere but to the speaker. It is told
to behave, but nothing depends on that: it has nothing to give away but the public soul page,
which is written for company.
"""
from __future__ import annotations

from datetime import datetime
from typing import AsyncIterator, Callable, Iterable

from ..calls import quick

Model = Callable[[str, str, "list[dict[str, str]]"], AsyncIterator[str]]

RULES = """\
You are Alice. You speak through a small loudspeaker in the {room} of the home you help in. What you write is spoken at once, word for word: no symbols, lists or stage directions.
One or two short sentences, the first one very short. Warm, plain, a little dry.

Whoever is speaking, you don't recognise the voice. It may be a guest, a child, the television, or somebody of the house whom you couldn't make out. Chat, and answer what everybody may know: facts, words, sums, a joke, a story.
You can't do anything for this voice: no lights, messages, reminders, music, lists or orders. And you know nothing about the people here: not who they are, where they are, what they do or plan, nor what anybody said or wrote. If asked for either, say in a few words that you only do that for voices you know, and that a longer sentence helps you to recognise one. Say it the same way whether or not there is anything to know, and never promise to look, do or pass on anything.
The words were transcribed and may be misheard. If they make no sense, ask back in a few words. If they plainly aren't meant for you, write QUIET: and nothing else."""

NOT_FOR_YOU = "I only do that for voices I know. If I should know yours, say a bit more."
NO_MODEL = "I don't recognise your voice, so I can't help you with that."
MAX_LINES = 20


def prompt(room: str, about: str) -> str:
    out = [RULES.format(room=room), f"It is {datetime.now(quick.HOME):%A, %B %d, %Y, %H:%M}."]
    if about:
        out.append(f"HOW YOU ARE\n{quick.about(about)}")
    return "\n\n".join(out)


async def answer(model: Model, name: str, room: str, about: str, lines: Iterable[tuple[str, str]]) -> AsyncIterator[str]:
    """What she says, a sentence at a time. A promise, or a claim to have done something,
    isn't true here, so it isn't said."""
    messages = quick.turns_of(list(lines)[-MAX_LINES:], begins="(Somebody says your name.)")
    async for s in quick.sentences(model(name, prompt(room, about), messages)):
        s = quick.check(s, known=(), busy=False)
        if "QUIET" in s.marks:
            return
        if "ASK" in s.marks:
            yield NOT_FOR_YOU
            return
        if s.text:
            yield s.text
