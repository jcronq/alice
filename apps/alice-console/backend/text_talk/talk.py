"""One conversation: what he writes, the quick one's answer, and the big one behind her.

What this file decides, so that no prompt has to:

* She begins to answer at once. What he adds before a sentence of it was shown makes one
  message with it. After that, what was shown was said, and the rest is dropped.
* A sentence of the big one waits until the quick one isn't writing, and is shown once: not
  what an answer had in it already.
* What the quick one promises, or couldn't answer, is *owed* until the big one is done with
  it. If she ends without a word about it, he is told so. "Never mind" ends it.
* The big one is told everything once, and again if she was cut off before she was done.
* Numbers and asides wake her only when she has nothing else to do here.
* When it is over nothing more is shown, and what the quick one knew is gone. The last words
  still get to the big one.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Callable

from ..calls import quick
from ..calls.pair import BROKEN, FIRST_S, MAX_LINES, NOTHING, Pair, Writing, sentences_of
from .link import Link
from .numbers import Numbers
from .prompt import Known, prompt

log = logging.getLogger("alice-console.text")

MAX_PAGE = 3000              # characters
OPEN_S = 6.0                 # her daemon has to say yes by then
WATCH_S = 0.5
GONE_S = 60.0                # her daemon is away for so long: he needn't wait for what is owed
FINISH_S = 600.0             # …and so long the last words are kept for her
MAX_UNREAD = 3               # answers nobody waits for any more that may still be written
#: What an answer has to have in it: a letter, a digit, or an emoji.
_WORTH = re.compile(r"\w|[←-⯿\U0001f000-\U0001faff]")
_SENTENCE = re.compile(r"(?<=[.!?…])\s+|\n+")


@dataclass(frozen=True)
class Deps:
    """What a conversation needs from the console."""

    #: somebody's own soul page
    about_us: Callable[[str], str] = lambda _person: ""
    #: the page that holds with everybody
    core: Callable[[], str] = lambda: ""
    #: model, instructions, the conversation so far → the quick one's words
    quick: Callable[[str, str, list[dict[str, str]]], AsyncIterator[str]] = quick.model


@dataclass(eq=False)
class Line:
    by: str                                    # them | quick | big | aside
    words: str
    i: int
    to: int = 0                                # theirs: the app's number of the (last) message
    told: bool = False                         # the big one knows, for good
    owed: bool = False                         # hers: she promised something with it
    cut: bool = False                          # hers: he wrote before she had finished
    shown: bool = True
    unanswered: bool = False                   # theirs: the quick one had no answer

    def news(self) -> dict[str, Any]:
        return {"i": self.i, "by": self.by, "text": self.words,
                **{k: True for k in ("owed", "cut", "unanswered") if getattr(self, k)}, **({} if self.shown else {"shown": False})}


@dataclass(eq=False)
class Reply:
    """An answer of the quick one's that is being written."""

    to: Line
    line: Line | None = None                   # once something of it was shown
    marks: set[str] = field(default_factory=set)
    task: asyncio.Task | None = None

    @property
    def words(self) -> str:
        return self.line.words if self.line is not None else ""


@dataclass(eq=False)
class Say:
    """Something the big one wants said, waiting for its moment."""

    text: str
    about: set[int]                            # what of his her turn was on
    after: int                                 # answers to lines before this one can't have it in them


class Talk(Pair):
    def __init__(self, person: str, name: str, conversation: str, place: str, *, model: str, steps: dict[str, int],
                 socket: Path, deps: Deps, out: Callable[..., None], over: Callable[[], None] = lambda: None) -> None:
        super().__init__(model)
        self.person, self.name, self._conversation, self._place = person, name, conversation, place
        self._deps, self._out, self._on_over = deps, out, over
        self._about = "\n\n".join(filter(None, (quick.about(deps.core()), quick.about(deps.about_us(person)))))
        self._examples: list[dict[str, str]] = []
        self.numbers = Numbers(steps)
        self.lines: list[Line] = []
        self.messages = 0
        self._began, self._run = time.time(), uuid.uuid4().hex
        self._cur: Reply | None = None
        self._owed: dict[int, str] = {}        # line → what he wrote
        self._asked: dict[int, float] = {}     # …and since when
        self._spoke_at = 0.0
        self._looking = False
        self._later: list[Say] = []
        self._dropped: set[int] = set()
        self._n = 0
        self._sent: dict[int, list[Line]] = {}     # turns she isn't done with
        self._greeted = False                  # the daemon has answered once
        self._writings: list[asyncio.Task] = []
        self._tasks: set[asyncio.Task] = set()
        self._gone_since = time.monotonic()
        self._i = 0
        self.reason = ""
        self._finishing: asyncio.Task | None = None
        self._link = Link(socket, self._hello, self._linked, self._heard, self._lost)

    # ── beginning ──

    async def open(self) -> str:
        """Returns why it can't be, or ""."""
        self._calling = self._spawn(self._call_her())
        for _ in range(2):
            self._spawn(quick.warm())
        try:
            why = await asyncio.wait_for(asyncio.shield(self._link.first), OPEN_S)
        except asyncio.TimeoutError:
            why = "unavailable"
        if not why and not self.ended:
            self._spawn(self._watch())
        return why

    async def _call_her(self) -> None:
        await self._link.run()
        if self._greeted:                      # else open() says so
            self.over("not_allowed")

    def _hello(self) -> dict[str, Any]:
        return {"person": self.person, "conversation": self._conversation, "place": self._place, "run": self._run,
                "began": self._began, "messages": self.messages, **({"over": True} if self.ended else {})}

    def _linked(self, got: dict[str, Any]) -> None:
        """Her daemon is there, for the first time or again."""
        self._sent.clear()
        if not self._greeted:
            self._greeted = True
            self._examples = [x for x in got.get("lines") or [] if isinstance(x, dict)]
            for by, words in got.get("so_far") or []:      # this console was restarted in the middle
                self._add(by, words, told=True)
        if self._untold() or self._owed:
            self._tell("over" if self.ended else "said")
        elif self._model and not self.page and not self.ended:
            self._tell("open")

    def _lost(self) -> None:
        self._gone_since = time.monotonic()

    def _spawn(self, coro: Any) -> asyncio.Task:
        async def guarded() -> None:
            try:
                await coro
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 — its text may have words in it
                log.warning("text: %s", type(e).__name__)
                self.over("failed")

        t = asyncio.create_task(guarded())
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)
        t.add_done_callback(lambda _t: coro.close())       # cancelled before it had begun
        return t

    @property
    def ended(self) -> bool:
        return bool(self.reason)

    def _add(self, by: str, words: str, **more: Any) -> Line:
        self._i += 1
        self.lines.append(line := Line(by, words, self._i, **more))
        return line

    # ── he writes ──

    def said(self, number: int, text: str) -> None:
        cur, self._cur = self._cur, None
        self.messages += 1
        if cur is not None:
            cur.task.cancel()
        if cur is not None and cur.line is None:       # nothing was shown: it is one message
            line = cur.to
            line.words, line.to = f"{line.words}\n{text}", number
        else:
            if cur is not None:
                self._settle(cur, cut=True)
            line = self._add("them", text, to=number)
        self._cur = reply = Reply(line)
        reply.task = self._spawn(self._answer(reply))

    def aside(self, text: str) -> None:
        self._add("aside", text)

    async def _answer(self, reply: Reply) -> None:
        w, error = None, None
        if self._model and not self.rests:
            w = Writing()
            t = w.start(self._deltas(w, reply), worth=_WORTH)
            self._writings.append(t)           # if he writes on, it goes on unread: broken off, it would take its
            t.add_done_callback(self._writings.remove)       # connection with it, and the next one would be slower
            for old in self._writings[:-1 - MAX_UNREAD]:
                old.cancel()
            try:
                async for s in sentences_of(w, w.began + FIRST_S, known=self._told(), busy=lambda: bool(self._owed),
                                            company=False, said=lambda: reply.words):
                    reply.marks |= s.marks
                    if s.text:
                        self._show(reply, s.text)
            except Exception as e:  # noqa: BLE001
                error = "too slow" if isinstance(e, TimeoutError) else type(e).__name__
            if not reply.words:
                self.didnt_answer()
                log.warning("text: the quick one didn't answer (%s), so the big one does", error or "no words")
            else:
                self._failed = 0
            log.info("text: quick %s", json.dumps({**w.times, "marks": sorted(reply.marks), **({"error": error} if error else {})}))
        self._cur = None
        self._settle(reply)
        self._show_later()
        self._tell("said")

    async def _deltas(self, w: Writing, reply: Reply) -> AsyncIterator[str]:
        lines = [l for l in self.lines if l.by != "aside" and l.shown and l.i <= reply.to.i][-MAX_LINES:]
        known = Known(
            name=self.name, about=self._about, page=self.page, page_age=time.monotonic() - self._page_at,
            busy_with=list(self._owed.values()), coming=[s.text for s in self._later],
            hint=self.hint(sum(l.by == "them" for l in self.lines)), private=True,
            place=self._place, lines=self._examples, numbers=str(self.numbers))
        said = [("user", l.words) if l.by == "them" else ("assistant", l.words.rstrip() + ("—" if l.cut else "")) for l in lines]
        async for d in self._deps.quick(self._model, prompt(known), quick.turns_of(said, "(The conversation begins.)")):
            w.times.setdefault("word_ms", w.ms())
            yield d

    def _told(self) -> list[str]:
        """What she has from the big one."""
        return [self.page, *(l.words for l in self.lines if l.by == "big")]

    def _show(self, reply: Reply, text: str) -> None:
        if reply.line is None:
            reply.line = self._add("quick", text)
        else:
            reply.line.words += f" {text}"
        self._out(op="says", to=reply.to.to, text=text)

    def _settle(self, reply: Reply, *, cut: bool = False) -> None:
        """Her answer is over, or he has written before she had finished: what was shown counts."""
        line, hers = reply.to, reply.line
        if hers is None:
            line.unanswered = True
        else:
            hers.cut = cut
            if "DROP" in reply.marks:
                self._taken_back(line)
        if hers is None or "ASK" in reply.marks:
            if hers is not None:
                hers.owed = True
            self._owed[line.i], self._asked[line.i] = line.words, time.monotonic()
        self._show_looking()
        self._out(op="done", to=line.to, **({"cut": True} if cut else {}))

    def _taken_back(self, line: Line) -> None:
        """"Never mind": nobody waits for what was promised before."""
        gone = {i for i in self._owed if i < line.i}
        for i in gone:
            del self._owed[i]
        self._dropped |= gone
        for s in [s for s in self._later if s.about & gone]:
            self._later.remove(s)
            self._add("big", s.text, shown=False)
        if gone:
            self._link.send(op="stop", lines=sorted(gone))

    def _show_looking(self) -> None:
        if self._looking != bool(self._owed):
            self._looking = not self._looking
            self._out(op="looking", on=self._looking)

    # ── the big one ──

    def _untold(self) -> list[Line]:
        busy = (self._cur.to, self._cur.line) if self._cur is not None else ()
        return [l for l in self.lines if not l.told and l not in busy]

    def _tell(self, kind: str) -> None:
        """Wake her. What she hasn't begun on she gets with this; :meth:`_linked` sees to it
        if she isn't there."""
        lines = self._untold()
        if not self._link.up or (kind != "open" and not lines and not self._owed and not self.numbers.now):
            return
        self._n += 1
        self._sent[self._n] = lines
        self.numbers.told()
        self._link.send(op="turn", n=self._n, kind=kind, lines=[l.news() for l in lines], page=bool(self.page),
                        owed=[[i, words] for i, words in self._owed.items()], numbers=self.numbers.rows(), messages=self.messages)

    def _heard(self, m: dict[str, Any]) -> None:
        if "done" in m:
            self._through(int(m["done"]), ok=m.get("ok") is True, stopped=m.get("stopped") is True)
        elif "over" in m:
            self.over("not_allowed")
        elif self.ended:
            return
        elif "say" in m:
            about = {l.i for l in self._sent.get(int(m.get("n") or 0), ()) if l.by == "them"}
            if about and about <= self._dropped:
                return
            self._spoke_at = time.monotonic()
            before = self._cur.to.i if self._cur is not None else self._i + 1
            self._later.append(Say(str(m["say"]).strip(), about, before))
            self._show_later()
        elif "page" in m:
            self.take_page(str(m["page"]), MAX_PAGE)
        elif "hint" in m:
            self.take_hint(str(m["hint"]), sum(l.by == "them" for l in self.lines))

    def _show_later(self) -> None:
        if self._cur is not None or self.ended:
            return
        later, self._later = self._later, []
        for s in later:
            text = s.text
            for l in self.lines:
                if l.by == "quick" and l.i > s.after:
                    text = quick.unsaid(text, l.words)
            pieces = [p.strip() for p in _SENTENCE.split(text) if p.strip()]
            if pieces:
                self._add("big", text, told=True)
            for p in pieces:
                self._out(op="says", text=p, later=True)

    def _through(self, n: int, *, ok: bool, stopped: bool) -> None:
        """She is done with that turn, or it came to nothing."""
        lines = self._sent.pop(n, None)
        if lines is None or stopped:           # …then a newer one has it all
            return
        for old in [x for x in self._sent if x < n]:
            del self._sent[old]
        if ok or self.ended:                   # when it is over there is no next time
            for l in lines:
                l.told = True
        mine = {l.i for l in lines} & self._owed.keys()
        for i in mine:
            del self._owed[i]
        if mine and self._spoke_at < max(self._asked[i] for i in mine) and not self.ended:
            log.warning("text: the big one said nothing about something that was owed")
            self._add("big", NOTHING if ok else BROKEN)
            self._out(op="says", text=NOTHING if ok else BROKEN, later=True)
        self._show_looking()

    async def _watch(self) -> None:
        while not self.ended:
            await asyncio.sleep(WATCH_S)
            if not self._link.up:
                if self._owed and self._cur is None and time.monotonic() - self._gone_since > GONE_S:
                    self._owed.clear()         # she still gets the words when she is back
                    self._add("big", BROKEN)
                    self._out(op="says", text=BROKEN, later=True)
                    self._show_looking()
            elif self._cur is None and not self._sent:
                asides = any(l.by == "aside" for l in self._untold())
                if self.numbers.due(other=asides):
                    self._tell("numbers" if self.numbers.new else "aside")

    # ── it is over ──

    def over(self, reason: str) -> None:
        """Nothing more is shown from here on."""
        if self.ended:
            return
        self._stop(reason)
        self._link.send(op="over")
        log.info("text: a conversation is over (%s): %d minutes, %d messages", reason,
                 round((time.time() - self._began) / 60), self.messages)
        self._finishing = asyncio.get_running_loop().create_task(self._finish())      # nobody waits for it
        self._on_over()

    def leave(self, *, begun: bool = True) -> None:
        """The console stops. Her daemon keeps the conversation for a minute, for the next one.
        Not ``begun``: it came to nothing, and the app is told why in another way."""
        if begun and not self.ended:
            self._stop("restarting")
            self._on_over()
        for t in [*self._tasks, *([self._finishing] if self._finishing is not None else [])]:
            t.cancel()

    def _stop(self, reason: str) -> None:
        cur, self._cur = self._cur, None
        self.reason = reason
        self._out(op="over", why=reason)
        if cur is not None:
            cur.task.cancel()
            if cur.line is not None:
                cur.line.cut = True
        for t in list(self._writings):
            t.cancel()
        self.forget_guidance()
        self._examples, self._about = [], ""
        self._later.clear()
        self._owed.clear()

    async def _finish(self) -> None:
        """She gets the last words, and nothing comes of it by itself."""
        until = time.monotonic() + FINISH_S
        if self._greeted:
            if self._untold():
                self._tell("over")
            while (self._untold() or self._sent) and time.monotonic() < until and not self._link.refused:
                await asyncio.sleep(WATCH_S)
            self._link.send(op="end")
            await asyncio.sleep(0)
        for t in list(self._tasks):
            t.cancel()
        self.lines.clear()
