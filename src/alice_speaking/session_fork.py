"""A finished job, or a thought of hers, gets a copy of her session instead of the session.

She has one live session, and everything used to stand in one queue: while she reviewed a
worker's result for ten minutes, whoever wrote to her waited. With ``speaking.session_fork``
on, such a turn runs in a **fork**: a copy of the session as it was after its last finished
turn. It knows all she knows, works beside the session, and at its end hands back a short
**record**, which goes into the session as one message. That is the only way back.

What a turn carries used to be the daemon's (whom it answers, who may read it, what it may
look up). A fork gets a daemon of its own for that, :func:`beside`: a shallow copy with these
fields empty. Everything else is the same object: chats, queues, address book, settings. So a
fork's turn goes through the very same code and checks as before, and can do no more.

* **Only one of her talks** (:mod:`.only_informs`): a fork reaches nobody. What it wants said
  stands in its record (:attr:`Fork.tell`), and the session says it, or doesn't.
* **Who sees the record** (:meth:`Forks.brief`): it joins a turn only if the one person who
  reads that turn is the one the work was for. Otherwise it gets a turn of its own, in a pause
  if somebody is talking with her by voice (:meth:`Forks._until_a_pause`).
* **Said twice**: :mod:`.said`. **Merge, deploy, reload**: :mod:`.one_at_a_time`.
* **Steering**: a fork is in ``list_workers``, and ``steer_worker`` reaches it.
* **Nothing gets lost** (:class:`Fork`, one file each, until the record is in the session):
  a fork that fails hands its work to the main session, with what it had done. One that a
  restart cuts off goes on after it in its own session; the second time the main session
  takes it.
* **No copies left behind** (:meth:`Forks._delete_copy`): a fork's session is as large as hers.

One fork at a time: the next one waits. Nothing forks while there is no session to copy.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import dataclasses
import functools
import json
import logging
import os
import pathlib
import re
import shutil
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, ClassVar, Optional

from claude_agent_sdk import HookMatcher

from core import send_log
from core.kernel import KernelResult, KernelSpec, NullHandler, SystemEvent
from core.note_fields import NoteFields
from core.turn_failure import OUTAGES
from prompts import load as load_prompt

from . import context_rewind, note_owner, only_informs, other_people, soul, text_talk
from .call_answer import SAID
from .call_private import JOB
from .internal import activity as activity_module
from .internal.background_task import BackgroundTaskCompleteEvent, job_from_json, job_to_json
from .internal.open_jobs import CUT_OFF
from .internal.surfaces import SurfaceEvent
from .one_at_a_time import MAIN, Lock
from .only_informs import Tell
from .pipeline.compaction import CompactionTrigger
from .pipeline.handlers import CompactionArmer, SessionHandler
from .said import Said
from .signal_group import parse_group_address
from .transports.base import ChannelRef, DaemonContext
from .turn_runner import SPEAKING_TURN_ENV, TurnRunner

if TYPE_CHECKING:
    from .daemon import SpeakingDaemon

log = logging.getLogger(__name__)

SETTING = "session_fork"
#: What a job is called that was begun in a private conversation.
PRIVATE_JOBS = frozenset({JOB, text_talk.JOB})
#: Those that can copy a session (:attr:`core.kernel.KernelSpec.fork`).
HARNESSES = frozenset({"claude-code", "pi-mono"})
#: A restart waits this long for a running fork, then cuts it off. It goes on afterwards.
DRAIN_S = 20.0
#: So often a restart may cut a fork off before the main session takes over.
MAX_RUNS = 2
#: A record whose turn failed is tried again after this.
AGAIN_S = 60.0
#: …and the longer the oftener it failed, up to this.
AGAIN_MOST_S = 3600.0
#: In a conversation by voice a record waits until nobody has spoken for so long.
PAUSE_S = 10.0
#: A record that was in so many turns that failed is set aside: maybe it is the reason.
FAILURES = 2
#: Where to, within the folder, and how long it stays there.
ASIDE = "set-aside"
KEEP_ASIDE_S = 14 * 86400
#: Something urgent, or a record that has waited for ``PATIENCE_S``, takes a shorter pause.
SHORT_PAUSE_S = 2.0
PATIENCE_S = 180.0
#: So long after the last word a conversation by voice may be going on.
TALKING_S = 180.0
KEEP_STEPS = 12
MAX_WORDS = 2500
#: What people wrote and she hasn't answered, or a call: the main session's.
_PEOPLES_SURFACES = frozenset(
    {"status-chat", "cut-off-requests", "mid-turn-recovered", "mid-turn-recovered-summary", "call-not-answered"}
)
_SESSION_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_TYPE = re.compile(r"^type:\s*[\"']?([\w-]+)", re.M)

WAITING, RUNNING, DONE = "waiting", "running", "done"
#: The record is in the session, but a copy couldn't be deleted yet.
OVER = "over"


def idle_turn_state() -> dict[str, Any]:
    """The daemon's fields that belong to a turn, as they are when none is running."""
    return {
        "_turn_did_send": False,
        "_turn_may_look_up": False,
        "_turn_may_search": False,
        "_turn_began_with": None,
        "_turn_audience": None,
        "_turn_other": None,
        "_turn_last_outbound": None,
        "_turn_reacted_ts": None,
        "_turn_unanswered_ask": False,
        "_turn_rang_them": False,
        "_turn_inbound": [],
        "_turn_voice": None,
        "_turn_preface": "",
        "_react_target": None,
        "_current_turn_kind": None,
        "_current_turn_is_status_chat": False,
        "_current_turn_replied": False,
        "_current_reply_channel": None,
        "_current_group_acl": None,
        "_current_principal_display_name": None,
        "_current_a2a_peer_inbox": None,
        "_activity_origin": None,
        "_pi_steer": None,
        "_live_turns": 0,
        "_emergency_bypass": False,
    }


@dataclass(eq=False)
class Fork:
    """One piece of work and how far it got. On disk until its record is in the session."""

    #: Does it talk to people itself? Only a conversation's own session does (:mod:`.talk_session`).
    talks: ClassVar[bool] = False

    handle: str
    event: Any
    state: str = WAITING
    #: The type of a thought. Its file is gone when its record is there.
    kind: str = ""
    #: Runs that began.
    runs: int = 0
    began: float = 0.0
    ended: float = 0.0
    #: The fork's own session, once it has one.
    session_id: str = ""
    #: Every session it ever had, itself the last one: files to delete once it is over.
    copies: list[str] = field(default_factory=list)
    steps: list[str] = field(default_factory=list)
    #: Its last text.
    words: str = ""
    #: Why it ended before its time, else ``""``.
    problem: str = ""
    sent: list[tuple[str, str]] = field(default_factory=list)
    #: Held back, and then never sent: to whom, and what.
    unsent: dict[str, str] = field(default_factory=dict)
    #: What it thinks somebody should hear. It is up to the main session.
    tell: list[Tell] = field(default_factory=list)
    #: So often its record was in a turn of the main session that broke off,
    given: int = 0
    #: turns with it that failed (an outage of the model doesn't count),
    failed: int = 0
    #: and what that had told whom by then.
    told: list[tuple[str, str]] = field(default_factory=list)
    jobs: list[str] = field(default_factory=list)
    late: list[str] = field(default_factory=list)

    @property
    def key(self) -> str:
        """The same for the same piece of work, also when it comes in again."""
        return f"surface:{self.event.path.name}" if isinstance(self.event, SurfaceEvent) else f"job:{self.event.handle}"

    @property
    def about(self) -> str:
        if isinstance(self.event, SurfaceEvent):
            return f"a thought of yours, `{self.event.path.name}`"
        return f"the finished background job `{self.event.handle}` ({self.event.description!r})"

    @property
    def group(self) -> Optional[str]:
        channel = getattr(self.event, "channel", None)
        return parse_group_address(channel.address) if channel is not None and channel.transport == "signal" else None

    def for_whom(self, calls: Any) -> str:
        """Principal id of whom the work was for. ``""``: a group, or not known."""
        if isinstance(self.event, SurfaceEvent):
            return calls.owner_id or ""
        if self.group is not None or self.event.asked_by is None:
            return ""
        return self.event.asked_by or calls.owner_id or ""

    def steps_text(self) -> str:
        return "\n".join(f"- {s}" for s in self.steps) or "- nothing yet"

    def to_json(self) -> dict[str, Any]:
        doc = {f.name: getattr(self, f.name) for f in dataclasses.fields(self) if f.name != "event"}
        doc["tell"] = [dataclasses.asdict(t) for t in self.tell]
        if not self.failed:
            del doc["failed"]           # an older version can read it, too
        if isinstance(self.event, SurfaceEvent):
            return doc | {"surface": str(self.event.path)}
        job = job_to_json(self.event)
        if self.event.description in PRIVATE_JOBS:
            # Begun in a private conversation: nothing of it stands on the disk. After a restart its
            # own session still has it; if it had none yet, she knows that there was something.
            job["result_text"] = SAID
            doc |= {"steps": [], "words": "", "late": [], "unsent": {}, "sent": [(to, SAID) for to, _ in self.sent],
                    "tell": [dataclasses.asdict(Tell(t.to, SAID, t.when)) for t in self.tell],
                    "told": [(to, SAID) for to, _ in self.told]}
        return doc | {"job": job}

    @classmethod
    def from_json(cls, doc: dict[str, Any]) -> "Fork":
        event: Any
        if "surface" in doc:
            event = SurfaceEvent(path=pathlib.Path(doc.pop("surface")))
        else:
            event = job_from_json(doc.pop("job"))
        doc["sent"] = [tuple(x) for x in doc.get("sent", ())]
        doc["told"] = [tuple(x) for x in doc.get("told", ())]
        doc["tell"] = [Tell(**t) for t in doc.get("tell", ())]
        return cls(event=event, **doc)


@dataclass(frozen=True)
class ForkRecordEvent:
    """There is a record that hasn't joined a turn yet."""


class Forks:
    """All forks of one daemon, and what comes back from them."""

    name = "session_forks"
    event_type = ForkRecordEvent

    def __init__(self, daemon: "SpeakingDaemon", folder: pathlib.Path) -> None:
        self._d = daemon
        self.folder = folder
        self.said = Said()
        self.lock = Lock()
        self._waiting: deque[Fork] = deque()
        self.running: Optional[Fork] = None
        self._task: Optional[asyncio.Task] = None
        #: Work that a fork didn't finish, by :attr:`Fork.key`.
        self._left: dict[str, Fork] = {}
        self._records: list[Fork] = []
        #: Records the running main turn has in its prompt.
        self._taken: list[Fork] = []
        self._told_of: set[str] = set()
        #: The next look at records that wait.
        self._look: Optional[asyncio.TimerHandle] = None
        #: While a turn runs in the main session: where the turn before it ended.
        self._mark: Optional[tuple[Optional[tuple[str, str]], int]] = None

    # -- the switch --------------------------------------------------------

    @property
    def on(self) -> bool:
        return self._d.cfg.speaking.get(SETTING) is True and self._harness in HARNESSES

    @property
    def active(self) -> bool:
        """Two of her may be at work, or just were."""
        return self.on or self.running is not None or bool(self._d.talks.live)

    @property
    def _harness(self) -> str:
        return str(self._d._model_config.speaking.harness)

    # -- where to fork -------------------------------------------------------

    def turn_begins(self) -> None:
        """In the main session. What it adds from now on isn't finished."""
        self._mark = (self._end_of_session(), self.said.now()) if self.on or self._d.talks.on else None

    def _end_of_session(self) -> Optional[tuple[str, str]]:
        """``(session id, last finished entry)``, or ``None`` if there is nothing to copy."""
        sid = self._d.session_id
        end = self._d.turn_runner.last_entry
        if end is not None and end[0] == sid:
            return end
        store = self._store()
        path = store.path(sid) if sid and store is not None else None
        if path is None:
            return None
        claude = store.kind == "claude-code"
        try:
            last = context_rewind._last_matching(
                path, lambda e: store.is_message(e) and (not claude or e.get("type") == "assistant")
            )
        except OSError:
            return None
        return (sid, store.entry_id(last)) if last else None

    async def _written(self, point: tuple[str, str]) -> Optional[tuple[str, str]]:
        """``point`` once it can be copied: Claude Code writes the end of a turn into its file
        a moment after telling us."""
        store = self._store()
        for _ in range(20):
            path = store.path(point[0])
            with contextlib.suppress(OSError):
                if path is not None and context_rewind._last_matching(
                    path, lambda e: store.is_message(e) and store.entry_id(e) == point[1]
                ):
                    return point
            await asyncio.sleep(0.1)
        return None

    def _store(self) -> Any:
        return context_rewind.store_for_harness(self._harness, skills_cwd=self._d._skills_cwd)

    def _point(self) -> tuple[Optional[tuple[str, str]], int]:
        return self._mark or (self._end_of_session(), self.said.now())

    # -- work coming in --------------------------------------------------------

    def takes(self, event: Any) -> bool:
        """Does this run in a fork? No: it has its turn in the main session, as always."""
        if not self.on or not _may_fork(event):
            return False
        left = self._left.get(Fork("", event).key)
        if left is not None and (left.problem or left.runs >= MAX_RUNS):
            return False
        return bool(left is not None and left.session_id) or self._point()[0] is not None

    def submit(self, event: Any) -> None:
        fork = self._left.pop(Fork("", event).key, None) or Fork(f"fork-{uuid.uuid4().hex[:8]}", event)
        fork.event, fork.state, fork.kind = event, WAITING, next(iter(_types(event)), "")
        self._save(fork)
        self._waiting.append(fork)
        if not self._d._drain.is_set() and (self._task is None or self._task.done()):
            self._task = asyncio.create_task(self._work(), name="session-forks")

    async def _work(self) -> None:
        while self._waiting and not self._d._drain.is_set():
            fork = self._waiting.popleft()
            try:
                await self._run(fork)
            except Exception:  # noqa: BLE001 — the next one has its turn
                log.exception("fork %s", fork.handle)
                await self._to_main(fork, "something went wrong around it")

    async def _run(self, fork: Fork) -> None:
        d = self._d
        point, said_at = self._point()
        point = await self._written(point) if point is not None else None
        source = d._registry.lookup(type(fork.event))
        if source is None or (point is None and not fork.session_id):
            return await self._to_main(fork, "")
        fork.state, fork.runs, fork.began = RUNNING, fork.runs + 1, fork.began or time.time()
        self._save(fork)
        self.running = fork
        self.said.begin(fork.handle, said_at)
        began = time.monotonic()
        d._subagent_meta[fork.handle] = {
            "handle": fork.handle, "description": f"a copy of yourself, on {fork.about}",
            "principal": "", "started_at": time.time(), "steerable": self._open_inbox(fork),
            "other": other.person if (other := self.other(fork)) is not None else None,
        }
        d.events.emit("session_fork_start", handle=fork.handle, work=fork.key, run=fork.runs,
                      from_running_turn=self._mark is not None)
        cut_off, view = False, None
        try:
            view = beside(d, fork, point)
            await source.handle(DaemonContext(view), fork.event)
        except asyncio.CancelledError:
            cut_off = True
            raise
        finally:
            fork.sent += [(x.to, str(x)) for x in self.said.by(fork.handle)]
            fork.jobs = [
                f"`{h}` ({meta.get('description')})" for h, meta in d._subagent_meta.items() if meta.get("by") == fork.handle
            ]
            fork.late = [str(m.get("text") or "") for m in d._close_bg_steering(fork.handle)]
            self.said.end(fork.handle)
            self.lock.release(fork.handle)
            self.running = None
            if view is not None:
                d.privacy.back(view.privacy)
            d.events.emit(
                "session_fork_end", handle=fork.handle, problem=fork.problem, cut_off=cut_off,
                duration_ms=int((time.monotonic() - began) * 1000), steps=len(fork.steps), tell=len(fork.tell),
            )
            if cut_off:
                self._save(fork)
        if not view.turn_runner.ran:
            return self._forget(fork)        # somebody has dealt with it meanwhile: there was no turn
        if fork.problem:
            return await self._to_main(fork, fork.problem)
        await self._done(fork)

    def wants_to_tell(self, fork: Fork, to: str, text: str) -> None:
        """It tried to say this itself. That counts if it doesn't put it better in its record."""
        tell = Tell(to, text.strip()[:MAX_WORDS], "")
        if tell not in fork.tell:
            fork.tell.append(tell)
            self._save(fork)

    async def _done(self, fork: Fork) -> None:
        fork.words, tell = only_informs.read(fork.words)
        fork.tell = tell or fork.tell
        fork.state, fork.ended = DONE, time.time()
        self._save(fork)
        self._records.append(fork)
        await self._d._queue.put(ForkRecordEvent())

    async def _to_main(self, fork: Fork, problem: str) -> None:
        """The main session does it, and hears what was done already."""
        fork.problem = problem
        self._save(fork)
        if isinstance(fork.event, SurfaceEvent):
            if not fork.event.path.is_file():
                return await self._done(fork)            # settled, only the end is missing
        self._left[fork.key] = fork
        if isinstance(fork.event, SurfaceEvent) and not self._d._surface_watcher.has_out(fork.event.path):
            self._d._surface_watcher.wake()              # its turn put it back, and it is found again
            return
        await self._d._queue.put(fork.event)

    # -- work a fork didn't finish -----------------------------------------------

    def hand_over(self, event: Any) -> str:
        """The main session begins on ``event``: what a fork had done of it, for the prompt."""
        fork = self._left.get(Fork("", event).key) if _may_fork(event) else None
        if fork is None or not fork.runs:
            return ""
        why = f" ended before its time ({fork.problem})" if fork.problem else " was cut off by a restart"
        sent = "".join(f"\n- it sent to {to}, {line}" for to, line in fork.sent)
        sent += "".join(f"\n- it wanted this to be said, and nobody has heard it: {t}" for t in fork.tell)
        return (
            f"[Begun already] A copy of you, `{fork.handle}`, was at work on what follows and{why}. It is up to you "
            f"now. Its last steps:\n{fork.steps_text()}{sent}\nWhether the last one went through isn't known. Look what "
            "is already done before you do anything again.\n\n"
        )

    def handed_over(self, event: Any) -> None:
        """…and is through with it."""
        if _may_fork(event) and (fork := self._left.pop(Fork("", event).key, None)) is not None:
            self._forget(fork)

    # -- records -------------------------------------------------------------------

    def brief(self, *, voice: bool = False) -> str:
        """What the main turn that begins, or goes on, should know first."""
        d, out = self._d, []
        reader = self._reader(voice)
        if reader:
            # Not into an answer she is speaking: it waits for a pause.
            mine = [] if voice else [f for f in self._records if self._person(f) == reader]
            out += [self._take(f) for f in mine]
            fork = self.running
            if fork is not None and fork.handle not in self._told_of and self._person(fork) == reader:
                self._told_of.add(fork.handle)
                out.append(f"[A copy of you is at work beside you: `{fork.handle}`, on {fork.about}. It talks to nobody. You get its "
                           "record when it is through, and what is to be said is up to you. If a message changes what it should do, tell it with steer_worker; "
                           "don't do its work yourself.]")
            for talk in d.talks.live:
                if talk.person == reader and talk.handle not in self._told_of:
                    self._told_of.add(talk.handle)
                    out.append(f"[{talk.name} is talking with you by voice right now: a copy of you is in that conversation, and "
                               "you get its record afterwards. Answer what they write, and nothing of what they say there.]")
        channel = d._current_reply_channel
        to = self.who(channel) if d._current_group_acl is not None and channel is not None else reader
        if to and (news := self.said.news(MAIN, to)):
            out.append("[The copy of you has just told the same person:\n" + "\n".join(f"- {x}" for x in news) + "]")
        return "\n\n".join(out)

    def _reader(self, voice: bool) -> str:
        """Principal id if this main turn is read by one person and nobody else."""
        d = self._d
        if d._current_group_acl is not None:
            return ""
        asker = d._calls.asker or ""
        audience = d._turn_audience
        if audience is not None:
            return asker if audience.kind == "person" and audience.person == asker else ""
        return "" if voice and not d._calls.private_turn else asker

    def _person(self, fork: Fork) -> str:
        return fork.for_whom(self._d._calls)

    def other(self, fork: Fork) -> Optional[other_people.OtherPerson]:
        """Whose work it was, if they may not see the owner's things. A turn with its record is theirs, too."""
        if fork.event is not None:
            return getattr(fork.event, "other", None)
        person = getattr(fork, "person", "")             # a conversation
        return other_people.for_chat(DaemonContext(self._d), status_dir=self._d._calls._chat_dir(),
                                     thread=None if person == self._d._calls.owner_id else person)

    def noted(self, fork: Fork) -> NoteFields:
        """Whose the notes are that come of it (:mod:`.note_owner`)."""
        if fork.event is not None:
            return getattr(fork.event, "noted", note_owner.BY_SYSTEM)
        return note_owner.of_person(getattr(fork, "person", ""), "call")

    def _take(self, fork: Fork) -> str:
        self._records.remove(fork)
        self._taken.append(fork)
        again, fork.given = fork.given, fork.given + 1
        self._save(fork)
        for line in self.said.by(fork.handle):
            line.known.add(MAIN)
        person = self._person(fork)
        if is_private(fork):
            self._d._calls.private.keep(fork.words)
            self._d._calls.private.was(person, unnoted=is_unnoted(fork))
        audience = getattr(fork.event, "audience", None)
        if fork.group is not None:
            readers = "It came from a group chat; what is said in private stays out of there."
        elif person and (audience is None or audience.kind != "public"):
            readers = f"It is between you and {person}: nothing of it goes to anybody else."
        else:
            readers = "Nothing of it goes to anybody it wasn't for."
        return load_prompt(
            "speaking.fork_record",
            handle=fork.handle,
            about=fork.about,
            began=_clock(fork.began),
            ended=_clock(fork.ended),
            ended_early=fork.problem,
            steps=fork.steps_text(),
            words=fork.words.strip()[:MAX_WORDS] or "(It left no words. " + "Its last steps: " + "; ".join(fork.steps) + ")",
            sent=[_Sent(to, line) for to, line in fork.sent],
            unsent=fork.unsent,
            tell=fork.tell,
            again=again > 0,
            told=[_Sent(to, line) for to, line in fork.told],
            talking=self._talking(),
            jobs=fork.jobs,
            late=fork.late,
            readers=readers,
        ).strip()

    @property
    def told_private(self) -> bool:
        """Has the running main turn a private record in its prompt?"""
        return any(map(is_private, self._taken))

    @property
    def told_unnoted(self) -> bool:
        """…and one of which nothing is noted?"""
        return any(map(is_unnoted, self._taken))

    def turn_over(self, ok: bool, why: Optional[str] = None) -> None:
        """The main turn is over. ``ok``: its prompt is in the session now. ``why``: it failed
        (:mod:`core.turn_failure`); ``None`` if it was only broken off."""
        self._mark = None
        taken, self._taken = self._taken, []
        if not ok:
            if why is not None and why not in OUTAGES:
                taken = [fork for fork in taken if not self._too_often(fork, why)]
            self._records = taken + self._records
            if taken:
                self._look_later(min(AGAIN_S * 2 ** (max(f.given for f in taken) - 1), AGAIN_MOST_S))
            return
        for fork in taken:
            self._d.events.emit("session_fork_record", handle=fork.handle, waited_s=round(time.time() - fork.ended, 1))
            self._forget(fork)

    def _too_often(self, fork: Fork, why: str) -> bool:
        """One more turn with this record failed. After ``FAILURES`` it is set aside, so that the next message
        goes through without it: the file is kept, but nobody gets it by itself any more. So are its
        copies of the session if they alone have the words (:meth:`Fork.to_json`)."""
        fork.failed += 1
        if fork.failed < FAILURES:
            self._save(fork)
            return False
        try:
            if fork.event is not None and not is_private(fork):
                fork.copies = [sid for sid in fork.copies if not self._delete_copy(sid)]
            self._save(fork)
            aside = self.folder / ASIDE
            aside.mkdir(mode=0o700, exist_ok=True)
            os.replace(self._file(fork), aside / self._file(fork).name)
            (self.folder / f"{fork.handle}.session").unlink(missing_ok=True)
        except OSError:
            log.exception("record of %s can't be moved; it is left out until the next start", fork.handle)
        self._d.events.emit("session_fork_set_aside", handle=fork.handle, failed=fork.failed, reason=why)
        return True

    def _clear_aside(self) -> None:
        for path in (self.folder / ASIDE).glob("*.json"):
            with contextlib.suppress(OSError, ValueError):
                if time.time() - path.stat().st_mtime > KEEP_ASIDE_S and all(
                    [self._delete_copy(sid) for sid in json.loads(path.read_text(encoding="utf-8")).get("copies", ())]
                ):
                    path.unlink()

    def main_told(self, to: str, text: str) -> None:
        """The main session has told somebody something, in a turn that has records in its prompt. Should
        that turn break off, the next one knows, and nobody hears it twice."""
        for fork in self._taken:
            fork.told.append((to, " ".join(text.split())[:400]))
            self._save(fork)

    def _talking(self) -> bool:
        """May somebody be in a conversation by voice with her?"""
        quiet = self._d._calls.quiet_s()
        return bool(self._d.talks.live) or quiet is not None and quiet < TALKING_S

    def _until_a_pause(self) -> float:
        """How long the records have to wait, because she or somebody else is speaking. Also one with
        nothing to say: its turn would keep them waiting."""
        quiet = self._d._calls.quiet_s()
        if quiet is None:
            return 0.0
        waited = time.time() - min(f.ended for f in self._records)
        urgent = any(t.when == only_informs.NOW for f in self._records for t in f.tell)
        return max(0.0, (SHORT_PAUSE_S if urgent or waited > PATIENCE_S else PAUSE_S) - quiet)

    def _look_later(self, seconds: float) -> None:
        if self._look is not None:
            self._look.cancel()
        self._look = asyncio.get_running_loop().call_later(seconds, self._look_at_records)

    def _look_at_records(self) -> None:
        self._look = None
        with contextlib.suppress(asyncio.QueueFull):     # then there are turns enough to join
            self._d._queue.put_nowait(ForkRecordEvent())

    def producer(self, _ctx: DaemonContext) -> Optional[asyncio.Task]:
        return None

    async def handle(self, ctx: DaemonContext, _event: ForkRecordEvent) -> None:
        """No turn has taken the record so far: it gets one of its own. If somebody may have to
        hear of it, an ordinary one like that of the work itself, else a silent one."""
        if not self._records:
            return
        if (wait := self._until_a_pause()) > 0:
            return self._look_later(wait)
        fork = next((f for f in self._records if f.tell and f.event is not None), None)
        if fork is not None:
            await self._say_it(ctx, fork)
            if self._records and self._look is None:
                self._look_at_records()                  # whoever has written meanwhile comes first
            return
        end = "Nothing to do. Answer only: noted."
        if any(f.unsent for f in self._records):
            end = "Do they still need to hear what was held back? Then send it to them now, by name. Else answer only: noted."
        other = functools.reduce(other_people.joined, map(self.other, self._records), None)
        turn_id = uuid.uuid4().hex[:12]
        note_owner.expect(ctx, turn_id, functools.reduce(note_owner.together, map(self.noted, self._records)),
                          unnoted=any(map(is_unnoted, self._records)))
        text = "\n\n".join(self._take(f) for f in list(self._records))
        kind, ctx._current_turn_kind = ctx._current_turn_kind, "fork_record"
        try:
            await ctx._run_turn(
                f"{text}\n\n{end}",
                turn_id=turn_id,
                outbound_recipient=None,
                # A session that begins with it has to be kept.
                silent=ctx.session_id is not None,
                **soul.kwargs(ctx, soul.NOBODY),
                **other_people.kwargs(other),
            )
        finally:
            ctx._current_turn_kind = kind

    async def _say_it(self, ctx: DaemonContext, fork: Fork) -> None:
        """A turn in which the main session decides about what the fork wants said. It answers where
        the work came from, with the same bounds and the same quiet hours as the work itself."""
        from . import _dispatch

        event, turn_id = fork.event, uuid.uuid4().hex[:12]
        note_owner.expect(ctx, turn_id, self.noted(fork), unnoted=is_unnoted(fork), readers=getattr(event, "readers", None))
        if isinstance(event, SurfaceEvent):
            _dispatch._about_surface(ctx, turn_id, event.path.name, f"type: {fork.kind}" if fork.kind else "")
            audience = soul.kwargs(ctx, soul.NOBODY)
        else:
            _dispatch._about(ctx, turn_id, fork.key, started_by=event.asked_by)
            audience = soul.kwargs(ctx, soul.for_job, event)
        with _dispatch.where_it_came_from(ctx, event, otherwise="surface" if isinstance(event, SurfaceEvent) else None):
            await ctx._run_turn(
                self._take(fork), turn_id=turn_id,
                outbound_recipient=channel.address if (channel := getattr(event, "channel", None)) else None,
                **audience, **other_people.kwargs(self.other(fork)),
            )

    # -- who is who --------------------------------------------------------------------

    def who(self, channel: ChannelRef) -> str:
        """The person behind an address, so that the same one is known on Signal and in the
        console; the address itself for a group or a stranger."""
        if channel.transport == "signal" and parse_group_address(channel.address):
            return channel.address
        with contextlib.suppress(Exception):
            if person := self._d._calls.person(channel.transport, channel.address):
                return person
        return f"{channel.transport}:{channel.address}"

    def in_console(self, thread: Optional[str]) -> str:
        owner = self._d._calls.owner_id or "console"
        return owner if not thread or thread == owner else thread

    # -- steering ---------------------------------------------------------------------

    def _open_inbox(self, fork: Fork) -> bool:
        try:
            self._d._bg_inbox.open(fork.handle, description=fork.about, principal="", backend=self._harness)
            for text in fork.late:                       # too late before a restart, not now
                self._d._bg_inbox.post(fork.handle, text, sender="speaking")
            return True
        except Exception:  # noqa: BLE001 — it runs without
            log.exception("no steering for %s", fork.handle)
            return False

    # -- beginning and end of the process --------------------------------------------------

    def recover(self) -> None:
        """Startup: what the last process left. Never blocks it."""
        self._clear_aside()
        for path in sorted([*self.folder.glob("fork-*.json"), *self.folder.glob("talk-*.json")]):
            try:
                doc = json.loads(path.read_text(encoding="utf-8"))
                if doc.get("talk"):
                    self._d.talks.recover(doc)
                    continue
                fork = Fork.from_json(doc)
                self._recover(fork)
                self._d.events.emit("session_fork_recovered", handle=fork.handle, state=fork.state, runs=fork.runs)
            except Exception:  # noqa: BLE001
                log.exception("fork file %s can't be read; left where it is", path.name)

    def _recover(self, fork: Fork) -> None:
        if fork.state == OVER:
            return self._forget(fork)
        put = self._d._queue.put_nowait
        settled = isinstance(fork.event, SurfaceEvent) and not fork.event.path.is_file()
        if settled and fork.state == WAITING:
            return self._forget(fork)
        if settled and fork.state == RUNNING:
            fork.state, fork.ended = DONE, time.time()
            fork.problem = fork.problem or "a restart cut it off"
            self._save(fork)
        if fork.state == DONE:
            self._records.append(fork)
            put(ForkRecordEvent())
            return
        self._left[fork.key] = fork
        if not isinstance(fork.event, SurfaceEvent):     # the watcher finds a surface by itself
            put(fork.event)

    async def drain(self, limit: float = DRAIN_S) -> None:
        """The process ends. What isn't through by then goes on after the restart."""
        task = self._task
        if task is None or task.done():
            return
        await asyncio.wait({task}, timeout=limit)
        if not task.done():
            log.info("drain: cutting off fork %s; it goes on after the restart", self.running and self.running.handle)
            task.cancel()
            await asyncio.wait({task}, timeout=3.0)

    @property
    def task(self) -> Optional[asyncio.Task]:
        return self._task

    # -- on disk --------------------------------------------------------------------------

    def _file(self, fork: Fork) -> pathlib.Path:
        return self.folder / f"{fork.handle}.json"

    def _save(self, fork: Fork) -> None:
        """Only she can read it: there may be anything in a job's result."""
        try:
            self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            tmp = self.folder / f".{fork.handle}.tmp"
            with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as fh:
                json.dump(fork.to_json(), fh)
            os.replace(tmp, self._file(fork))
        except (OSError, TypeError, ValueError):
            log.exception("fork %s: a restart now would lose it", fork.handle)

    def _forget(self, fork: Fork) -> None:
        """It is over, and all it did is in the session. Its file goes last: as long as a copy
        is left, the next start finds it there and tries again."""
        fork.copies = [sid for sid in fork.copies if not self._delete_copy(sid)]
        if fork.copies:
            fork.state = OVER
            self._save(fork)
            return
        for path in (self.folder / f"{fork.handle}.session", self._file(fork)):
            path.unlink(missing_ok=True)

    def _delete_copy(self, sid: str) -> bool:
        """Delete the transcript of a fork that is over. ``False``: it is still there.

        Deleting the wrong one would cost her her memory. So only ids a fork was given when it
        began get here, never what a search finds, and none that anything of the session names."""
        try:
            if not _SESSION_ID.fullmatch(sid) or self._session_names(sid):
                log.error("the session of a fork is in use, or no session id; left where it is")
                self._d.events.emit("session_fork_copy_kept", session_id=sid[:64], reason="in use")
                return False
            for harness in sorted(HARNESSES):            # it may have changed since
                store = context_rewind.store_for_harness(harness, skills_cwd=self._d._skills_cwd)
                path = store.path(sid)
                if path is None:
                    continue
                size = path.stat().st_size
                path.unlink()
                if harness == "claude-code" and path.name == f"{sid}.jsonl":
                    shutil.rmtree(path.with_suffix(""), ignore_errors=True)  # long tool results
                self._d.events.emit("session_fork_copy_deleted", session_id=sid, bytes=size)
        except (OSError, UnicodeError) as exc:
            log.exception("the session of a fork can't be deleted now")
            self._d.events.emit("session_fork_copy_kept", session_id=sid[:64], reason=type(exc).__name__)
            return False
        return True

    def _session_names(self, sid: str) -> bool:
        """Is it hers, or one she could go on with: after a restart, or by a rewind?"""
        d = self._d
        ends = (d.turn_runner.last_entry, self._mark and self._mark[0])
        if sid == d.session_id or any(end and end[0] == sid for end in ends):
            return True
        backup = d._state_dir / context_rewind.BACKUP_DIR
        for path in (d._session_path, d._state_dir / context_rewind.CHECKPOINT_FILE, backup / "meta.json",
                     backup / context_rewind.CHECKPOINT_FILE):
            with contextlib.suppress(FileNotFoundError):
                if sid in path.read_text(encoding="utf-8"):
                    return True
        return False

    def step(self, fork: Fork, step: str) -> None:
        fork.steps = [*fork.steps, step][-KEEP_STEPS:]
        self._save(fork)

    def session(self, fork: Fork, session_id: str) -> None:
        if fork.session_id != session_id:
            fork.session_id = session_id
            fork.copies = [*(x for x in fork.copies if x != session_id), session_id]
            self._save(fork)


@dataclass(frozen=True)
class _Sent:
    to: str
    line: str

    def __str__(self) -> str:
        return self.line


def is_private(fork: Fork) -> bool:
    """Is its record about something that was said in private?"""
    return getattr(fork, "private", False) is True or getattr(fork.event, "description", "") in PRIVATE_JOBS


def is_unnoted(fork: Fork) -> bool:
    return getattr(fork.event, "unnoted", False) is True


def _may_fork(event: Any) -> bool:
    if isinstance(event, BackgroundTaskCompleteEvent):
        return event.kind != CUT_OFF        # what a restart cut off she has to know herself
    return isinstance(event, SurfaceEvent) and event.path.is_file() and not _PEOPLES_SURFACES.intersection(_types(event))


def _types(event: Any) -> list[str]:
    """What a thought says it is, in its first lines."""
    if not isinstance(event, SurfaceEvent):
        return []
    try:
        head = event.path.read_text(encoding="utf-8", errors="replace")[:2048].split("\n---", 1)[0]
    except OSError:
        return []
    return _TYPE.findall(head)


def _clock(at: float) -> str:
    return time.strftime("%H:%M", time.localtime(at))


# ---------------------------------------------------------------------------
# The daemon as a fork sees it


def beside(
    daemon: "SpeakingDaemon", fork: Fork, point: Optional[tuple[str, str]], runner: Any = None, **settings: Any
) -> Any:
    """The same daemon with a turn of its own. ``settings``: of its turn runner, instead of a fork's."""
    view = copy.copy(daemon)
    view.__dict__.update(idle_turn_state())
    view._fork = fork
    view._calls = daemon._calls.beside()
    view.noted = daemon.noted.beside()
    view.privacy = daemon.privacy.beside(view)
    view.outbox = daemon.outbox.with_check(view.privacy.check)
    if not fork.talks:
        view.outbox = view.outbox.closed(lambda: only_informs.OnlyInforms("a message"))
    # New messages are the main session's, and so is what can be rewound.
    view._mid_turn_inbox = {}
    view._mid_turn_store = None
    view.context_editor = None
    view._activity = _Activity(daemon._activity, view)
    view.mcp_servers, view.custom_tool_names, view.mcp_tool_defs = view._build_tools()
    forks = daemon.forks
    hooks = view._hooks()
    hooks["PostToolUse"].append(HookMatcher(matcher=None, hooks=[view._make_bg_steer_hook(fork.handle, None)]))

    def open_steer(turn_id: str) -> Any:
        inbox = daemon._bg_pi_steers[fork.handle] = view._open_pi_steer(turn_id)
        daemon._forward_bg_pi_steer(fork.handle)
        return inbox

    view.turn_runner = view._build_turn_runner(runner or ForkRunner, **{**dict(
        fork=fork,
        point=point,
        main=daemon.turn_runner,
        forks=forks,
        session_path=forks.folder / f"{fork.handle}.session",
        # It is never condensed: it ends with its one turn.
        compaction=CompactionTrigger(),
        hooks=hooks,
        pi_steer_factory=open_steer,
        # The live line, drafts and the "thinking" sign in a chat are the main session's, and
        # if this turn gets stuck the main session takes over, so nobody needs to hear of it.
        cli_transport=None,
        transport_for=None,
        chat_status_dir=None,
        turn_aborted_notifier=None,
    ), **settings})
    return view


class _Activity:
    """In the "what is she doing" line a fork is a job, beside the turn of the main session."""

    def __init__(self, tracker: activity_module.ActivityTracker, view: Any) -> None:
        self._tracker, self._view = tracker, view
        self._origin = activity_module.OTHER

    def __getattr__(self, name: str) -> Any:
        return getattr(self._tracker, name)

    def begin_turn(self, _turn_id: str, origin: activity_module.Origin) -> None:
        self._origin = origin
        self._tracker.job_start(self._view._fork.handle, "", origin=origin, text=origin.base)

    def end_turn(self, _turn_id: str) -> None:
        self._tracker.job_end(self._view._fork.handle)

    def job_start(self, handle: str, description: str, *, started_at: Optional[float] = None) -> None:
        self._tracker.job_start(handle, description, started_at=started_at, origin=self._origin)

    def tool_start(self, *_a: Any) -> None: ...

    def tool_end(self, *_a: Any) -> None: ...


class ForkRunner(TurnRunner):
    """Runs the one turn of a fork, in a copy of the main session."""

    def __init__(self, *, fork: Fork, point: Optional[tuple[str, str]], main: TurnRunner, forks: Forks, **kw: Any) -> None:
        super().__init__(**kw)
        self._fork, self._forks, self._point = fork, forks, point
        # After a restart it goes on in its own session.
        self._resumed = bool(fork.session_id)
        self.session_id = fork.session_id or (point[0] if point else None)
        self.soul = main.soul.copy()
        self.ran = False

    @property
    def _copies(self) -> bool:
        return self._point is not None and self.session_id == self._point[0]

    def _frame(self) -> str:
        """What this turn has to know about being a copy."""
        fork = self._fork
        return load_prompt(
            "speaking.fork",
            handle=fork.handle,
            again="a restart cut you off" if fork.runs > 1 else "",
            resumed=self._resumed,
            steps=fork.steps_text(),
        )

    async def run_turn(self, prompt: str, **kw: Any) -> str:
        fork, self.ran = self._fork, True
        frame, fork.words = self._frame().strip(), ""
        try:
            return await super().run_turn(f"{frame}\n\n{prompt}" if frame else prompt, **kw)
        except Exception as exc:
            fork.problem = fork.problem or f"{type(exc).__name__}: {str(exc)[:200]}"
            raise

    async def _run_kernel(self, kernel: Any, prompt: str, spec: KernelSpec, handlers: list) -> KernelResult:
        result = await super()._run_kernel(kernel, prompt, spec, handlers)
        if result.is_error or result.error:
            self._fork.problem = str(result.error or "the model gave an error")[:200]
        return result

    def _build_spec(self, *args: Any) -> KernelSpec:
        spec = super()._build_spec(*args)
        # Without the mark of her own turn: a message of the fork in the console is never
        # the answer to what somebody has just written there.
        env = {k: v for k, v in (spec.env or {}).items() if k != SPEAKING_TURN_ENV}
        if not self._fork.talks:
            env[only_informs.FORK_ENV] = self._fork.handle
        if self._copies:
            assert self._point is not None
            return dataclasses.replace(spec, env=env, fork=True, fork_at=self._point[1])
        return dataclasses.replace(spec, env=env)

    def _build_handlers(self, *, silent: bool) -> list:
        # Its session is neither the one to go on with after a restart nor one to condense.
        handlers = [h for h in super()._build_handlers(silent=silent) if not isinstance(h, (SessionHandler, CompactionArmer))]
        return [*handlers, _Watch(self)]

    def learned_session(self, session_id: Any) -> None:
        # Never the main session's, or the fork would go on in that after a restart.
        hers = {self._forks._d.session_id, self._point and self._point[0]}
        if isinstance(session_id, str) and session_id and session_id not in hers:
            self.session_id = session_id
            self._forks.session(self._fork, session_id)


class _Watch(NullHandler):
    """Keeps what a fork does, for its record and for whoever has to finish its work."""

    def __init__(self, runner: ForkRunner) -> None:
        self._runner, self._fork = runner, runner._fork

    async def on_system(self, event: SystemEvent) -> None:
        self._runner.learned_session(event.data.get("id" if event.subtype == "pi.session" else "session_id"))

    async def on_result(self, summary: Any) -> None:
        self._runner.learned_session(summary.session_id)

    async def on_text(self, text: str) -> None:
        self._fork.words += text

    async def on_tool_use(self, name: str, input: Any, id: str) -> None:  # noqa: A002
        self._fork.words = ""
        self._runner._forks.step(self._fork, _step(name, input))


def _step(name: str, given: Any) -> str:
    given = send_log.tool_input(name, given)
    what = given.get("command") or given.get("file_path") or given.get("path") or given.get("recipient") or given.get(
        "description") or "" if isinstance(given, dict) else ""
    what = " ".join(str(what).split())
    return f"{name.rsplit('__', 1)[-1]} {what[:160]}".strip()


__all__ = ["Fork", "ForkRecordEvent", "ForkRunner", "Forks", "beside", "idle_turn_state"]
