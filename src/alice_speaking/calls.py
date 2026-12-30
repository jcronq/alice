"""Signal voice calls, the daemon's part: who may call, and calling somebody.

The call itself is held by the web console, which has the speech models
(``apps/alice-console/backend/calls``). The two share one directory, ``calls/``
next to the daemon's state directory:

* ``policy.json``: written here at start and when the settings change. Who may
  call, by the Signal numbers and account ids in the address book. The console
  goes by nothing else, and without this file there are no calls.
* ``bridge.sock``: where the console takes requests to call or hang up, and her
  answers, word by word (:mod:`.call_answer`).
* ``wake.sock``: where the console says that something was just said on the
  phone, so that nobody waits for the next look into ``inner/surface/``; that the
  caller has said more, so that the turn on what came before ends; and that a
  call didn't connect, nor she calling back.
* ``rings.json``: whom she has rung, when and for which request. Written before
  the phone rings, so neither a turn that runs twice nor a restart rings twice.
* ``talk-<id>.json`` and ``minutes.json``: calls that are over or going on, and the
  minutes they need (:mod:`.call_minutes`).

Settings (``speaking.calls`` in ``alice.config.json``)::

    "calls": {"enabled": true, "allow": ["<principal id>", ...], "max_minutes": 60,
              "path": {"<principal id>": "direct"}, "vpn": "Teleport",
              "quick": true, "minutes": true, "private": ["<principal id>"]}

People are listed by their id in ``principals.yaml``; a display name doesn't
work, because people choose their own on Signal. ``quick``: a quick model answers
at once while she thinks (:mod:`.call_director`); ``true`` or a model's name.
``minutes``: she writes them what was said and decided, after the call.
``own_session``: she stands behind the quick one in a session of its own (:mod:`.talk_session`).
``private``: whose calls are private until they say otherwise (:mod:`.call_private`).
``audio``: ``{"for": ["<principal id>"], "books": ["/folder"], "music": [...], "sounds": [...]}``, what may
be played to them in a conversation (``apps/alice-console/backend/playing``).
"""

from __future__ import annotations

import asyncio
import copy
import functools
import json
import logging
import os
import pathlib
import re
import socket
import time
from dataclasses import dataclass, replace
from typing import Any, Callable, Optional

from core.config.model_aliases import resolve_model

from . import text_talk
from .call_answer import CallAnswer, put_in_chat
from .call_carried import STILL_TALKING_S, is_carried
from .call_director import Direction, private_texts
from .call_minutes import CallMinutes
from .call_over import Afterwards, drop_unheard
from .call_private import JOB, Private, is_on_the_phone, people as private_people
from .domain.principals import AddressBook, PrincipalRecord
from .pipeline.quiet_hours import is_quiet_hours
from .retrieval.cue_query import OWNER_ONLY_TRANSPORTS

log = logging.getLogger(__name__)

POLICY = "policy.json"
BRIDGE = "bridge.sock"
RINGS = "rings.json"
WAKE = "wake.sock"
#: Sent when somebody's call didn't connect and calling back didn't work either.
NO_LINE_TEXT = (
    "Your call didn't connect, and I couldn't reach you when I called back. "
    "Write to me here, or try again in a minute."
)
#: The bridge answers once Signal has started ringing.
RING_TIMEOUT_S = 40.0
#: Signal gives up after a minute.
ANSWER_TIMEOUT_S = 90.0
#: After a call, one that nobody asked for has to wait this long.
RETRY_AFTER_S = 600.0
#: How long a request is remembered. Nothing repeats a turn after days.
FORGET_AFTER_S = 30 * 86400.0
MAX_MINUTES = 60.0
#: How fast her voice reads, at least.
CHARS_PER_S = 13.0
_BY_VOICE = ("call", "conversation")
#: Who answers at once when ``quick`` is ``true``.
QUICK_MODEL = "sonnet-latest"
#: Sent when somebody who wants direct calls only is on a network without a way.
NO_DIRECT_TEXT = "I couldn't get a direct connection to your phone. Switch on {vpn} and ring again."
#: How the sound may go (signal-call-tunnel's path.rs).
PATHS = ("relay", "direct_first", "direct")

_ERRORS = {
    "not_allowed": "they are not on the list of people you may call",
    "busy": "there is already a call going on",
    "unavailable": "calling isn't working right now (the console isn't connected to Signal)",
    "failed": "Signal couldn't place the call",
}
#: The page she wants to read to them (``read_page``).
_NO_PAGE = {
    "off": "reading pages to them isn't switched on",
    "not_allowed": "they may not open the console's pages",
    "not_found": "there is no page like that in the console. Try the words of its title",
    "which": "several pages could be meant. Give the id of one",
    "no_text": "there is nothing on that page that can be read out",
}
_NO_PAGE_ELSE = "that page can't be got at right now"
#: Answers after which no phone has rung.
_NOT_RUNG = frozenset({"not_allowed", "busy", "unavailable", "no_page"})

NOT_FROM_A_GROUP = "not from a group chat: somebody on the list has to ask you directly"


@dataclass(frozen=True)
class Turn:
    """What a turn is about, as far as ringing somebody goes."""

    turn_id: str
    #: Stays the same when the turn is run again.
    requests: frozenset[str]
    #: Principal id of whom the turn is for; ``""``: nobody, a thought of hers.
    person: str = ""
    #: That person is talking to her now, as opposed to a job they once started.
    live: bool = False
    emergency: bool = False


def settings(speaking: dict[str, Any]) -> dict[str, Any]:
    s = (speaking or {}).get("calls")
    return s if isinstance(s, dict) else {}


def enabled(speaking: dict[str, Any]) -> bool:
    return settings(speaking).get("enabled") is True


def max_minutes(speaking: dict[str, Any]) -> float:
    m = settings(speaking).get("max_minutes", MAX_MINUTES)
    ok = isinstance(m, (int, float)) and not isinstance(m, bool) and m >= 1
    return float(m) if ok else MAX_MINUTES


def quick_model(speaking: dict[str, Any]) -> str:
    """Which model answers at once while she thinks; ``""``: none, she answers by herself."""
    q = settings(speaking).get("quick")
    if q is True:
        q = QUICK_MODEL
    return resolve_model(q.strip(), where="calls.quick") if isinstance(q, str) else ""


def audio_for(speaking: dict[str, Any]) -> tuple[set[str], dict[str, list[str]]]:
    """To whom files may be played in a conversation, and from which folders. Empty: to nobody."""
    a = settings(speaking).get("audio")
    if not enabled(speaking) or not isinstance(a, dict) or not isinstance(a.get("for"), (list, tuple)):
        return set(), {}
    folders = {k: [f for f in a[k] if isinstance(f, str) and f.startswith("/")]
               for k in ("books", "music", "sounds") if isinstance(a.get(k), (list, tuple))}
    folders = {k: v for k, v in folders.items() if v}
    people = {str(p) for p in a["for"]}
    return (people, folders) if people and folders else (set(), {})


def path_of(speaking: dict[str, Any], person: str) -> Any:
    """How the sound of calls with them may go; relays unless it says otherwise."""
    paths = settings(speaking).get("path")
    return paths.get(person, PATHS[0]) if isinstance(paths, dict) else (paths or PATHS[0])


def allowed_people(speaking: dict[str, Any], book: AddressBook) -> list[PrincipalRecord]:
    """The people who may call and be called. Empty when calls are off."""
    listed = settings(speaking).get("allow")
    if not enabled(speaking):
        return []
    listed = listed if isinstance(listed, (list, tuple)) else ()
    out = []
    for record in book.all_principals():
        if not wall_lets_talk(speaking, book, record) or not may_talk(book, record, "calls", record.id in listed) or not record.allowed or record.acts_on_behalf_of:
            continue
        if path_of(speaking, record.id) not in PATHS:
            # Guessing could send their voice a way they don't want.
            log.error("calls: %s can't call: \"path\" has to be one of %s", record.id, ", ".join(PATHS))
        elif signal_ids(record):
            out.append(record)
        else:
            log.warning("calls: %s has no Signal address in the address book", record.id)
    unknown = {str(x) for x in listed} - {r.id for r in book.all_principals()}
    if unknown:
        log.warning("calls: no such people in the address book: %s", ", ".join(sorted(unknown)))
    return out


def wall_lets_talk(speaking: dict[str, Any], book: AddressBook, record: PrincipalRecord) -> bool:
    """A conversation is a copy of the admin session. With the wall up only home admins get one."""
    from .wall.route import ON, Router, mode_of

    if mode_of(speaking) != ON:
        return True
    people = book.people
    if people is None or people.mode != "on" or people.record.broken:
        return False
    return Router.is_home(people.by_id(record.id))


def may_talk(book: AddressBook, record: PrincipalRecord, way: str, listed: bool) -> bool:
    """May they, by the settings, or by their record: ``calls`` or ``text_talk``."""
    people = book.people if isinstance(book, AddressBook) else None
    if people is None:
        return listed
    return people.settle(way, listed, lambda: people.would(people.by_id(record.id), f"{way}.use"), False)


def signal_ids(record: PrincipalRecord) -> list[str]:
    """Their Signal number and account id, the preferred one first."""
    own = [c for c in record.channels if c.transport == "signal" and not c.address.startswith("group")]
    return [c.address for c in sorted(own, key=lambda c: not c.preferred)]


def spoken_name(record: PrincipalRecord) -> str:
    """"Carolyn (my mother)" is "Carolyn" on the phone."""
    return re.sub(r"\s*\(.*?\)", "", record.display_name).strip() or record.id


class Calls:
    def __init__(
        self,
        *,
        folder: pathlib.Path,
        speaking: dict[str, Any],
        book: AddressBook,
        owner_id: Optional[str],
        on_no_answer: Callable[[str], None],
        on_message: Callable[[], None] = lambda: None,
        on_no_line: Callable[[PrincipalRecord, str], None] = lambda _who, _text: None,
        chat_dir: Callable[[], Optional[pathlib.Path]] = lambda: None,
        turn_log: Optional[pathlib.Path] = None,
        surface_dir: Optional[pathlib.Path] = None,
    ) -> None:
        self._folder = folder
        self._speaking = speaking
        self._book = book
        self._owner_id = owner_id
        self._on_no_answer = on_no_answer
        self._on_message = on_message
        self._on_no_line = on_no_line
        self._chat_dir = chat_dir
        self._turn_log = turn_log
        self._surface_dir = surface_dir
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._wake: Optional[socket.socket] = None
        self._expected: Optional[Turn] = None
        self._turn: Optional[Turn] = None
        #: Principal id of whom she rang last.
        self.rung_last: Optional[str] = None
        #: Calls this process is waiting to see answered, by their time.
        self._following: set[float] = set()
        self._tasks: set[asyncio.Task] = set()
        #: The answer she is giving by voice, on the phone or in the console.
        self._answering: Optional[CallAnswer] = None
        #: Messages the caller has added something to before they were answered, by their time;
        #: and when that was heard here.
        self._cut: dict[str, float] = {}
        #: When the last answer by voice has been read out, by its length.
        self._talk_until: Optional[float] = None
        #: By thread: what stopped turns have done.
        self._left: dict[Optional[str], list[tuple[list[str], list[str]]]] = {}
        #: Of conversations that have a session of their own (:mod:`.talk_session`).
        self.others: list["Calls"] = []
        #: Answers that are open, and whose turn is still to come, by their message.
        self._ready: dict[str, CallAnswer] = {}
        #: Called when a line opens or closes.
        self.on_talk: Callable[[], None] = lambda: None
        self.minutes = CallMinutes(self)
        self.private = Private(self)

    def beside(self) -> "Calls":
        """For another turn at the same time, in which nobody is on the phone. What was said
        in private, whom she has rung and the settings are the same."""
        new = copy.copy(self)
        new._expected = new._turn = new._answering = None
        new.minutes = copy.copy(self.minutes)
        new.minutes.writing = None
        new.private = copy.copy(self.private)
        new.private._calls = new
        return new

    @property
    def owner_id(self) -> Optional[str]:
        return self._owner_id

    def person(self, transport: str, native_id: Optional[str]) -> Optional[str]:
        """Principal id of whoever that address belongs to; ``None``: nobody she knows."""
        return self._person(transport, native_id)

    # -- who may call ------------------------------------------------------

    def write_policy(self) -> None:
        """Tell the console who may call. An installation that never had
        calls gets no file and no directory."""
        path = self._folder / POLICY
        on = enabled(self._speaking)
        listeners, folders = audio_for(self._speaking)
        self._open_or_close(on)
        if not on and not path.exists():
            return
        doc = {
            "enabled": on,
            "max_minutes": max_minutes(self._speaking),
            **({"quick": quick} if (quick := quick_model(self._speaking) if on else "") else {}),
            **({"folders": folders} if folders else {}),
            "people": [
                {
                    "id": r.id,
                    "name": spoken_name(r),
                    # Their own thread in the console; the owner's is the default one.
                    "thread": None if r.id == self._owner_id else r.id,
                    "signal": signal_ids(r),
                    "path": path_of(self._speaking, r.id),
                    **({"private": True} if r.id in private_people(self._speaking) else {}),
                    **({"audio": True} if r.id in listeners else {}),
                }
                for r in allowed_people(self._speaking, self._book)
            ],
        }
        try:
            self._write(path, doc)
        except OSError:
            log.exception("calls: couldn't write %s", path)

    # -- what the console has to say ----------------------------------------

    def listen(self) -> None:
        """Take the console's messages from now on, while calls are switched on."""
        self._loop = asyncio.get_running_loop()
        self._open_or_close(enabled(self._speaking))

    def close(self) -> None:
        self._open_or_close(False)

    def _open_or_close(self, on: bool) -> None:
        if self._loop is None or on == (self._wake is not None):
            return
        if not on:
            self._loop.remove_reader(self._wake.fileno())
            self._wake.close()
            self._wake = None
            return
        path = self._folder / WAKE
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        try:
            self._folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            path.unlink(missing_ok=True)
            sock.setblocking(False)
            sock.bind(str(path))
            path.chmod(0o600)
        except OSError:
            sock.close()
            log.exception("calls: no %s, so an answer on the phone takes a few seconds longer", path)
            return
        self._wake = sock
        self._loop.add_reader(sock.fileno(), self._read)

    def _read(self) -> None:
        assert self._wake is not None
        try:
            msg = json.loads(self._wake.recv(1 << 16))
            op, person = msg["op"], msg.get("person")
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return
        if op == "wake":
            self._on_message()
        elif op == "talk":
            self.minutes.look()
            self.on_talk()
        elif op == "cut":
            at = str(msg.get("at") or "")
            self._cut[at] = time.monotonic()
            for old in list(self._cut)[:-100]:
                del self._cut[old]
            # ``waiting``: only if she hasn't begun on it yet.
            for a in self._running():
                if a.at == at and not msg.get("waiting"):
                    a.stopped.set()
        elif op == "careful":
            # Private mode has ended in the middle of a turn: no notes for the rest of it.
            for a in self._running():
                if a.mode == "call":
                    a.private_over = True
        elif op == "said":
            # The quick one said this in her name.
            who = next((r for r in allowed_people(self._speaking, self._book) if r.id == person), None)
            if who is not None:
                more = {k: True for k in ("cut", "owed") if msg.get(k)}
                put_in_chat(_chat_log(self._chat_dir(), None if who.id == self._owner_id else who.id),
                            str(msg.get("text") or ""), str(msg.get("id")), str(msg.get("at") or ""), by="quick", **more)
        elif op == "unheard":
            # …and they hung up on it.
            self._drop_unheard(None if person == self._owner_id else person, str(msg.get("at") or ""),
                               [(str(msg.get("text") or ""), str(msg.get("heard") or ""))])
        elif op in ("no_line", "no_direct"):
            who = next((r for r in allowed_people(self._speaking, self._book) if r.id == person), None)
            if who is not None:
                vpn = str(settings(self._speaking).get("vpn") or "your VPN into the home network")
                self._on_no_line(who, NO_LINE_TEXT if op == "no_line" else NO_DIRECT_TEXT.format(vpn=vpn))

    def _running(self) -> list[CallAnswer]:
        """The answers of all turns that are running."""
        return [c._answering for c in (self, *self.others) if c._answering is not None]

    # -- a pause in a conversation -----------------------------------------

    def quiet_s(self) -> Optional[float]:
        """For how long nobody has spoken in any conversation by voice; below 0 while she or
        they still do, as far as is known here. ``None``: there has been none."""
        now = time.monotonic()
        until = [c._talk_until for c in (self, *self.others) if c._talk_until is not None]
        if any(a.mode in _BY_VOICE for a in self._running()):
            until.append(now + 1.0)
        # They were heard to go on, and what they say hasn't come yet.
        until += [at + STILL_TALKING_S for at in self._cut.values()]
        return now - max(until) if until else None

    def _spoke(self, a: CallAnswer) -> None:
        """The turn is over, and the console may still be reading its answer out."""
        if a.mode in _BY_VOICE:
            left = 0.0 if a.stopped.is_set() or isinstance(a, Afterwards) else len(a.text) / CHARS_PER_S
            self._talk_until = time.monotonic() + left

    # -- answering by voice ----------------------------------------------

    async def answer(
        self, message_at: str, thread: Optional[str], chat_dir: Optional[pathlib.Path], mode: str = "call",
        quick: str = "", over: bool = False, hidden: bool = False,
    ) -> CallAnswer:
        """The turn on what was said at ``message_at`` begins: its answer.
        ``quick``: the quick one has ``answered`` already, or ``owed`` one. ``over``: they
        have hung up. If they have and it isn't known here, the console says so. ``hidden``: what
        they said was private, so the message has only the marker."""
        if (ready := self.take_ready(message_at)) is not None and ready.taken:
            self._answering = ready
            return ready
        about = dict(bridge=self._folder / BRIDGE, chat_log=_chat_log(chat_dir, thread), at=message_at,
                     thread=thread, mode=mode)
        a = CallAnswer(**about) if not quick else Direction(
            **about, owed=quick == "owed", private=private_texts(chat_dir, self._turn_log))
        who = self._whose(thread) if mode == "call" else None
        a.may_be_private = who is not None and who.id in private_people(self._speaking)
        a.keep = self.private.keep
        if who is not None:
            a.hide = functools.partial(self.private.hide, who.id, message_at)
        if isinstance(a, Direction):
            a.clean = self.private.clean
        if not (over and who):
            self._answering = a
            await a.open()
            if a.private or a.theirs:
                self.private.keep_real(a.real or a.theirs)
            if a.over and who:
                a.close()
        if (over or a.over) and who:
            a = Afterwards(who=who, addresses=signal_ids(who), **about)
            a.hide = functools.partial(self.private.hide, who.id, message_at)
            if hidden:
                real = await self.private.words(person=who.id, at=message_at)
                a.real, a.lost = (real or {}).get("real") or {}, not (real or {}).get("real")
                self.private.keep_real(a.real)
        a.after_private = who is not None and (a.was_private or self.private.same_call(who.id))
        self._answering = a
        self._see_through(a, thread)
        if self.taken_over(message_at):        # just now
            a.stopped.set()
        return a

    async def hear(self, message_at: str, thread: Optional[str], chat_dir: Optional[pathlib.Path],
                   quick: str) -> Direction:
        """What was said at ``message_at`` may join the running turn: its own answer, open. If it
        doesn't join, :meth:`answer` goes on with it."""
        if isinstance(ready := self._ready.get(message_at), Direction):
            return ready
        a = Direction(bridge=self._folder / BRIDGE, chat_log=_chat_log(chat_dir, thread), at=message_at, thread=thread,
                      mode="call", owed=quick == "owed", private=private_texts(chat_dir, self._turn_log))
        who = self._whose(thread)
        self.direct_as(a, who.id if who is not None else "")
        await a.open()
        if a.private or a.theirs:
            self.private.keep_real(a.real or a.theirs)
        self._see_through(a, thread)
        self._ready[message_at] = a
        return a

    def take_ready(self, message_at: str) -> Optional[CallAnswer]:
        return self._ready.pop(message_at, None)

    def direct_as(self, a: Direction, person: str) -> None:
        a.may_be_private = person in private_people(self._speaking)
        a.keep, a.clean = self.private.keep, self.private.clean
        if person:
            a.hide = functools.partial(self.private.hide, person, a.at)

    def _see_through(self, a: CallAnswer, thread: Optional[str]) -> None:
        if a._task is not None:
            self._tasks.add(a._task)
            a._task.add_done_callback(self._tasks.discard)
            a._task.add_done_callback(lambda _t: self._follow_up(a, thread))

    def answering(self, a: Optional[CallAnswer]) -> None:
        """The running turn's answer is this one: a text conversation's (:mod:`.text_talk`)."""
        self._answering = a

    @property
    def private_job(self) -> str:
        """What a job is called that is started in a private turn."""
        return JOB if self._answering is None or self._answering.mode != text_talk.KIND else text_talk.JOB

    @property
    def private_turn(self) -> bool:
        """Is this turn, or was it when it began, one for somebody who is alone with her, on the
        phone or in writing?"""
        return self._answering is not None and self._answering.private

    @property
    def wordless_turn(self) -> bool:
        """…or one that has been told something private: no words of it go into a log, a note or the
        name of a job."""
        return self._answering is not None and self._answering.wordless

    @property
    def private_over(self) -> bool:
        """…and isn't any more."""
        return self.private_turn and self._answering.private_over

    def talking_to(self, address: str) -> bool:
        """Is whoever writes from this Signal address on the phone with her right now?"""
        who = self._book.lookup_by_native("signal", address) if enabled(self._speaking) else None
        return who is not None and is_on_the_phone(self._folder, who.id, 60 * max_minutes(self._speaking) + 600)

    def _whose(self, thread: Optional[str]) -> Optional[PrincipalRecord]:
        """Whose phone it was."""
        return next((r for r in allowed_people(self._speaking, self._book) if r.id == (thread or self._owner_id)), None)

    def _follow_up(self, a: CallAnswer, thread: Optional[str]) -> None:
        """They hung up before they had heard all of it."""
        if a.unheard:
            self._drop_unheard(thread, a.at, a.unheard)

    def _drop_unheard(self, thread: Optional[str], at: str, unheard: list[tuple[str, str]]) -> None:
        who = self._whose(thread)
        if who is not None and self._surface_dir is not None:
            drop_unheard(self._surface_dir, at=at, thread=thread, name=spoken_name(who), unheard=unheard)
            self._on_message()

    def after_call(self, transport: str, address: str) -> Optional[Afterwards]:
        """Is this the message to somebody who has just hung up?"""
        a = self._answering
        return a if isinstance(a, Afterwards) and a.is_theirs(transport, address) else None

    def taken_over(self, message_at: str) -> bool:
        """They have said more since; what they said then is part of that."""
        return message_at in self._cut

    def lost(self, surface: pathlib.Path, message_at: str, thread: Optional[str]) -> Optional[bool]:
        """In the console: they were heard to say more, but did it ever come? ``True``: no, so this
        message needs its answer after all, and isn't ``taken_over`` any more. ``None``: it still may."""
        if is_carried(surface, surface.parent / ".handled", _chat_log(self._chat_dir(), thread), message_at):
            return False
        if time.monotonic() - self._cut.get(message_at, 0.0) < STILL_TALKING_S:
            return None
        self._cut.pop(message_at, None)
        return True

    def typed_joined(self) -> None:
        """Something typed in the console joins the running turn."""
        if self._answering is not None:
            self._answering.elsewhere()

    def answered(self, a: CallAnswer, thread: Optional[str], *, failed: bool = False) -> None:
        """That turn is over."""
        a.close(failed=failed)
        self._answering = None
        self._spoke(a)
        if (a.real or a.theirs) and a.answered and not failed and not a.stopped.is_set() and (who := self._whose(thread)):
            self._soon(self._ask(op="told", person=who.id, at=a.at))
        if a.stopped.is_set() and (a.did or a.busy):
            self._left[thread] = [*self._left.get(thread, []), (a.did, a.unsure())]

    def _soon(self, coro: Any) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def left_behind(self, thread: Optional[str]) -> str:
        """What the turns did that were stopped since their last answer."""
        left = self._left.pop(thread, [])
        did = [x for d, _ in left for x in d]
        unsure = [x for _, u in left for x in u]
        out = ""
        if did:
            out += "Done already before you were interrupted, so don't do it again: " + "; ".join(did) + ". "
        if unsure:
            out += "Begun when you were interrupted, so check whether it happened: " + "; ".join(unsure) + ". "
        return f"({out.strip()})" if out else ""

    def _write(self, path: pathlib.Path, doc: Any) -> None:
        self._folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(doc, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)

    # -- whose turn it is --------------------------------------------------

    def expect(
        self,
        turn_id: str,
        *requests: str,
        speaking_to: Optional[tuple[str, Optional[str]]] = None,
        started_by: Optional[str] = "",
        emergency: bool = False,
    ) -> None:
        """What the turn ``turn_id``, about to start, is about.

        ``speaking_to``: ``(transport, native id)`` of whoever wrote to her, or
        ``("console", thread)``. ``started_by``: for a finished job, the person
        whose turn started it (``None``: not known). Neither: a thought."""
        person: Optional[str] = started_by
        if speaking_to is not None:
            person = self._person(*speaking_to)
        if person is None:
            self._expected = None       # nobody we know: this turn can't ring
            return
        self._expected = Turn(
            turn_id, frozenset(requests), person, live=speaking_to is not None, emergency=emergency
        )

    def _person(self, transport: str, native_id: Optional[str]) -> Optional[str]:
        if transport in OWNER_ONLY_TRANSPORTS or (transport == "console" and native_id is None):
            return self._owner_id
        record = (
            self._book.lookup_by_way("console", native_id or "")
            if transport == "console"
            else self._book.lookup_by_native(transport, native_id or "")
        )
        return (record.acts_on_behalf_of or record.id) if record is not None else None

    def new_turn(self, turn_id: str) -> None:
        expected, self._expected = self._expected, None
        self._turn = expected if expected is not None and expected.turn_id == turn_id else None

    def held_by(self, person: str) -> None:
        """The running turn is ``person``'s, in a closed room (:mod:`.home_box`): it can ring for nobody else."""
        if self._turn is not None and self._turn.person != person:
            self._turn = replace(self._turn, person=person) if person else None

    def end_turn(self) -> None:
        self._turn = None

    @property
    def asker(self) -> Optional[str]:
        """Whom the running turn is for (``Turn.person``); ``None``: not known."""
        return self._turn.person if self._turn is not None else None

    # -- calling somebody --------------------------------------------------

    async def place(self, person: str, opening: str, *, urgent: bool, read_page: str = "") -> tuple[bool, str]:
        """Ring ``person`` once, if the running turn may. ``read_page``: this page of the console stands ready
        to be read to them when they pick up."""
        if not enabled(self._speaking):
            return False, "calls are switched off"
        turn = self._turn
        if turn is None:
            return False, "nobody who may have you call people has asked for it"
        people = allowed_people(self._speaking, self._book)
        if turn.person and turn.person not in {r.id for r in people}:
            return False, "the person you are talking to may not have you call people"
        wanted = person.strip().lower()
        who = next((r for r in people if wanted in (r.id.lower(), r.display_name.lower())), None)
        if who is None:
            return False, _ERRORS["not_allowed"]
        if turn.person and turn.person not in (who.id, self._owner_id):
            return False, "they can only ask you to call themselves"
        # In a turn nobody is talking in, "urgent" may come from any text she
        # has read. Alarms have a turn of their own kind.
        urgent = turn.emergency or (urgent and turn.live)
        if not urgent and is_quiet_hours({"quiet_hours": settings(self._speaking).get("quiet_hours")}):
            return False, "it is night. Only an emergency, or being asked to call right now, is urgent enough"
        try:
            rings = self._rings()
            why_not = self._rung_already(turn, who, rings)
            if why_not:
                return False, why_not
            ring = {"requests": sorted(turn.requests), "person": who.id, "at": time.time(), "state": "ringing"}
            self._write(self._folder / RINGS, [*rings, ring])
        except (OSError, ValueError, KeyError, TypeError) as e:
            log.error("calls: %s can't be used, so nobody is rung: %s", self._folder / RINGS, e)
            return False, "you can't tell whether you have rung them already. Send a message instead"
        self._following.add(ring["at"])
        ok, error = await self._ring(who, opening, ring, read_page)
        if ok:
            self.rung_last = who.id
            return True, spoken_name(who)
        code, _, why = error.partition(":")
        self._done(ring, None if code in _NOT_RUNG else "missed")
        return False, why or _ERRORS[code]

    def _rings(self) -> list[dict[str, Any]]:
        try:
            rings = json.loads((self._folder / RINGS).read_text())
        except FileNotFoundError:
            return []
        return [r for r in rings if time.time() - float(r["at"]) < FORGET_AFTER_S and r["requests"] and r["person"]]

    def _rung_already(self, turn: Turn, who: PrincipalRecord, rings: list[dict[str, Any]]) -> Optional[str]:
        if any(turn.requests & set(r["requests"]) for r in rings):
            return "you have already rung for this; don't try again unless you are asked to"
        recent = [r for r in rings if r["person"] == who.id and time.time() - r["at"] < RETRY_AFTER_S]
        if any(r["state"] == "ringing" and r["at"] not in self._following for r in recent):
            return (
                "you were restarted while you were calling them a few minutes ago, so you may just "
                "have spoken. Send a message instead"
            )
        if turn.live or not recent:
            return None
        if not turn.emergency:
            return "you called them a few minutes ago. Send a message instead"
        if any(r["state"] == "missed" for r in recent):
            return "they didn't answer a few minutes ago. Send a message instead"
        return None

    def _done(self, ring: dict[str, Any], state: Optional[str]) -> None:
        """How the call went; ``None``: their phone never rang."""
        self._following.discard(ring["at"])
        try:
            rings = [r for r in self._rings() if r["at"] != ring["at"]]
            self._write(self._folder / RINGS, [*rings, {**ring, "state": state}] if state else rings)
        except (OSError, ValueError, KeyError, TypeError):
            log.exception("calls: couldn't note how the call went")

    async def _ring(self, who: PrincipalRecord, opening: str, ring: dict[str, Any], read_page: str = "") -> tuple[bool, str]:
        try:
            reader, writer = await asyncio.open_unix_connection(str(self._folder / BRIDGE))
        except OSError:
            return False, "unavailable"
        try:
            writer.write(json.dumps({"op": "call", "to": who.id, "opening": opening, **({"read_page": read_page} if read_page else {})}).encode() + b"\n")
            await writer.drain()
            answer = json.loads(await asyncio.wait_for(reader.readline(), RING_TIMEOUT_S))
        except (OSError, ValueError, asyncio.TimeoutError):
            writer.close()
            return False, "failed"
        if not answer.get("ok"):
            writer.close()
            error = str(answer.get("error"))
            if error == "no_page":
                items = "".join(f"\n{x}" for x in answer.get("items") or ())
                return False, f"no_page:{_NO_PAGE.get(str(answer.get('why')), _NO_PAGE_ELSE)}{items}"
            return False, error if error in _ERRORS else "failed"
        task = asyncio.create_task(self._follow(who, ring, reader, writer))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return True, ""

    async def _follow(self, who: PrincipalRecord, ring: dict[str, Any], reader: Any, writer: Any) -> None:
        """Wait for them to answer; the turn that called is long over."""
        try:
            status = json.loads(await asyncio.wait_for(reader.readline(), ANSWER_TIMEOUT_S)).get("status")
        except (OSError, ValueError, asyncio.TimeoutError):
            status = "no_answer"
        finally:
            writer.close()
        answered = status == "answered"
        self._done(ring, "answered" if answered else "missed")
        if not answered:
            self._on_no_answer(spoken_name(who))

    async def hang_up(self) -> bool:
        """End the call that is going on, after what she still has to say."""
        return (await self._ask(op="hang_up")).get("ok") is True

    async def learn_voice(self, stop: bool = False) -> dict[str, Any]:
        """Learn the voice of whoever asks for it in the running turn, if that was said
        on the phone. The console knows whose voice it was and decides."""
        a = self._answering
        if a is None or a.mode != "call" or a.stopped.is_set():
            return {"ok": False, "error": "not_now"}
        return await self._ask(op="learn_voice", at=a.at, stop=stop)

    async def audio(self, **req: Any) -> dict[str, Any]:
        """``conversation_audio``: for whoever the running turn is for, in their own conversation. Only
        a turn on what they have just said or written may start something; the console sees to that."""
        turn, a = self._turn, self._answering
        if turn is None or not turn.person or turn.person not in audio_for(self._speaking)[0]:
            return {"ok": False, "error": "not_theirs"}
        if a is not None and a.stopped.is_set() and req.get("do") in ("play", "resume", "seek"):
            return {"ok": False, "error": "spoke_again"}
        return await self._ask(**req, op="audio", person=turn.person, live=turn.live, at=a.last if a is not None else "")

    async def _ask(self, **req: Any) -> dict[str, Any]:
        try:
            reader, writer = await asyncio.open_unix_connection(str(self._folder / BRIDGE), limit=1 << 20)
            try:
                writer.write(json.dumps(req).encode() + b"\n")
                await writer.drain()
                got = json.loads(await asyncio.wait_for(reader.readline(), 60 if req.get("op") == "audio" else 5))
                return got if isinstance(got, dict) else {}
            finally:
                writer.close()
        except (OSError, ValueError, asyncio.TimeoutError):
            return {}


def _chat_log(chat_dir: Optional[pathlib.Path], thread: Optional[str]) -> Optional[pathlib.Path]:
    return chat_dir / (f".chat-{thread}.jsonl" if thread else ".chat.jsonl") if chat_dir else None


def drop_no_answer_surface(surface_dir: pathlib.Path, name: str) -> None:
    """Let her know, as a thought of her own, so she can write instead."""
    now = time.strftime("%Y-%m-%dT%H-%M-%S")
    tmp = surface_dir / f".tmp-{now}-call"
    try:
        surface_dir.mkdir(parents=True, exist_ok=True)
        tmp.write_text(
            f"""---
priority: action
type: call-not-answered
reply_expected: false
created: {time.strftime("%Y-%m-%d")}
source: speaking
---

# {name} didn't answer your call

You just called {name} on Signal and nobody picked up. Don't call again. If it
still matters, send {name} a short message saying what it was about.
""",
            encoding="utf-8",
        )
        os.replace(tmp, surface_dir / f"{now}-call-not-answered.md")
    except OSError:
        log.exception("calls: couldn't note the unanswered call")
