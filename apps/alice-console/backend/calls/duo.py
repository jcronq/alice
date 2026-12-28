"""Two Alices on one call.

The quick one (:mod:`.quick`) answers at once. The big one, the normal session in
Alice's daemon, gets every turn together with what was said in her name, and guides:
she may say nothing, write the page the quick one goes by, give a hint, or have a
sentence said (``direct`` on ``bridge.sock``, alice_speaking/call_director.py). To the
caller they are one person.

What this file decides, so that no prompt has to:

* One queue for the voice. A sentence of the big one waits until nobody speaks and the
  quick one isn't about to. If it was cut off before a word was heard, it is said later.
* What the quick one promises is *owed* until the big one has said something about it.
  If she ends her turn without, the caller is told so. "Never mind" ends her turn.
* A hint is gone after two turns or a minute.
* No first sentence after two seconds, or an error: the big one answers, as on a call
  without the quick one.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from . import quick
from .answer import Answer
from .phrases import ELSEWHERE

if TYPE_CHECKING:
    from .session import Call

log = logging.getLogger("alice-console.calls")

FIRST_S = 2.0                # her first sentence has to be there by then
GAP_S = 3.0                  # …and each one after it this soon after the last
FAILURES = 2                 # after so many in a row she is left out for a while
REST_S = 60.0
HINT_TURNS, HINT_S = 2, 60.0
MAX_LINES = 80               # of the call so far, for the quick one
MAX_PAGE = 1500              # characters
POLL_S = 0.05
NOTED_S = 0.5
AT_S = 2.0                   # how long the chat may take to show a message
NOTHING = "Sorry, I couldn't find anything out about that."
OPENED = ("What they said first they said before they had heard why you call. You say that first and your answer "
          "right after it, in one breath: no greeting, nothing said twice, and only a few words if it is answered already.")
BROKEN = "Sorry, something is broken on my side, so I can't look into that right now."


@dataclass(eq=False)
class Line:
    """Something said on the call."""

    by: str                                    # them | quick | big
    words: str = ""
    turn: int = 0
    who: dict[str, str] = field(default_factory=dict)
    answer: Answer | None = None               # hers, as it is written and heard
    owed: bool = False                         # she promised something with it
    told: Any = None                           # what the big one knows of it
    posted: bool = False
    bye: bool = False                          # theirs: only a goodbye, nothing to answer
    hung_up: bool = False                      # hers: they hung up before she had finished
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
    def heard(self) -> str:
        """What the caller knows of it."""
        return self.answer.heard() if self.cut else self.text

    def news(self) -> dict[str, Any]:
        """For the big one. She knows what she wrote herself, but not that it was cut off."""
        if self.by == "them":
            return {"by": "them", "text": self.words, "speaker": self.who.get("speaker", "")}
        if self.by == "big" and not self.cut:
            return {}
        return {"by": self.by, "text": self.text, "owed": self.owed, **({"heard": self.heard} if self.cut else {})}


@dataclass(eq=False)
class Say:
    """A sentence of the big one's, waiting for its moment."""

    text: str
    id: str
    turns: set[int]
    dropped: bool = False                      # they don't want to know any more
    done: asyncio.Future = field(default_factory=lambda: asyncio.get_running_loop().create_future())

    def over(self, why: str, heard: str = "") -> None:
        if not self.done.done():
            self.done.set_result({"id": self.id, "why": why, "heard": heard})


class Duo:
    def __init__(self, call: "Call", model: str) -> None:
        self._call, self._model = call, model
        self._about = quick.about(call._deps.about_her())
        self.page, self._page_at = "", 0.0
        self._hint, self._hint_turn, self._hint_at = "", 0, 0.0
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
        self._writing = 0                      # quick answers under way
        self._keys = 0
        self._spoke_at = 0.0                   # when the big one last had something said
        self._posted_at = 0.0
        self._notes: set[asyncio.Task] = set()
        self._in_chat: set[str] = set()        # her answers that are there, or on their way
        self._failed, self._rest_until = 0, 0.0

    def start(self, first: str) -> None:
        """``first``: what she says when the call begins. Empty: they speak first (``opened``)."""
        if first:
            self.lines.append(hello := Line("quick", first))
            hello.told = hello.news()          # nothing she has to hear of
        self._call._spawn(quick.warm())
        self._call._spawn(self._say_later())

    def opened(self, a: Answer, hello: str, asked: bool) -> None:
        """She has called and says why now, after their ``hello``. ``asked``: they have
        already said something that gets an answer of its own."""
        line = Line("quick", answer=a)
        line.told = line.news()
        self._in_chat.add(a.id)                # as when they call: what she begins with isn't
        self.lines[:0] = [*([Line("them", hello, posted=True)] if hello else []), line]
        if asked:
            self._hint, self._hint_at = OPENED, time.monotonic()

    @property
    def turns(self) -> set[int]:
        """Turns the quick one has answered, or is about to."""
        return {l.turn for l in self.lines if l.by == "them"} - self.plain

    # ── they have said something ──

    def take(self, text: str, turn: int, who: dict[str, str]) -> None:
        call = self._call
        promised = call._owed & self.owed.keys()
        call._owed -= promised                 # she goes on looking into that
        about = call._overtake()
        call._owed |= promised
        line = Line("them", text, turn, who, about={k: v for k, v in about.items() if k in ("answers", "stayed")})
        self.lines.append(line)
        call._taken(text, turn, who)
        self._writing += 1
        call._spawn(self._turn(line))

    async def _turn(self, line: Line) -> None:
        call, turn = self._call, line.turn
        try:
            await call._do(await call._turns.ask("sent", turn=turn))
            reply = await self._quick(line)
        finally:
            self._writing -= 1
        if reply is None:
            self.plain.add(turn)
            await asyncio.shield(call._spawn(self._hand_over(line), call._out))
            return
        await asyncio.shield(call._spawn(self._post(line, reply), call._out))
        await asyncio.shield(reply.answer.result)    # it is still needed if the call ends now
        self._note(reply)

    async def _hand_over(self, line: Line) -> None:
        """The big one answers it herself."""
        line.posted = True
        await self._own_second()
        self._drop_older(line.turn)
        await self._call._send(line.words, line.turn, {**line.about, "before": [], "quick": self._brief(line, None)}, line.who)

    def last(self, text: str, turn: int, who: dict[str, str], *, bye: bool, cut: bool) -> None:
        """They said this and hung up; :meth:`finish` sees to it."""
        self.lines.append(Line("them", text, turn, who, bye=bye, about={"cut_off": True} if cut else {}))

    async def _quick(self, line: Line) -> Line | None:
        """Her answer, spoken while she writes it. ``None``: it's up to the big one."""
        call, turn, began = self._call, line.turn, time.monotonic()
        if began < self._rest_until:
            return None
        a = Answer(turn, uuid.uuid4().hex, call._turns.split, lambda raw: self._part(raw, turn))
        a.noted.set()
        if call._answers.get(turn) is not None or turn not in call._owed:
            a.settle("cut")                    # they have gone on already
        else:
            call._answers[turn] = a
        reply = Line("quick", turn=turn, answer=a, told=None)
        system, messages = self._prompt()
        self.lines.append(reply)
        marks: set[str] = set()
        times: dict[str, Any] = {}
        write = asyncio.create_task(self._write(a, system, messages, marks, times, began))
        try:
            await asyncio.wait({write, a.result}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            if not write.done():               # they speak, or the call is over
                write.cancel()
            await asyncio.wait({write})
        error = None if write.cancelled() else write.exception()
        if a.settled:
            self._skip.add(turn)               # what they say now goes out together with this
        elif not a.text.strip():
            self._failed += 1
            if self._failed >= FAILURES:
                self._failed, self._rest_until = 0, time.monotonic() + REST_S
            log.warning("calls: the quick one didn't answer turn %d (%s), so the big one does", turn,
                        "too slow" if isinstance(error, TimeoutError) else type(error).__name__ if error else "no words")
            a.settle("cut")
            call._answers.pop(turn, None)
            self.lines.remove(reply)
            return None
        else:
            self._failed = 0
        log.info("calls: quick %s", json.dumps({"turn": turn, **times, "marks": sorted(marks),
                                                **({"broke_off": type(error).__name__} if error else {})}))
        if "DROP" in marks:
            self._taken_back(turn)
        if "ASK" in marks:
            reply.owed = True
            self.owed[turn] = line.words
        if not a.settled:
            await call.written(a)
        if reply.owed:
            call._owed.add(turn)
        if "BYE" in marks and quick.parting(line.words) and not a.settled:
            call.end_soon()
        return reply

    async def _write(self, a: Answer, system: str, messages: list[dict[str, str]], marks: set[str],
                     times: dict[str, Any], began: float) -> None:
        def ms() -> int:
            return round((time.monotonic() - began) * 1000)

        async def deltas() -> Any:
            async for d in self._call._deps.quick(self._model, system, messages):
                times.setdefault("word_ms", ms())
                yield d

        known = [self.page, *(l.text for l in self.lines if l.by == "big")]
        loop = asyncio.get_running_loop()
        until = loop.time() + FIRST_S
        said = quick.sentences(deltas())
        while True:
            try:                               # no asyncio.timeout: the console also runs on Python 3.10
                s = await asyncio.wait_for(said.__anext__(), until - loop.time())
            except StopAsyncIteration:
                break
            except asyncio.TimeoutError:       # before 3.11 not the TimeoutError that _quick looks for
                raise TimeoutError from None
            s = quick.check(s, known=known, busy=bool(self.owed))
            marks |= s.marks
            if s.text:
                times.setdefault("sentence_ms", ms())
                if s.text != quick.INSTEAD or quick.INSTEAD not in a.text:
                    await a.feed(f"{s.text} ")
                until = loop.time() + GAP_S
        times["all_ms"] = ms()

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

    def _prompt(self) -> tuple[str, list[dict[str, str]]]:
        call, now = self._call, time.monotonic()
        turns = [l.turn for l in self.lines if l.by == "them"]
        if self._hint and (now - self._hint_at > HINT_S or sum(t > self._hint_turn for t in turns) > HINT_TURNS):
            self._hint = ""
        last = self.lines[-MAX_LINES:]
        since = max((i for i, l in enumerate(last[:-1]) if l.by == "them"), default=0)
        begun = {l.text for l in self.lines if l.by == "big" and l.cut and l.heard}      # cut off for good
        coming = [s.text for s in ([self._saying] if self._saying else []) + list(self._later)
                  if s.text.strip() not in begun]
        system = quick.prompt(quick.Known(
            name=call.who.name, about=self._about, page=self.page, page_age=now - self._page_at,
            in_chat=self.in_chat, busy_with=list(self.owed.values()), coming=coming,
            cut_off=[l.text for l in last[since:] if l.cut and l.heard and l.text not in coming], hint=self._hint))
        return system, quick.turns_of(
            ("user", f"{quick.label(call.who.name, l.who)} {l.words}") if l.by == "them"
            else ("assistant", l.heard.replace(" …", "—") if l.cut else l.text) for l in last)

    # ── what the big one is told ──

    def _brief(self, line: Line, reply: Line | None) -> dict[str, Any]:
        """What was said since she last heard of the call, and how much of it was heard."""
        lines = [l for l in self.lines if l not in (line, reply)]
        news = [(l, n) for l in lines if (n := l.news()) and n != l.told]
        told = [*news, (line, line.news()), *([(reply, reply.news())] if reply else [])]
        self._waiting[line.turn] = {"told": told, "turns": {line.turn, *self._skip, *self._waiting}}
        return {
            "answered": reply is not None, "said": reply.heard if reply else "",
            "lines": [n for _, n in news],
            "owed": list(self.owed.values()),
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
                 **({"ended": True} if ended else {}), **({"who": line.who} if line.who else {})}
        if alone:
            self._drop_older(line.turn)
        try:
            await call.deliver(line.words, client_id, about)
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

    def answers(self, a: Answer) -> None:
        """She answers by herself, as without the quick one."""
        self.began(a.turn)
        self.lines.append(Line("big", turn=a.turn, answer=a))

    # ── what the quick one said goes into the chat ──

    def _note(self, l: Line) -> None:
        t = asyncio.get_running_loop().create_task(self._noted(l))
        self._notes.add(t)                     # goes on when the call is over
        t.add_done_callback(self._notes.discard)

    async def _noted(self, l: Line) -> None:
        await asyncio.sleep(POLL_S)            # the sound has just been stopped; how far did it get?
        text = l.heard
        if not text or l.answer.id in self._in_chat:
            return
        self._in_chat.add(l.answer.id)
        self._call.said.add(l.answer.id)       # before its row can be read
        until = time.monotonic() + AT_S
        while l.turn not in self._at and time.monotonic() < until and not self._call.ended:
            await asyncio.sleep(POLL_S)
        row = {"id": l.answer.id, "text": text, "at": self._at.get(l.turn, ""), "cut": l.cut, "owed": l.owed}
        for wait in (0.0, 1.0, 3.0, 10.0):     # her daemon may be restarting
            await asyncio.sleep(wait)
            if self._call._tell(op="said", person=self._call.who.id, **row):
                if self._was_missed(l):
                    self._call._tell(op="unheard", person=self._call.who.id, at=row["at"], text=l.text, heard=l.answer.heard())
                return
        log.warning("calls: an answer isn't in the chat: her daemon doesn't listen")

    def _was_missed(self, l: Line) -> bool:
        """They hung up on an answer that the big one takes for given."""
        return (l.turn > 0 and not l.hung_up and not l.owed and l.answer.settled and not l.answer.said
                and l.answer.result.result()["why"] == "over" and not quick.parting(l.text))

    # ── the big one guides ──

    async def direct(self, at: str, r: asyncio.StreamReader, tell: Any) -> None:
        """Her turn on the message from ``at``. Lines from her daemon: ``say`` with an
        ``id``, ``page``, ``hint``, ``elsewhere`` (something is in the chat), ``end``. For
        every ``say`` it gets ``why`` it is over and what was ``heard``."""
        call = self._call
        until = time.monotonic() + 1.0
        while at not in call._ours and time.monotonic() < until and not call.ended:
            await asyncio.sleep(POLL_S)
        turn = call._ours.get(at)
        if turn is None or call.ended or turn in self.plain:
            await tell(ok=False, over=call.ended)
            return
        turns, said, ended, sorry = self.began(turn), False, False, NOTHING
        await tell(ok=True)
        reports: set[asyncio.Task] = set()

        async def report(s: Say) -> None:
            await tell(**await s.done)

        try:
            while line := await r.readline():
                m = json.loads(line)
                if "say" in m:
                    s = Say(str(m["say"]), str(m.get("id") or uuid.uuid4().hex), set(turns))
                    reports.add(asyncio.create_task(report(s)))
                    if call.ended or turns <= self._dropped:
                        s.over("over" if call.ended else "dropped")
                        continue
                    said, self._spoke_at = True, time.monotonic()
                    self._later.append(s)
                elif "page" in m:
                    self.page, self._page_at = str(m["page"]).strip()[:MAX_PAGE], time.monotonic()
                elif "hint" in m:
                    self._hint, self._hint_at = str(m["hint"]).strip()[:300], time.monotonic()
                    self._hint_turn = max((l.turn for l in self.lines), default=0)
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
        if promised and not said and self._spoke_at < asked and not self._call.ended:
            log.warning("calls: the big one said nothing about something that was promised")
            self._call.say(instead)

    def _floor_is_free(self) -> bool:
        call = self._call
        t = call._turns
        return not (self._writing or call._busy or call._over_her or t.hearing or t.onset) and t.can_speak

    async def _say_later(self) -> None:
        call = self._call
        while True:
            await asyncio.sleep(POLL_S)
            if not self._later or not self._floor_is_free():
                continue
            s = self._saying = self._later.popleft()
            self._keys -= 1
            key = self._keys                   # no turn of theirs: she speaks up by herself
            a = Answer(key, s.id, call._turns.split, lambda raw, key=key: call.say(raw, "answer", key))
            a.noted.set()
            call._answers[key] = a
            line = Line("big", turn=max(s.turns), answer=a, told={})
            self.lines.append(line)
            call.said.add(s.id)
            await a.feed(s.text)
            await a.close()
            why = (await asyncio.shield(a.result))["why"]
            await asyncio.sleep(POLL_S)        # as in _noted
            self._saying = None
            if why == "cut" and not a.heard():
                self.lines.remove(line)
                if s.dropped:
                    s.over("dropped")
                else:                          # they were quicker: after the next answer
                    self._later.appendleft(s)
                continue
            s.over(why, a.heard())

    # ── the call is over ──

    async def finish(self) -> None:
        """Everything that was said gets to the big one and into the chat."""
        for s in [*self._later, *([self._saying] if self._saying else [])]:
            s.over("over", next((l.answer.heard() for l in self.lines if l.answer is not None and l.answer.id == s.id), ""))
        self._later.clear()
        left = [l for l in self.lines if l.by == "them" and not l.posted]
        replies = {l.turn: x for l in left for x in self.lines if x.by == "quick" and x.turn == l.turn and x.turn}
        for turn, x in list(replies.items()):
            x.hung_up = not x.answer.said
            if not x.heard:                    # then it is no answer
                self.lines.remove(replies.pop(turn))
        # She gets one message, the last that isn't just a goodbye, with all that was said before.
        for l in left:
            (self._skip.add if l.bye else self._skip.discard)(l.turn)
            if l.bye:
                l.told = l.news()
        real = [l for l in left if not l.bye]
        self._skip |= {l.turn for l in real[:-1]}
        for l in left:
            await self._post(l, replies.get(l.turn), ended=True)
        for l in self.lines:
            if l.by == "quick" and l.answer is not None:
                self._note(l)
