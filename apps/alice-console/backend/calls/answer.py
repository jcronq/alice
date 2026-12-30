"""An answer that is spoken while it is still being written.

Alice's daemon passes on her words as they come (``speak`` on ``bridge.sock``).
They are split into sentences by the same code as in the browser, and it is kept
track of how much of them the caller has really heard. The daemon learns that at
the end, and puts exactly that in the chat.
"""
from __future__ import annotations

import asyncio
import re
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import numpy as np

from .. import speakable, voice

FIRST_PIECE = 45             # characters
_CLAUSE = re.compile(r"[,;:]\s")


def sentences(text: str) -> list[str]:
    """What to say, a piece at a time. She is told to write for the ear; what
    isn't gets the quick clean-up, not the console's rewriting by a model, which
    may take more than a second. A long first sentence begins with a part of it:
    making speech takes a fifth of the time it lasts."""
    out = (speakable.fallback_sentences if speakable.needs_rewrite(text) else speakable.split_sentences)(text)
    out = [s for s in (voice.speech_text(x) for x in out) if s]
    if out and len(out[0]) > FIRST_PIECE and (m := _CLAUSE.search(out[0], 12, len(out[0]) - 15)):
        out[:1] = [out[0][:m.end()].rstrip(), out[0][m.end():].lstrip()]
    return out


@dataclass(eq=False)
class Speech:
    """Something she says."""

    text: str
    kind: str = "notice"               # notice | answer | greeting | filler | sound
    turn: int = 0                      # the turn it answers
    sound: deque[np.ndarray] = field(default_factory=deque)    # sentence by sentence
    made: bool = False                 # nothing more to come
    dropped: bool = False
    ready_at: float = 0.0              # its first sentence could be heard
    begun: bool = False
    length: int = 0                    # samples made
    done: int = 0                      # samples of whole pieces that were heard
    part: int = 0                      # …and of the piece she was stopped in
    run: "Callable[[], Awaitable[None]] | None" = None      # no speech: a sound or a book, when its turn has come

    @property
    def over(self) -> bool:
        return self.dropped or (self.made and not self.sound)

    @property
    def said(self) -> bool:
        """Heard to the end."""
        return self.made and not self.dropped and self.done >= self.length

    def heard(self) -> str:
        """The words of it the caller has heard."""
        if self.said:
            return self.text
        words = self.text.split()
        n = round(len(words) * (self.done + self.part) / self.length) if self.length else 0
        return " ".join(words[:n])


def heard(parts: list[Speech]) -> str:
    """What was heard of an answer, "…" where she was cut off."""
    out: list[str] = []
    for sp in parts:
        out.append(sp.heard())
        if not sp.said:
            return f"{' '.join(filter(None, out))} …" if any(out) else ""
    return " ".join(filter(None, out))


class Answer:
    """``split`` is the browser's way of finding what can be said of a message
    that is still growing (draftSpeech in chat-helpers.js): ``(text, from, final)``
    → what to say next, and how far that goes. ``say`` puts one of them in the queue."""

    def __init__(self, turn: int, row_id: str, split: Callable[[str, int, bool], Awaitable[tuple[list[str], int]]],
                 say: Callable[[str], Speech], *, private: bool = False) -> None:
        self.turn, self.id = turn, row_id
        self.private = private         # only for the one who is on the phone, alone (private.py)
        self._split, self._say = split, say
        self.parts: list[Speech] = []
        self.text = ""
        self._next = 0                 # up to here it is in ``parts``
        self.open = True               # she is still at it: writing, or using a tool
        self._from = (0, 0)            # where in ``text`` and ``parts`` the message being written begins
        self._again: set[str] = set()  # said before that message was begun afresh
        self.result: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self.noted = asyncio.Event()   # the daemon has put it in the chat

    # what the daemon passes on

    async def feed(self, text: str) -> None:
        self.text += text
        await self._take(final=False)

    async def pause(self) -> None:
        """A paragraph is over, or a tool is next: say what there is."""
        await self._take(final=True)

    async def message(self) -> None:
        """What comes next is a new message of hers."""
        await self.pause()
        self._from, self._again = (len(self.text), len(self.parts)), set()

    async def again(self) -> None:
        """The message broke off and is written once more. What was said of it
        already isn't said twice; what wasn't is forgotten."""
        at, n = self._from
        self.text, self._next = self.text[:at], at
        old, self.parts[n:] = self.parts[n:], []
        for sp in old:
            if sp.begun:
                self.parts.append(sp)
                self._again.add(sp.text)
            else:
                sp.dropped = True

    async def close(self) -> None:
        await self.pause()
        self.open = False

    async def _take(self, *, final: bool) -> None:
        if self.settled or not self.text[self._next:].strip():
            return
        items, self._next = await self._split(self.text, self._next, final)
        for text in items:
            if not self.settled and text not in self._again:
                self.parts.append(self._say(text))

    # what became of it

    @property
    def writing(self) -> bool:
        """Is a sentence under way?"""
        return not self.settled and bool(self.text[self._next:].strip())

    @property
    def settled(self) -> bool:
        return self.result.done()

    @property
    def said(self) -> bool:
        return not self.open and all(sp.said for sp in self.parts)

    def heard(self) -> str:
        return heard(self.parts)

    def settle(self, why: str) -> None:
        """``said``: to the end. ``cut``: they spoke. ``over``: the call ended."""
        if not self.settled:
            self.result.set_result({"why": why, "heard": self.heard()})
            for sp in self.parts:
                sp.dropped |= not sp.said
            self.open = False
