"""Two Alices on one call.

The quick one (:mod:`.quick`) answers at once. The big one, the normal session in
Alice's daemon, gets every turn together with what was said in her name, and guides:
she may say nothing, write the page the quick one goes by, give a hint, or have a
sentence said (``direct`` on ``bridge.sock``, alice_speaking/call_director.py). To the
caller they are one person. What isn't about sound in this is in :mod:`.pair`.

What this file decides, so that no prompt has to:

* One queue for the voice. A sentence of the big one waits until nobody speaks and the
  quick one isn't about to. If it was cut off before a word was heard, it is said later.
* What the quick one promises is *owed* until the big one has said something about it.
  If she ends her turn without, the caller is told so. "Never mind" ends her turn.
* A hint is gone after two turns or a minute.
* In a pause she begins to answer (:class:`Draft`). It is used only if nothing was added:
  the same words, for the same voice, with the same knowledge.
* She may take her turn too soon. If they go on before a second of her answer was heard,
  it never was: no word of it in the chat, no promise, and their words become one message.
* What the big one wants said is said once. If the quick one had it in an answer already, it
  isn't said again, and once a sound of it was heard, it never begins anew by itself.
* When several people are there (going by their voices) she may stay silent (``QUIET:``).
  With one person she can't: then she isn't told of it, and the big one answers.
* While a book plays, what the big one has to say waits (``now``: it doesn't, and the book stops for it).
* Sounds and books (:mod:`..playing.player`) stand in the same queue. When the big one has played, paused
  or resumed something, that was what they were waiting for, and nothing is said about it.
* When private mode ends (:mod:`.private`), nothing of that time stays in what the quick one
  reads, and nothing the big one wanted said, or put on the page, for that time counts.
* No first sentence after two seconds, or an error: the big one answers, as on a call
  without the quick one.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from . import quick
from .answer import Answer, Speech, sentences
from .pair import BROKEN, FIRST_S, MAX_LINES, NOTHING, Pair, Writing, sentences_of
from .phrases import ELSEWHERE
from .private import SAID, TEXT_IT, said

if TYPE_CHECKING:
    from .session import Call

log = logging.getLogger("alice-console.calls")

STILL_S = 0.7                # …or so long after they finished, if she began before that
MAX_AHEAD = 8                # so often she begins to answer in the pauses of one turn
SOUNDS_AHEAD = 2             # sentences
SAID_S = 1.0                 # so much of an answer has to be heard, or all of it, before it counts
MAX_PAGE = 1500              # characters
COMPANY_LINES = 10           # of theirs: so many voices are looked at to know who is there
POLL_S = 0.05
NOTED_S = 0.5
OLD_S, OLD_TURNS = 90.0, 2   # what has waited for a book is no longer said after so long, or so many turns of theirs
AT_S = 2.0                   # how long the chat may take to show a message
OPENED = ("What they said first they said before they had heard why you call. You say that first and your answer "
          "right after it, in one breath: no greeting, nothing said twice, and only a few words if it is answered already.")
GREETED = ("You have said hello already. Don't greet {name} a second time: if they only say hello, too, ask what's up "
           "in two or three other words.")


@dataclass(eq=False)
class Line:
    """Something said on the call."""

    by: str                                    # them | quick | big
    words: str = ""
    turn: int = 0
    who: dict[str, str] = field(default_factory=dict)
    answer: Answer | None = None               # hers, as it is written and heard
    owed: bool = False                         # she promised something with it
    marks: set[str] = field(default_factory=set)
    joined: bool = False                       # it has become part of the next message
    stands: bool = False                       # theirs: her answer to it was heard, so it was all
    told: Any = None                           # what the big one knows of it
    posted: bool = False
    bye: bool = False                          # theirs: only a goodbye, nothing to answer
    hung_up: bool = False                      # hers: they hung up before she had finished
    private: bool = False                      # from a time of private mode
    gone: bool = False                         # …that has ended: the quick one knows nothing of it
    hidden: bool = False                       # it, or what it answers, was said in private: only the marker is written down
    since: float = field(default_factory=time.monotonic)
    about: dict[str, Any] = field(default_factory=dict)

    @property
    def text(self) -> str:
        return self.answer.text.strip() if self.answer is not None else self.words

    @property
    def cut(self) -> bool:
        return self.hung_up or (
            self.answer is not None and self.answer.settled and self.answer.result.result()["why"] == "cut")

    @property
    def broken_off(self) -> bool:
        """They spoke, or are just speaking, before she had finished."""
        return self.cut or self.answer is not None and not self.answer.settled and not self.answer.said

    @property
    def sounded(self) -> bool:
        """Something of it was heard, if only half a word."""
        return self.answer is not None and any(sp.begun for sp in self.answer.parts)

    @property
    def said(self) -> str:
        """How it stands in what the quick one reads."""
        return self.answer.heard().replace(" …", "—") if self.broken_off else self.text

    @property
    def heard(self) -> str:
        """What the caller knows of it."""
        return self.answer.heard() if self.cut else self.text

    def written(self, text: str) -> str:
        """Words of this line, as they may stand in the chat and in what the status page gets."""
        return SAID if text and (self.hidden or self.private and self.by != "them") else text

    def news(self, *, real: bool = False) -> dict[str, Any]:
        """For the big one. She knows what she wrote herself, but not that it was cut off.
        ``real``: also the words that were private."""
        w = str if real else self.written
        if self.by == "them":
            return {"by": "them", "text": w(self.words), "speaker": self.who.get("speaker", "")}
        if self.by == "big" and not self.cut:
            return {}
        return {"by": self.by, "text": w(self.text), "owed": self.owed, **({"heard": w(self.heard)} if self.cut else {})}


@dataclass
class To:
    """What the quick one answers: what she knows, and the call so far."""

    known: quick.Known
    said: list[tuple[str, str]]                # role, words
    last: Line


class Draft(Writing):
    """An answer she writes. In a pause nobody but the voice, which prepares the first
    sentences, hears of it."""

    def __init__(self, duo: "Duo", to: To) -> None:
        super().__init__()
        self.to, self._duo = to, duo
        self._sounds = asyncio.Queue()
        self.start(self._deltas())
        self._voice = asyncio.create_task(self._prepare())
        duo.drafts.add(self)

    def misses(self, to: To) -> str:
        """Why it is no answer to this. Empty: it is one."""
        mine = self.to
        if not quick.same(mine.last.words, to.last.words):
            return "went_on" if quick.begins(mine.last.words, to.last.words) else "words"
        if not quick.trusts(mine.last.who, to.last.who):
            return "voice"
        return "" if mine.known == to.known and mine.said[:-1] == to.said[:-1] else "news"

    @property
    def failed(self) -> bool:
        return self.task.done() and not self.out

    def leave(self) -> None:
        """Nobody wants the rest. It is written to the end all the same: a request that is
        broken off takes its connection with it, and the next one would have to open a new one."""
        self._voice.cancel()

    def cancel(self) -> None:
        self.leave()
        self.task.cancel()

    def _written(self, task: asyncio.Task) -> None:
        self._duo.drafts.discard(self)
        super()._written(task)

    def came(self, s: quick.Sentence) -> None:
        self._sounds.put_nowait(s)

    async def _deltas(self) -> Any:
        if self.to.known.may_text and said(self.to.last.words) == "on":
            yield TEXT_IT                      # no model decides what is said to that
            return
        async for d in self._duo._call._deps.quick(
                self._duo._model, quick.prompt(self.to.known), quick.turns_of(self.to.said)):
            self.times.setdefault("word_ms", self.ms())
            yield d

    async def _prepare(self) -> None:
        """The sound of the first sentences, split as :class:`Answer` will."""
        text, at = "", 0
        for _ in range(SOUNDS_AHEAD):
            s = quick.check(await self._sounds.get(), known=self._duo.told(), busy=bool(self._duo.owed),
                            plays=self.to.known.plays)
            text += f"{s.text} "
            items, at = await self._duo._call._turns.split(text, at, False)
            for piece in (p for i in items for p in sentences(i)):
                self._duo._call.sound_ahead(piece)


@dataclass(eq=False)
class Say:
    """A sentence of the big one's, waiting for its moment."""

    text: str
    id: str
    turns: set[int]
    after: int = 0                             # their last turn when it came: it can't be in answers up to there
    dropped: bool = False                      # they don't want to know any more
    private: bool = False
    waited: bool = False                       # for a book
    now: bool = False                          # it can't wait until a book is paused
    since: float = field(default_factory=time.monotonic)
    sound: list[Speech] = field(default_factory=list)      # no sentence, but a sound, and what is said before it
    done: asyncio.Future = field(default_factory=lambda: asyncio.get_running_loop().create_future())

    def over(self, why: str, heard: str = "") -> None:
        for sp in self.sound:
            sp.dropped = True
        if not self.done.done():
            self.done.set_result({"id": self.id, "why": why, "heard": heard})


class Duo(Pair):
    def __init__(self, call: "Call", model: str) -> None:
        super().__init__(model)
        self._call = call
        self._about = quick.about(call._deps.about_her())
        self._about_us = ""                    # in private mode: their own page
        self.tail = self.jobs = ""             # …and what they said last, and what she is working on
        self.in_chat = False
        self.lines: list[Line] = []
        self.plain: set[int] = set()           # turns the big one answers by herself
        self.owed: dict[int, str] = {}         # turn → what was asked
        self._dropped: set[int] = set()        # taken back
        self._at: dict[int, str] = {}          # turn → the time of its row in the chat
        self._waiting: dict[int, dict[str, Any]] = {}    # posted, and the big one hasn't begun on it
        self._skip: set[int] = set()           # its words went out with a later turn
        self._later: deque[Say] = deque()
        self._saying: Say | None = None
        self._writing = 0                      # quick answers that don't count yet
        self.drafts: set[Draft] = set()        # being written
        self._draft: Draft | None = None       # begun in a pause; perhaps they go on
        self._begun = 0                        # …so many for this turn
        self._thrown: dict[str, int] = {}      # …and so many for nothing: why
        self._keys = 0
        self._spoke_at = 0.0                   # when the big one last had something said
        self._posted_at = 0.0
        self._notes: set[asyncio.Task] = set()
        self._wrote: set[int] = set()          # turns with something in the chat
        self._in_chat: set[str] = set()        # her answers that are there, or on their way

    def start(self) -> None:
        for _ in range(2):                     # one that is thrown away may still be under way
            self._call._spawn(quick.warm())
        self._call._spawn(self._say_later())

    def greeted(self, hello: str) -> None:
        """They have heard her greeting. Both of her know, and it is no answer to anything."""
        self.lines.append(self._line("quick", hello, private=False, hidden=False))
        self.take_hint(GREETED.format(name=self._call.who.name), 0)

    def opened(self, a: Answer, hello: str, asked: bool) -> None:
        """She has called and says why now, after their ``hello``. ``asked``: they have
        already said something that gets an answer of its own."""
        line = self._line("quick", answer=a)
        line.told = line.news(real=True)
        self._in_chat.add(a.id)                # as when they call: what she begins with isn't
        self.lines[:0] = [*([self._line("them", hello, posted=True)] if hello else []), line]
        self.take_hint(OPENED if asked else GREETED.format(name=self._call.who.name), 0)

    def _line(self, *a: Any, **kw: Any) -> Line:
        return Line(*a, **{"private": self._call.private, "hidden": self._call.private, **kw})

    # ── private mode ──

    def go_private(self) -> None:
        self._about_us = quick.about(self._call._deps.about_us(self._call.who.id))

    def careful(self) -> bool:
        """Private mode has ended. What the quick one is shown from here on has nothing of it.
        Returns whether they are waiting for something that was promised or on its way."""
        self._throw("private")
        for d in list(self.drafts):
            d.cancel()
        self.forget_guidance()
        self.in_chat, self._about_us = False, ""
        for l in self.lines:
            l.gone |= l.private
        owed, waiting = {l.turn for l in self.lines if l.gone} & self.owed.keys(), [s for s in self._later if s.private]
        for turn in owed:
            self._release(turn)                # the words of it, too, are from then
        for s in waiting:
            self._later.remove(s)
            s.over("dropped")
        if self._saying is not None and self._saying.private:
            self._saying.dropped = True
        return bool(owed or waiting)

    @property
    def turns(self) -> set[int]:
        """Turns the quick one has answered, or is about to."""
        return {l.turn for l in self.lines if l.by == "them"} - self.plain

    # ── they have paused ──

    def ahead(self, text: str, who: dict[str, str]) -> None:
        """They may be done, with these words. She begins to answer, and nobody hears of
        it: :meth:`take` has the answer if that was all, else it is thrown away."""
        if self.rests or self._call.ended:
            return
        line, gone = self._joined(self._line("them", text, who=who))
        to = self._to([*(l for l in self.lines if l not in gone), line])
        if self._draft is not None:
            if not (why := self._draft.misses(to)):
                return
            self._throw(why)
        if self._begun < MAX_AHEAD:
            self._begun += 1
            self._draft = Draft(self, to)

    def _throw(self, why: str = "over") -> None:
        if self._draft is not None:
            self._thrown[why] = self._thrown.get(why, 0) + 1
            self._draft.leave()
            self._draft = None
            self._call.forget_ahead()

    def _joined(self, line: Line) -> tuple[Line, set[Line]]:
        """If she had taken her turn too soon and they went on before she had really said
        something, it is one message, and what she began to say never was. Which lines go?"""
        last = next((l for l in reversed(self.lines) if l.by == "them"), None)
        if last is None or last.posted or last.stands or last.gone:
            return line, set()
        a, b = last.who.get("speaker", ""), line.who.get("speaker", "")
        if a and b and a != b:                 # somebody else went on
            return line, set()
        who = line.who if b else {**last.who, **line.who}
        about = {k: True for l in (last, line) for k in l.about if k in ("stayed", "cut_off")}
        return (self._line("them", f"{last.words} {line.words}", line.turn, who, about={**line.about, **about},
                           hidden=last.hidden or line.hidden),
                {last, *(l for l in self.lines if l.by == "quick" and l.turn == last.turn and l.turn)})

    # ── they have said something ──

    def take(self, text: str, turn: int, who: dict[str, str]) -> None:
        call = self._call
        promised = call._owed & self.owed.keys()
        call._owed -= promised                 # she goes on looking into that
        about = call._overtake()
        call._owed |= promised
        line, gone = self._joined(
            self._line("them", text, turn, who, about={k: v for k, v in about.items() if k in ("answers", "stayed")},
                       hidden=turn in call._unwritten))
        for l in gone:
            l.joined = True
            self.lines.remove(l)
        self.lines.append(line)
        if line.hidden:
            call._unwritten.add(turn)
        call._taken(line.words, turn, who)
        if self._draft is not None and (why := "failed" if self._draft.failed else self._draft.misses(self._to(self.lines))):
            self._throw(why)
        times: dict[str, Any] = {"thrown": sum(self._thrown.values()), "thrown_for": self._thrown} if self._thrown else {}
        if self._begun >= MAX_AHEAD:
            times["capped"] = True
        if (draft := self._draft) is not None:
            times["ahead_ms"] = draft.ms()
        self._draft, self._thrown, self._begun = None, {}, self._begun if gone else 0
        self._writing += 1
        call._spawn(self._turn(line, draft, times))

    async def _turn(self, line: Line, draft: "Draft | None", times: dict[str, Any]) -> None:
        call, turn = self._call, line.turn
        try:
            await call._do(await call._turns.ask("sent", turn=turn))
            reply = await self._quick(line, draft, times)
            if reply is not None:
                line.stands = await self._really_said(reply)
                if line.stands and not line.joined and not call.ended:
                    self._agreed(line, reply)
        finally:
            self._writing -= 1                 # not sooner: "never mind" may be about what waits to be said
        if reply is None:
            if line.joined:
                return
            self.plain.add(turn)
            line.posted = True
            await asyncio.shield(call._spawn(self._hand_over(line), call._out))
            return
        if line.joined or call.ended:          # it is part of the next message, or finish() sees to it
            return
        if not line.stands and not reply.gone:     # somebody else spoke: what they say now goes out together with this
            self._skip.add(turn)
        await asyncio.shield(call._spawn(self._post(line, reply), call._out))
        await asyncio.shield(reply.answer.result)    # it is still needed if the call ends now
        self._note(reply)

    async def _really_said(self, reply: Line) -> bool:
        """Until then she may have spoken too soon, and nothing counts: nobody hears of
        it, and nothing is promised."""
        call, a = self._call, reply.answer
        heard, last = 0.0, time.monotonic()
        while not a.settled and heard < SAID_S:
            await asyncio.sleep(POLL_S)
            now = time.monotonic()
            if call._speaking and not call._held and not call._over_her and call._now in a.parts and call._now.begun:
                heard += now - last
            last = now
        return not a.settled or a.result.result()["why"] == "said"

    def _agreed(self, line: Line, reply: Line) -> None:
        """What her answer means, now that it was given."""
        if "DROP" in reply.marks:
            self._taken_back(line.turn)
        if "ASK" in reply.marks:
            reply.owed = True
            self.owed[line.turn] = line.words
            self._call._owed.add(line.turn)
        if "BYE" in reply.marks and quick.parting(line.words):
            self._call.end_soon()

    async def _hand_over(self, line: Line) -> None:
        """The big one answers it herself."""
        await self._own_second()
        self._drop_older(line.turn)
        await self._call._send(line.words, line.turn, {**line.about, "before": [], "quick": self._brief(line, None)}, line.who)

    def last(self, text: str, turn: int, who: dict[str, str], *, bye: bool, cut: bool) -> None:
        """They said this and hung up; :meth:`finish` sees to it."""
        line, gone = self._line("them", text, turn, who, bye=bye, about={"cut_off": True} if cut else {},
                                hidden=turn in self._call._unwritten), set()
        if not bye:
            line, gone = self._joined(line)
        if line.hidden:
            self._call._unwritten.add(turn)
        for l in gone:
            l.joined = True
            self.lines.remove(l)
        self.lines.append(line)

    async def _quick(self, line: Line, draft: "Draft | None", times: dict[str, Any]) -> Line | None:
        """Her answer, spoken while she writes it. ``None``: it's up to the big one."""
        call, turn = self._call, line.turn
        if self.rests:
            return None
        a = Answer(turn, uuid.uuid4().hex, call._turns.split, lambda raw: self._part(raw, turn),
                   private=call.private)
        a.noted.set()
        if call._answers.get(turn) is not None or turn not in call._owed:
            a.settle("cut")                    # they have gone on already
        else:
            call._answers[turn] = a
        reply = self._line("quick", turn=turn, answer=a, told=None, hidden=call.private or line.hidden)
        if line.gone:                          # it was said in private, and that is over
            reply.gone = True
            call._owed.discard(turn)
        if line.joined or line.gone:
            a.settle("cut")
            if draft is not None:
                draft.leave()
            return reply
        if draft is None:
            draft = Draft(self, self._to(self.lines[:self.lines.index(line) + 1]))
        if (t := call._times.get(turn)) is not None:
            t["begun"] = draft.began * 1000
        self.lines.insert(self.lines.index(line) + 1, reply)
        write = asyncio.create_task(self._write(a, draft, reply.marks))
        try:
            await asyncio.wait({write, a.result}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            draft.leave()
            if not write.done():               # they speak, or the call is over
                write.cancel()
            await asyncio.wait({write})
        error = None if write.cancelled() else write.exception()
        silent = "QUIET" in reply.marks
        if not a.settled and not a.text.strip() and not silent:
            self.didnt_answer()
            log.warning("calls: the quick one didn't answer turn %d (%s), so the big one does", turn,
                        "too slow" if isinstance(error, TimeoutError) else type(error).__name__ if error else "no words")
            a.settle("cut")
            call._answers.pop(turn, None)
            self.lines.remove(reply)
            return None
        if not a.settled:
            self._failed = 0
        log.info("calls: quick %s", json.dumps({"turn": turn, **draft.times, **times, "marks": sorted(reply.marks),
                                                **({"broke_off": type(error).__name__} if error else {})}))
        if not a.settled:
            if silent:                         # nothing is said, and nobody waits for anything
                self.lines.remove(reply)
                call._times.pop(turn, None)
            await call.written(a)
        return reply

    async def _write(self, a: Answer, draft: "Draft", marks: set[str]) -> None:
        """What she drafts is said, a sentence at a time."""
        until = max(draft.began + FIRST_S, time.monotonic() + STILL_S)
        async for s in sentences_of(draft, until, known=self.told(), busy=lambda: bool(self.owed),
                                    company=draft.to.known.company, said=lambda: a.text, plays=draft.to.known.plays):
            marks |= s.marks
            if s.text:
                await a.feed(f"{s.text} ")

    def told(self) -> list[str]:
        """What she has from the big one."""
        return [self.page, *(l.text for l in self.lines if l.by == "big" and not l.gone)]

    def _part(self, raw: str, turn: int) -> Any:
        if (t := self._call._times.get(turn)) is not None:
            t.setdefault("answer", time.monotonic() * 1000)
        return self._call.say(raw, "answer", turn)

    def _taken_back(self, now: int) -> None:
        """"Never mind": nobody waits for what was promised before."""
        gone = {t for t in self.owed if t < now}
        self._dropped |= gone
        for t in gone:
            self._release(t)
            if t in self._at:
                self._call._tell(op="cut", at=self._at[t])
        for s in [s for s in self._later if s.turns & gone]:
            self._later.remove(s)
            s.over("dropped")
        if self._saying is not None and self._saying.turns & gone:
            self._saying.dropped = True

    def _release(self, turn: int) -> None:
        self.owed.pop(turn, None)
        self._call._owed.discard(turn)

    # ── what the quick one sees ──

    def _to(self, lines: list[Line]) -> "To":
        """``lines``: the call so far. The last one is to be answered."""
        call, now = self._call, time.monotonic()
        lines = [l for l in lines if not l.gone or l is lines[-1]]
        hint = self.hint(sum(l.by == "them" for l in lines))
        last = lines[-MAX_LINES:]
        since = max((i for i, l in enumerate(last[:-1]) if l.by == "them"), default=0)
        begun = {l.text for l in lines if l.by == "big" and l.broken_off and l.sounded}      # cut off for good
        saying = self._saying if self._saying and (call.private or not self._saying.private) else None
        coming = [s.text for s in ([saying] if saying else []) + list(self._later)
                  if s.text and s.text.strip() not in begun]
        known = quick.Known(
            name=call.who.name, about=self._about_us if call.private and self._about_us else self._about, page=self.page, page_age=now - self._page_at,
            tail=self.tail if call.private else "", jobs=self.jobs if call.private else "",
            in_chat=self.in_chat, busy_with=list(self.owed.values()), coming=coming,
            cut_off=[l.text for l in last[since:] if l.broken_off and (l.said or l.by == "big" and l.sounded)
                     and l.text not in coming], hint=hint, company=not call.private and self._may_be_silent(lines),
            private=call.private, may_text=call.who.private and not call.private,
            audio=call.player.lately(), plays=call.player.on)
        return To(known, [
            ("user", f"{quick.label(call.who.name, l.who)} {l.words}") if l.by == "them"
            else ("assistant", l.said) for l in last], last[-1])

    @staticmethod
    def _may_be_silent(lines: list[Line]) -> bool:
        """Several people are there, and the last words don't have her name in them."""
        theirs = [l.who.get("speaker", "") for l in lines if l.by == "them"][-COMPANY_LINES:]
        return quick.company(theirs) and not re.search(r"\balice\b", lines[-1].words, re.I)

    # ── what the big one is told ──

    def _brief(self, line: Line, reply: Line | None) -> dict[str, Any]:
        """What was said since she last heard of the call, and how much of it was heard."""
        lines = [l for l in self.lines if l not in (line, reply)]
        news = [(l, n) for l in lines if (n := l.news(real=True)) and n != l.told]
        told = [*news, (line, line.news(real=True)), *([(reply, reply.news(real=True))] if reply else [])]
        owed = [SAID if t in self._call._unwritten else words for t, words in self.owed.items()]
        self._waiting[line.turn] = {"told": told, "turns": {line.turn, *self._skip, *self._waiting}}
        if any(l.private or l.hidden for l, _ in told) or SAID in owed:
            self._call._real[line.turn] = {
                "text": line.words, "answered": reply is not None, "said": reply.heard if reply else "",
                "lines": [n for _, n in news], "owed": list(self.owed.values()), "page": bool(self.page),
                "theirs": any(l.hidden for l, _ in told if l.by == "them") or SAID in owed}
        said = reply.written(reply.heard) if reply and not reply.gone else ""     # gone: it was no answer
        return {
            "answered": reply is not None, "said": said,
            **({"silent": True} if reply is not None and "QUIET" in reply.marks and not reply.text else {}),
            "lines": [l.news() for l, _ in news],
            "owed": owed,
            "page": bool(self.page) or self._call.ended,
        }

    def _drop_older(self, turn: int) -> None:
        """What she hasn't begun on goes out once more, with this turn."""
        for t in self._waiting.keys() - {turn}:
            self._skip.add(t)
            if t in self._at:
                self._call._tell(op="cut", at=self._at[t], waiting=True)

    async def _own_second(self) -> None:
        """Two messages in the chat are told apart by the second they came in."""
        while int(time.time()) == int(self._posted_at):
            await asyncio.sleep(0.02)
        self._posted_at = time.time()

    async def _post(self, line: Line, reply: Line | None, *, ended: bool = False) -> None:
        """Into the chat, and to the big one."""
        call, client_id = self._call, f"call-{uuid.uuid4().hex}"
        line.posted = True
        if self._notes:                        # first in the chat, what was said first
            await asyncio.wait(self._notes, timeout=NOTED_S)
        await self._own_second()
        call._turn_of[client_id] = line.turn
        alone = line.turn not in self._skip
        # ``hold``: only for the chat. She hears of it with what they are saying now.
        about = {"quick": self._brief(line, reply) if alone else {"hold": True}, **{k: True for k in ("stayed", "cut_off") if k in line.about},
                 **({"audio": line.about["audio"]} if "audio" in line.about else {}), **({"ended": True} if ended else {}), **({"who": line.who} if line.who else {})}
        if alone:
            self._drop_older(line.turn)
        try:
            await call.deliver(line.words, client_id, about, private=line.hidden,
                               real=call._real.get(line.turn) if alone else None)
        except Exception as e:  # noqa: BLE001
            log.warning("calls: the message didn't go through: %s", type(e).__name__)
            self._waiting.pop(line.turn, None)
            if line.turn in self.owed:
                self._release(line.turn)
                call.say(BROKEN)
            return
        if alone:
            call._tell(op="wake")

    def posted(self, at: str, turn: int) -> None:
        """Its row is in the chat."""
        self._at[turn] = at

    def began(self, turn: int) -> set[int]:
        """The big one begins on it. Which turns does that cover?"""
        w = self._waiting.pop(turn, None)
        if w is None:
            return {turn}
        for l, news in w["told"]:
            l.told = news
        for t in w["turns"]:
            self._waiting.pop(t, None)
        self._skip -= w["turns"]
        return w["turns"]

    def wrote(self, turn: int) -> None:
        """The big one has put something in the chat in her turn on this."""
        self.in_chat = True
        self._wrote.add(turn)

    def answers(self, a: Answer) -> None:
        """She answers by herself, as without the quick one."""
        self.began(a.turn)
        self.lines.append(self._line("big", turn=a.turn, answer=a, private=a.private, hidden=self._call.unwritten(a)))

    # ── what the quick one said goes into the chat ──

    def _note(self, l: Line) -> None:
        t = asyncio.get_running_loop().create_task(self._noted(l))
        self._notes.add(t)                     # goes on when the call is over
        t.add_done_callback(self._notes.discard)

    async def _noted(self, l: Line) -> None:
        await asyncio.sleep(POLL_S)            # the sound has just been stopped; how far did it get?
        text = l.written(l.heard) or ("…" if "QUIET" in l.marks else "")      # she heard it, and stayed silent
        if not text or l.answer.id in self._in_chat:
            return
        self._in_chat.add(l.answer.id)
        if text == SAID:
            self._call.words.put(l.answer.id, l.heard, "alice")
        self._call.said.add(l.answer.id)       # before its row can be read
        until = time.monotonic() + AT_S
        while l.turn not in self._at and time.monotonic() < until and not self._call.ended:
            await asyncio.sleep(POLL_S)
        row = {"id": l.answer.id, "text": text, "at": self._at.get(l.turn, ""), "cut": l.cut, "owed": l.owed}
        for wait in (0.0, 1.0, 3.0, 10.0):     # her daemon may be restarting
            await asyncio.sleep(wait)
            if self._call._tell(op="said", person=self._call.who.id, **row):
                if self._was_missed(l):
                    self._call._tell(op="unheard", person=self._call.who.id, at=row["at"], text=l.written(l.text),
                                    heard=l.written(l.answer.heard()))
                return
        log.warning("calls: an answer isn't in the chat: her daemon doesn't listen")

    def _was_missed(self, l: Line) -> bool:
        """They hung up on an answer that the big one takes for given."""
        return (l.turn > 0 and not l.hung_up and not l.owed and l.answer.settled and not l.answer.said
                and l.answer.result.result()["why"] == "over" and not quick.parting(l.text))

    def pass_on(self, text: str, turn: int, who: dict[str, str], audio: str) -> None:
        """They have said something to a sound and asked for the next one, which plays already. The big
        one hears of it, and nobody answers. ``audio``: what it was about."""
        hidden = turn in self._call._unwritten
        self.lines.append(line := self._line("them", text, turn, who, about={"audio": audio}, hidden=hidden))
        self._call._spawn(self._post(line, self._line("quick", turn=turn, marks={"QUIET"}, hidden=hidden)), self._call._out)

    # ── the big one guides ──

    async def direct(self, at: str, r: asyncio.StreamReader, tell: Any) -> None:
        """Her turn on the message from ``at``. Lines from her daemon: ``say`` with an
        ``id``, ``page``, ``hint``, ``elsewhere`` (something is in the chat), ``end``. For
        every ``say`` it gets ``why`` it is over and what was ``heard``."""
        call = self._call
        until = time.monotonic() + 1.0
        while at and at not in call._ours and time.monotonic() < until and not call.ended:
            await asyncio.sleep(POLL_S)
        turn = call._ours.get(at) if at else 0       # 0: nothing was said yet
        if turn is None or call.ended or turn in self.plain:
            await tell(ok=False, over=call.ended)
            return
        turns, said, ended, sorry = self.began(turn), False, False, NOTHING
        period = call.period if call.may_be_private(turn) else 0      # 0: a careful turn, fine at any time
        await tell(ok=True, **call.for_her(turn, bool(period)))
        reports: set[asyncio.Task] = set()

        async def report(s: Say) -> None:
            await tell(**await s.done)

        try:
            while line := await r.readline():
                m = json.loads(line)
                void = period and not (call.private and call.period == period)      # written for a time that is over
                if "say" in m:
                    s = Say(str(m["say"]), str(m.get("id") or uuid.uuid4().hex), set(turns),
                            after=max(call._answers, default=0), private=bool(period), now=m.get("now") is True)
                    reports.add(asyncio.create_task(report(s)))
                    if void or call.ended or turns <= self._dropped:
                        s.over("over" if call.ended else "dropped")
                        continue
                    said, self._spoke_at = True, time.monotonic()
                    self._later.append(s)
                elif void and ("page" in m or "hint" in m):
                    continue
                elif "page" in m:
                    self.take_page(str(m["page"]), MAX_PAGE)
                elif "hint" in m:
                    self.take_hint(str(m["hint"]), sum(l.by == "them" and not l.gone for l in self.lines))
                elif "elsewhere" in m:
                    self.in_chat, sorry = True, ELSEWHERE
                elif "end" in m:
                    ended = True
                    if not m.get("failed"):    # else the daemon tries again
                        self._through(turns, said, sorry)
        finally:
            if not ended:
                self._through(turns, said, sorry)
            for t in reports:
                t.cancel()

    def _through(self, turns: set[int], said: bool, instead: str) -> None:
        """She is done with them. Nobody is left waiting for something that won't come."""
        promised = turns & self.owed.keys()
        for t in promised:
            self._release(t)
        # She may have said it already, with something else.
        asked = max((l.since for l in self.lines if l.by == "them" and l.turn in promised), default=0.0)
        if promised and self._call.player.busy:
            log.info("calls: nothing is said about a promise: something is playing")
        elif promised and not said and self._spoke_at < asked and not self._call.ended:
            log.warning("calls: the big one said nothing about something that was promised")
            self._call.say(ELSEWHERE if turns & self._wrote else instead)

    def did(self, at: str) -> None:
        """In her turn on the message from ``at`` she has played, paused or resumed something. That
        was the answer: nobody waits for one any more."""
        self._spoke_at = time.monotonic()
        if (now := self._call._ours.get(at)) is not None:
            for t in [t for t in self.owed if t <= now]:
                self._release(t)

    def holds(self, items: list[Speech], *, at_once: bool) -> bool:
        """Is something to be heard before this? Then it waits here for its turn."""
        if not (self._later or self._saying or self._writing and not at_once):
            return False
        self._later.append(Say("", uuid.uuid4().hex, set(), private=self._call.private, sound=items))
        return True

    def _floor_is_free(self) -> bool:
        call = self._call
        t = call._turns
        return not (self._writing or call._busy or call._over_her or t.hearing or t.onset) and t.can_speak

    def _still_to_say(self, s: Say) -> bool:
        """The quick one reads what is coming, so that she doesn't say it herself. Sometimes
        she does. Then only what is left of it is said, if anything."""
        for turn, a in self._call._answers.items():
            if turn > s.after and a.parts:
                cut = a.settled and a.result.result()["why"] == "cut"
                s.text = quick.unsaid(s.text, a.heard(), a.text if cut else "")
        if not s.text:
            log.info("calls: something to be said was in an answer already")
            s.over("dropped")                  # in the chat it stands there, too
        return bool(s.text)

    async def _say_later(self) -> None:
        call = self._call
        while True:
            await asyncio.sleep(POLL_S)
            if not self._later or not self._floor_is_free():
                continue
            # Nothing that can wait interrupts a book. It is said when they speak the next time, if it is still about anything.
            s = next((s for s in self._later if s.now or s.sound or not call.player.heard), None)
            if s is None:
                for s in self._later:
                    s.waited = True
                continue
            self._later.remove(s)
            if s.sound:
                call._speech.extend(s.sound)
                call._wake.set()
                while not all(sp.over for sp in s.sound):
                    await asyncio.sleep(POLL_S)
                continue
            if not self._still_to_say(s):
                continue
            if s.waited and (time.monotonic() - s.since > OLD_S or sum(t > s.after for t in call._answers) > OLD_TURNS):
                log.info("calls: something to be said has waited too long for a book, and is only in the chat")
                s.over("late")
                continue
            self._saying = s
            self._keys -= 1
            key = self._keys                   # no turn of theirs: she speaks up by herself
            a = Answer(key, s.id, call._turns.split, lambda raw, key=key: call.say(raw, "answer", key),
                       private=s.private)
            a.noted.set()
            call._answers[key] = a
            line = self._line("big", turn=max(s.turns), answer=a, told={}, private=s.private or call.private,
                              hidden=s.private or call.private or bool(s.turns & call._unwritten))
            self.lines.append(line)
            call.said.add(s.id)
            await a.feed(s.text)
            await a.close()
            why = (await asyncio.shield(a.result))["why"]
            await asyncio.sleep(POLL_S)        # as in _noted
            self._saying = None
            if why == "cut" and not line.sounded:
                self.lines.remove(line)
                if s.dropped:
                    s.over("dropped")
                else:                          # they were quicker: after the next answer
                    self._later.appendleft(s)
                continue
            s.over(why, a.heard())

    # ── the call is over ──

    def stop(self) -> None:
        """They have hung up: what she was going to say, or only preparing, is for nobody."""
        self._throw()
        for d in list(self.drafts):
            d.cancel()

    async def finish(self) -> None:
        """Everything that was said gets to the big one and into the chat."""
        for s in [*(s for s in self._later if self._still_to_say(s)), *([self._saying] if self._saying else [])]:
            s.over("over", next((l.answer.heard() for l in self.lines if l.answer is not None and l.answer.id == s.id), ""))
        self._later.clear()
        left = [l for l in self.lines if l.by == "them" and not l.posted]
        replies = {l.turn: x for l in left for x in self.lines if x.by == "quick" and x.turn == l.turn and x.turn}
        for turn, x in list(replies.items()):
            x.hung_up = not x.answer.said
            if not x.heard:                    # then it is no answer
                self.lines.remove(replies.pop(turn))
            elif "ASK" in x.marks:             # she had begun to promise it: she writes it
                x.owed = True
                self.owed[turn] = next(l.words for l in left if l.turn == turn)
        # She gets one message, the last that isn't just a goodbye, with all that was said before.
        for l in left:
            (self._skip.add if l.bye else self._skip.discard)(l.turn)
            if l.bye:
                l.told = l.news(real=True)
        real = [l for l in left if not l.bye]
        self._skip |= {l.turn for l in real[:-1]}
        for l in left:
            await self._post(l, replies.get(l.turn), ended=True)
        for l in self.lines:
            if l.by == "quick" and l.answer is not None:
                self._note(l)
