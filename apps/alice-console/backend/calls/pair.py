"""The quick one and the big one: what holds between them whether they are heard or read.

A quick model answers at once, the big one, the normal session in Alice's daemon, stands
behind it and guides. On a call (:mod:`.duo`) that is spoken, in a text conversation
(:mod:`..text_talk`) it is written. Here is what both need and neither changes:

* what the big one gives the quick one: a page, and a hint that wears off (:class:`Pair`);
* an answer while it is being written, sentence by sentence (:class:`Writing`);
* which of its sentences count, and how long to wait for them (:func:`sentences_of`);
* when the quick one is left out for a while.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, AsyncIterator, Callable

from . import quick

FIRST_S = 3.0                # her first sentence has to be there by then
GAP_S = 3.0                  # …and each one after it this soon after the last
FAILURES = 2                 # after so many in a row she is left out for a while
REST_S = 10.0                # short: alone, the big one is cut off by every new sentence of theirs, and nobody answers
HINT_TURNS, HINT_S = 2, 60.0
MAX_LINES = 80               # of the conversation so far, for the quick one
NOTHING = "Sorry, I couldn't find anything out about that."
BROKEN = "Sorry, something is broken on my side, so I can't look into that right now."


class Pair:
    """What the quick one has from the big one, and how she is doing."""

    def __init__(self, model: str) -> None:
        self._model = model
        self.page, self._page_at = "", 0.0
        self._hint, self._hint_after, self._hint_at = "", 0, 0.0
        self._failed, self._rest_until = 0, 0.0

    def take_page(self, text: str, most: int) -> None:
        self.page, self._page_at = text.strip()[:most], time.monotonic()

    def take_hint(self, text: str, after: int) -> None:
        """``after``: so many messages of theirs there were when it came."""
        self._hint, self._hint_at = text.strip()[:300], time.monotonic()
        self._hint_after = after

    def hint(self, now: int) -> str:
        """The hint, if it still counts after so many messages of theirs."""
        fresh = time.monotonic() - self._hint_at <= HINT_S and now - self._hint_after <= HINT_TURNS
        return self._hint if fresh else ""

    def forget_guidance(self) -> None:
        self.page, self._page_at = "", 0.0
        self._hint, self._hint_after, self._hint_at = "", 0, 0.0

    @property
    def rests(self) -> bool:
        return time.monotonic() < self._rest_until

    def didnt_answer(self) -> None:
        self._failed += 1
        if self._failed >= FAILURES:
            self._failed, self._rest_until = 0, time.monotonic() + REST_S


class Writing:
    """An answer the quick one writes. ``out`` grows as the sentences come."""

    def __init__(self) -> None:
        self.began = time.monotonic()
        self.out: list[quick.Sentence] = []
        self.news = asyncio.Event()
        self.times: dict[str, Any] = {}

    def start(self, deltas: AsyncIterator[str], **how: Any) -> asyncio.Task:
        self.task = asyncio.create_task(self._write(deltas, how))
        self.task.add_done_callback(self._written)
        return self.task

    def ms(self) -> int:
        return round((time.monotonic() - self.began) * 1000)

    async def _write(self, deltas: AsyncIterator[str], how: dict[str, Any]) -> None:
        async for s in quick.sentences(deltas, **how):
            if s.text:
                self.times.setdefault("sentence_ms", self.ms())
            self.out.append(s)
            self.came(s)
            self.news.set()
        self.times["all_ms"] = self.ms()

    def came(self, s: quick.Sentence) -> None:
        pass

    def _written(self, task: asyncio.Task) -> None:
        self.news.set()
        if not task.cancelled():
            task.exception()                   # looked at in sentences_of, or by nobody


async def sentences_of(w: Writing, until: float, *, known: list[str], busy: Callable[[], bool], company: bool,
                       said: Callable[[], str], plays: bool = False) -> AsyncIterator[quick.Sentence]:
    """What she writes, a sentence at a time, checked. The first has to be there at
    ``until``, else ``TimeoutError``; what went wrong with the model is raised too. ``said``:
    what has been given out of this answer. One marked QUIET is the last."""
    n = 0
    while True:
        while n == len(w.out) and not w.task.done():
            w.news.clear()
            try:                               # no asyncio.timeout: the console also runs on Python 3.10
                await asyncio.wait_for(w.news.wait(), until - time.monotonic())
            except asyncio.TimeoutError:       # before 3.11 not the TimeoutError that is looked for
                raise TimeoutError from None
        if n == len(w.out):
            await w.task                       # raises what went wrong
            return
        s = w.out[n]
        n += 1
        if "QUIET" in s.marks:
            if said().strip():                 # she has said something: that was it
                return
            if company:
                yield quick.Sentence("", {"QUIET"})
                return
            s = quick.Sentence(s.text, s.marks - {"QUIET"})      # nobody else is there
            if not s.text and not s.marks:
                continue
        s = quick.check(s, known=known, busy=busy(), plays=plays)
        again = s.text in (quick.INSTEAD, quick.MOMENT) and s.text in said()      # once is enough
        yield quick.Sentence("", s.marks) if again else s
        if s.text:
            until = time.monotonic() + GAP_S
