"""A conversation by voice gets a session of its own: the slow part of her, from the first second.

On a call the quick one answers (:mod:`.call_director`), and she herself stands behind it. That
was a turn in her one session, so it waited for whatever ran there, a finished job for instance.
With ``speaking.calls.own_session`` on, a conversation has a copy of the session, made when the
line opens (:mod:`.session_fork` says what a copy is and what is kept apart).

* **It is there before anybody speaks.** Its first turn (:class:`Opening`) writes the page the
  quick one goes by.
* **It never queues.** What is said comes here straight from the watcher, past the daemon's queue.
* **A sentence joins the running turn** (:meth:`Talk.take_in`), at her next tool call, and doesn't
  end it. It only does if it is as private as that turn, and if whoever said it may hear as much.
* **At the end** it writes a short record, which goes into the session like that of any fork. The
  minutes (:mod:`.call_minutes`) are its last work, because it was there.
* **A restart**: it goes on in its own session. Its file says who, since when and which session, and has
  none of the words; they may have been private.

If it can't be, or fails twice, everything goes to the main session, as without it.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import pathlib
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Optional

from claude_agent_sdk import HookMatcher

from prompts import load as load_prompt

from . import _dispatch, home_box, note_owner, other_people, soul
from .call_answer import SAID, CallAnswer
from .call_director import Direction, private_texts
from .call_minutes import CallMinutesEvent, _call_turns_left
from .call_private import real_words, secret_note
from .internal.background_task import BackgroundTaskCompleteEvent
from .internal.surfaces import SurfaceEvent
from .retrieval import cue_query
from .session_fork import DONE, HARNESSES, RUNNING, Fork, ForkRecordEvent, ForkRunner, beside
from .transports.base import DaemonContext

if TYPE_CHECKING:
    from .calls import Calls
    from .daemon import SpeakingDaemon

log = logging.getLogger(__name__)

SETTING = "own_session"
LOOK_S = 2.0
#: So long after the last word they may ring again, and it is the same conversation.
GRACE_S = 60.0
#: The minutes aren't waited for longer than this.
MINUTES_S = 900.0
DRAIN_S = 10.0
#: So many failed turns one after the other, and the main session does the rest.
FAILURES = 2


@dataclass(eq=False)
class Talk(Fork):
    """One conversation."""

    #: Whoever is on the line is talking with this one.
    talks = True

    #: Principal id, and what they are called.
    person: str = ""
    name: str = ""
    #: Something in it was private, or she was told something private.
    private: bool = False
    #: Something was said to her in it.
    turns: int = 0
    waiting: deque = field(default_factory=deque)
    new: asyncio.Event = field(default_factory=asyncio.Event)
    view: Any = None
    task: Optional[asyncio.Task] = None
    last: float = field(default_factory=time.monotonic)
    failures: int = 0
    #: It takes nothing more.
    closing: bool = False
    #: What joined the running turn: its message, its answer, the turn's, and how much that had said.
    joined: list[tuple[SurfaceEvent, Direction, Direction, int]] = field(default_factory=list)

    @property
    def key(self) -> str:
        return f"talk:{self.handle}"

    @property
    def about(self) -> str:
        return f"a conversation by voice with {self.name}"

    @property
    def group(self) -> Optional[str]:
        return None

    def for_whom(self, _calls: "Calls") -> str:
        return self.person

    def to_json(self) -> dict[str, Any]:
        """Without any words. A record that gets lost can be written again: its session has it all."""
        return {"talk": True, **{k: getattr(self, k) for k in (
            "handle", "runs", "began", "session_id", "copies", "person", "name", "private", "turns")},
            "state": self.state if self.state != DONE else RUNNING}

    @classmethod
    def from_json(cls, doc: dict[str, Any]) -> "Talk":
        return cls(event=None, **{k: v for k, v in doc.items() if k != "talk"})


class Talks:
    """The conversations that are going on, by person."""

    def __init__(self, daemon: "SpeakingDaemon") -> None:
        self._d = daemon
        self._live: dict[str, Talk] = {}
        #: Where it failed, until that line is closed: the main session does it.
        self._given_up: set[str] = set()
        daemon._calls.on_talk = self.look

    @property
    def on(self) -> bool:
        from .calls import enabled, settings

        speaking = self._d.cfg.speaking
        return enabled(speaking) and settings(speaking).get(SETTING) is True and self._harness in HARNESSES

    @property
    def _harness(self) -> str:
        return str(self._d._model_config.speaking.harness)

    @property
    def live(self) -> list[Talk]:
        return list(self._live.values())

    # -- a line opens ------------------------------------------------------------

    def look(self) -> None:
        """Somebody is on the line, or isn't any more. Never blocks."""
        if not self.on or self._d._drain.is_set():
            return
        lines = self._open_lines()
        self._given_up &= lines
        for person in lines:
            self._open(person)

    def _open_lines(self) -> set[str]:
        out = set()
        for path in self._d._calls._folder.glob("talk-*.json"):
            with contextlib.suppress(OSError, ValueError, AttributeError):
                doc = json.loads(path.read_text())
                if "closed" not in doc:
                    out.add(str(doc.get("person")))
        return out

    def _open(self, person: str) -> Optional[Talk]:
        from .calls import allowed_people, spoken_name

        d = self._d
        if person in self._live:
            talk = self._live[person]
            return None if talk.closing else talk
        who = next((r for r in allowed_people(d.cfg.speaking, d._calls._book) if r.id == person), None)
        point, said_at = d.forks._point()
        if who is None or point is None or person in self._given_up:
            return None
        talk = Talk(f"talk-{uuid.uuid4().hex[:8]}", None, person=person, name=spoken_name(who), began=time.time())
        self._start(talk, point, said_at, opening=True)
        return talk

    def _start(self, talk: Talk, point: Optional[tuple[str, str]], said_at: int, *, opening: bool) -> None:
        d = self._d
        self._live[talk.person] = talk
        talk.state, talk.runs = RUNNING, talk.runs + 1
        d.forks._save(talk)
        d.forks.said.begin(talk.handle, said_at)
        d.events.emit("talk_session_start", handle=talk.handle, run=talk.runs, from_running_turn=d.forks._mark is not None)
        talk.task = asyncio.create_task(self._work(talk, point, opening), name=f"talk-session-{talk.handle}")

    def _view(self, talk: Talk, point: Optional[tuple[str, str]]) -> Any:
        d = self._d
        view = beside(
            d, talk, point, TalkRunner,
            # Her words go into the console's chat, and the messages are marked as read there.
            chat_status_dir=getattr(d.turn_runner, "_chat_status_dir", None),
        )
        d._calls.others.append(view._calls)
        d._calls.minutes.others.append(view._calls.minutes)
        view.turn_runner._hooks["PostToolUse"].append(HookMatcher(matcher=None, hooks=[self._join_hook(talk)]))
        return view

    # -- what comes in --------------------------------------------------------------

    def takes(self, event: Any) -> Optional[Talk]:
        """In which conversation does this belong? ``None``: in none, as always."""
        if self._d._drain.is_set():
            return None
        person = self._whose(event)
        if not person:
            return None
        if person in self._live:
            talk = self._live[person]
            return None if talk.closing else talk
        if self.on and isinstance(event, SurfaceEvent) and person in self._open_lines():
            return self._open(person)
        return None

    def _whose(self, event: Any) -> str:
        d = self._d
        if isinstance(event, SurfaceEvent):
            head = _head(event.path)
            mode = _dispatch._CHAT_VOICE_MODE.search(head)
            if not _dispatch._is_chat_surface(head) or mode is None or mode.group(1) != "call":
                return ""
            return _dispatch._chat_surface_thread(head) or d._calls.owner_id or ""
        if isinstance(event, CallMinutesEvent):
            return next((str(e["person"]) for e in d._calls.minutes._load() if e["id"] == event.entry), "")
        if isinstance(event, BackgroundTaskCompleteEvent):
            # What was begun in the conversation, while it lasts.
            return next((t.person for t in self._live.values() if event.handle in t.jobs), "")
        return ""

    def hand_in(self, event: Any) -> bool:
        """``True``: it has its turn in a conversation, and nobody else may give it one."""
        talk = self.takes(event)
        if talk is None:
            return False
        if isinstance(event, BackgroundTaskCompleteEvent):
            # The only one that isn't in a file already.
            self._d.forks._save(Fork(_job_file(event), event))
        talk.waiting.append(event)
        talk.new.set()
        return True

    # -- the conversation --------------------------------------------------------------

    async def _work(self, talk: Talk, point: Optional[tuple[str, str]], opening: bool) -> None:
        d, began = self._d, time.monotonic()
        try:
            if point is not None:
                point = await d.forks._written(point)
            if point is None and not talk.session_id:
                raise RuntimeError("there is no session to copy")
            talk.view = self._view(talk, point)
            if opening:
                await self._opening(talk)
            while (event := await self._next(talk)) is not None:
                await self._turn(talk, event)
            talk.closing = True
            await self._record(talk)
        except Exception:  # noqa: BLE001 — the main session does what is left
            log.exception("the conversation's own session %s", talk.handle)
            talk.closing, talk.problem = True, talk.problem or "something went wrong around it"
        finally:
            # Not after a cancellation: then it goes on after the restart.
            if talk.closing:
                self._close(talk)
            d.events.emit("talk_session_end", handle=talk.handle, turns=talk.turns, problem=bool(talk.problem),
                          cut_off=not talk.closing, duration_ms=int((time.monotonic() - began) * 1000))

    async def _next(self, talk: Talk) -> Any:
        """What is to be done next; ``None``: it is over."""
        while True:
            if talk.failures >= FAILURES:
                return None
            if self._d._drain.is_set():          # the process ends; it goes on after the restart
                await asyncio.Event().wait()
            if talk.waiting:
                return talk.waiting.popleft()
            if self._is_over(talk):
                return None
            talk.new.clear()
            with contextlib.suppress(asyncio.TimeoutError):
                async with asyncio.timeout(LOOK_S):     # not wait_for: in Python 3.11 that can lose a cancellation
                    await talk.new.wait()

    def _is_over(self, talk: Talk) -> bool:
        quiet, minutes = time.monotonic() - talk.last, self._d._calls.minutes
        if talk.person in self._open_lines():
            talk.last = time.monotonic()
            return False
        if quiet < GRACE_S or _call_turns_left(self._d._surface_watcher.surface_dir):
            return False
        return quiet >= MINUTES_S or not talk.turns or not minutes.wanted() or not any(
            e["person"] == talk.person and e["state"] == "waiting" for e in minutes._load())

    async def _turn(self, talk: Talk, event: Any) -> None:
        d, view = self._d, talk.view
        source = view._calls.minutes if isinstance(event, CallMinutesEvent) else d._registry.lookup(type(event))
        talk.problem = ""
        if not isinstance(event, CallMinutesEvent):
            talk.turns += 1
        try:
            await source.handle(DaemonContext(view), event)
        except Exception as exc:  # noqa: BLE001 — a handler sees to its own errors
            log.exception("a turn in a conversation's own session")
            talk.problem = talk.problem or type(exc).__name__
        self._after(talk)
        if isinstance(event, BackgroundTaskCompleteEvent):
            (d.forks.folder / f"{_job_file(event)}.json").unlink(missing_ok=True)

    def _after(self, talk: Talk) -> None:
        d = self._d
        talk.last = time.monotonic()
        talk.failures = talk.failures + 1 if talk.problem else 0
        talk.jobs = list(dict.fromkeys([*talk.jobs, *(
            h for h, meta in d._subagent_meta.items() if meta.get("by") == talk.handle)]))
        d.forks.lock.release(talk.handle)
        self._settle_joined(talk)
        d.forks._save(talk)

    async def _opening(self, talk: Talk) -> None:
        """Nobody has said anything yet: what will the quick one need to know?"""
        d, view = self._d, talk.view
        a = Opening(person=talk.person, bridge=d._calls._folder / "bridge.sock", chat_log=None, at="", owed=False,
                    thread=None, private=private_texts(d._calls._chat_dir(), d._calls._turn_log))
        view._calls.direct_as(a, talk.person)
        await a.open()
        if not a.taken:                          # without the quick one there is no page
            a.close()
            return
        ctx = DaemonContext(view)
        view._current_turn_kind = "surface"
        view._calls.answering(a)
        turn_id = uuid.uuid4().hex[:12]
        note_owner.expect(ctx, turn_id, d.forks.noted(talk), readers=(talk.person,) if a.private else None)
        try:
            await view._run_turn(
                load_prompt("speaking.turn.opening", name=talk.name, private=a.private),
                turn_id=turn_id, outbound_recipient=None, voice_mode="call", on_call=a,
                **soul.kwargs(ctx, soul.PUBLIC if not a.private else soul.Audience(
                    "person", talk.person, cue_query.may_see_chat(
                        ctx, None if talk.person == d._calls.owner_id else talk.person))),
                **other_people.kwargs(d.forks.other(talk)),
                **home_box.kwargs(ctx, home_box.for_person, talk.person, "calls"),
            )
        except Exception as exc:  # noqa: BLE001 — they are talking already; the next turn may work
            log.exception("the first page of a conversation")
            talk.problem = type(exc).__name__
        finally:
            view._current_turn_kind = None
            a.close(failed=bool(talk.problem))
            view._calls.answering(None)
            self._after(talk)

    # -- a sentence joins the running turn ------------------------------------------------

    def _join_hook(self, talk: Talk) -> Any:
        async def hook(input_data: dict[str, Any], _tool_use_id: Any, _context: Any) -> dict[str, Any]:
            blocks = []
            if not input_data.get("agent_id"):
                while talk.waiting and (text := await self.take_in(talk, talk.waiting[0])):
                    blocks.append(text)
            return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": "\n\n".join(blocks)}
                    } if blocks else {}

        return hook

    async def take_in(self, talk: Talk, event: Any) -> str:
        """Put this into the turn that is running: the text for it. ``""``: it gets a turn of its own."""
        view = talk.view
        calls, a = view._calls, view._calls._answering
        if not isinstance(event, SurfaceEvent) or not isinstance(a, Direction) or not a.taken or a.stopped.is_set():
            return ""
        try:
            body = event.path.read_text()
        except OSError:
            return ""
        head = body.split("\n---", 1)[0]
        quick, at = _dispatch._CHAT_QUICK.search(head), _dispatch._chat_message_at(body)
        if quick is None or _dispatch._CHAT_CALL_OVER.search(head) or calls.taken_over(at):
            return ""
        ctx, thread = DaemonContext(view), _dispatch._chat_surface_thread(body)
        chat = dict(status_dir=calls._chat_dir(), message_at=at, thread=thread, voice_mode=None if a.private else "call")

        def may_hear_less(said: str = "") -> bool:
            """Does that turn know more than this voice may hear?"""
            query = cue_query.for_chat_surface(ctx, **chat, said=said)
            return view._turn_may_search and (query is None or query.stranger)

        hidden = SAID in body                    # then only the console knows what they said
        if not hidden and may_hear_less():
            return ""
        if view._turn_audience is not None and soul.for_chat_surface(ctx, **chat) != view._turn_audience:
            return ""
        if not set(note_owner.chat_readers(ctx, body, thread, alone=a.private)) <= set(view.noted.readers):
            return ""                            # somebody else would hear what she has looked up
        if view.home_box.on and not view._turn_whose.same(home_box.for_chat(ctx, body=body, thread=thread)):
            return ""                            # one turn, one person
        b = await calls.hear(at, thread, calls._chat_dir(), quick.group(1))
        if not b.taken or (b.private, b.wordless) != (a.private, a.wordless) or a.private_over:
            return ""                            # ``b`` is kept, and its own turn goes on with it
        real = b.real or b.theirs
        if hidden and may_hear_less(str(real.get("text") or "")):
            return ""
        if not talk.waiting or talk.waiting[0] is not event:
            return ""
        talk.waiting.popleft()
        calls.take_ready(at)
        talk.joined.append((event, b, a, a.says))
        talk.turns += 1                          # also if it joined the first page, and nothing more was said
        a.takes_in(b)
        view._turn_other = other_people.joined(
            view._turn_other, other_people.for_chat(ctx, thread=thread, status_dir=calls._chat_dir()))
        note_owner.joined(ctx, [event], alone=a.private)
        view.turn_runner.mark_chat_read(at)
        self._d.events.emit("talk_session_joined", handle=talk.handle, surface_id=event.path.name)
        return load_prompt(
            "speaking.turn.joined", body=_dispatch._as_typed_in_console(ctx, body), owed=quick.group(1) == "owed",
            real="\n".join(filter(None, (real_words(real), secret_note(ctx, real, thread)))) if b.wordless and real else "",
        ).strip()

    def _settle_joined(self, talk: Talk) -> None:
        joined, talk.joined = talk.joined, []
        watcher = self._d._surface_watcher
        for event, b, a, said in reversed(joined):
            # Promised, and she said nothing any more: then it gets a turn of its own after all.
            left = bool(talk.problem) or a.stopped.is_set() or b._owed and a.says == said
            talk.view._calls.answered(b, b.thread, failed=left)      # …and the console may forget the words
            if left:                             # nobody has dealt with it
                talk.waiting.appendleft(event)
                continue
            if event.path.is_file():
                with contextlib.suppress(OSError):
                    watcher.archive_unresolved(event.path, "answered by voice, in the turn that was running")
            watcher.release(event.path)

    # -- the end ------------------------------------------------------------------------------

    async def _record(self, talk: Talk) -> None:
        if not talk.turns or talk.failures:
            return
        ctx, talk.words, calls = DaemonContext(talk.view), "", talk.view._calls
        if talk.private:                         # what she does in it leaves no words either
            a = CallAnswer(bridge=calls._folder / "bridge.sock", chat_log=None, at="")
            a.discreet = True
            calls.answering(a)
        turn_id = uuid.uuid4().hex[:12]
        note_owner.expect(ctx, turn_id, self._d.forks.noted(talk))
        try:
            await talk.view._run_turn(
                load_prompt("speaking.talk_record", name=talk.name), turn_id=turn_id,
                outbound_recipient=None, silent=True, **soul.kwargs(ctx, soul.NOBODY),
                **other_people.kwargs(self._d.forks.other(talk)),
                **home_box.kwargs(ctx, home_box.for_person, talk.person, "calls"),
            )
        finally:
            calls.answering(None)
        if talk.private:
            self._d._calls.private.keep(talk.words)

    def _close(self, talk: Talk) -> None:
        d = self._d
        self._live.pop(talk.person, None)
        talk.sent = [(x.to, str(x)) for x in d.forks.said.by(talk.handle)]
        talk.jobs = [f"`{h}` ({m.get('description')})" for h in talk.jobs if (m := d._subagent_meta.get(h))]
        d.forks.said.end(talk.handle)
        d.forks.lock.release(talk.handle)
        if talk.view is not None:
            d.privacy.back(talk.view.privacy)
            with contextlib.suppress(ValueError):
                d._calls.others.remove(talk.view._calls)
                d._calls.minutes.others.remove(talk.view._calls.minutes)
        for event in talk.waiting:
            d._queue.put_nowait(event)
        talk.waiting.clear()
        if talk.problem or talk.failures:
            self._given_up.add(talk.person)
        if not talk.turns:
            return d.forks._forget(talk)
        talk.state, talk.ended = DONE, time.time()
        d.forks._records.append(talk)
        d._queue.put_nowait(ForkRecordEvent())

    # -- beginning and end of the process --------------------------------------------------------

    def recover(self, doc: dict[str, Any]) -> None:
        """One that a restart cut off. The line may still be open: it goes on in its own session."""
        talk = Talk.from_json(doc)
        if not talk.session_id or talk.person in self._live or self._harness not in HARNESSES:
            return self._d.forks._forget(talk)
        if talk.runs >= 5:                       # something about it ends the process every time
            talk.problem, talk.closing, talk.turns = "it was cut off again and again", True, max(talk.turns, 1)
            return self._close(talk)
        self._start(talk, None, self._d.forks.said.now(), opening=False)

    async def drain(self, limit: float = DRAIN_S) -> None:
        tasks = {t.task for t in self._live.values() if t.task is not None and not t.task.done()}
        until = time.monotonic() + limit
        while tasks and time.monotonic() < until and any(t.view is not None and t.view._live_turns for t in self._live.values()):
            await asyncio.sleep(0.05)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=3.0)


class Opening(Direction):
    """The page before the first word. No message to answer, and nobody to be spoken to yet."""

    def __init__(self, *, person: str, **about: Any) -> None:
        super().__init__(**about)
        self.more = {"opening": True, "person": person}
        self._first: Optional[Direction] = None

    def takes_in(self, other: Direction) -> None:
        super().takes_in(other)
        self._first = other

    def _speak(self, text: str, *, now: bool = False) -> None:
        """They have begun to speak meanwhile, so it is part of the answer to that."""
        if self._first is not None:
            self._first._speak(text, now=now)
        else:
            log.info("calls: something to be said before the first word was left out")


class TalkRunner(ForkRunner):
    """Turn after turn in the conversation's own session."""

    def _frame(self) -> str:
        if self._fork.runs > 1 and not self._told:
            text = load_prompt("speaking.talk", handle=self._fork.handle, name=self._fork.name, again=True)
        elif self._copies:
            text = load_prompt("speaking.talk", handle=self._fork.handle, name=self._fork.name, again=False)
        else:
            return ""
        self._told = True
        return text

    _told = False

    async def run_turn(self, prompt: str, **kw: Any) -> str:
        on_call = kw.get("on_call")
        self._fork.private = self._fork.private or getattr(on_call, "wordless", False)
        return await super().run_turn(prompt, **kw)

    async def _run_kernel(self, kernel: Any, prompt: str, spec: Any, handlers: list) -> Any:
        result = await super()._run_kernel(kernel, prompt, spec, handlers)
        if result.error == "interrupted":        # they said more: that is no failure
            self._fork.problem = ""
        return result

    def begin_chat_status(self, _turn_id: str, _message_at: str = "") -> None:
        """The "thinking" sign in the chat is the main session's."""
        self.mark_chat_read(_message_at)


def _head(path: pathlib.Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")[:4096].split("\n---", 1)[0] + "\n---\n"
    except OSError:
        return ""


def _job_file(event: BackgroundTaskCompleteEvent) -> str:
    return f"fork-of-{event.handle}"


__all__ = ["Opening", "Talk", "Talks", "TalkRunner"]
