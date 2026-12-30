"""Who somebody is, and what they may do: :meth:`People.person_of` and :meth:`People.may`."""

from __future__ import annotations

import logging
import os
import pathlib
import threading
import time
from dataclasses import dataclass, replace
from typing import Any, Callable, Iterable, Optional, TypeVar

from .record import (
    COMPARE, HOME_ADMINS, LIKELY, OFF, ON, PUBLIC, SURE, WAYS, Agent, Broken, Person, Record, address, catalogue,
    mode_in, outer, parse,
)

log = logging.getLogger("alice.people")
T = TypeVar("T")

#: The same difference is reported once in this time.
AGAIN_S = 3600.0
STRANGER, BLOCKED, NOT_GIVEN, NEEDS_A_YES = "stranger", "blocked", "not given", "needs a yes"


@dataclass(frozen=True)
class Who:
    """Somebody, as they came in. Good for one request: look them up anew for the next."""

    person: Optional[Person] = None
    way: str = ""
    sure: str = ""
    #: Id of the agent that speaks, when it isn't the person.
    agent: str = ""
    _agent: Optional[Agent] = None

    @property
    def id(self) -> str:
        return self.person.id if self.person else ""

    @property
    def speaker(self) -> str:
        """Id of whoever it is, person or agent. "" for a stranger."""
        return self.agent or self.id

    @property
    def known(self) -> bool:
        return bool(self.speaker)

    @property
    def as_agent(self) -> bool:
        """On this machine an agent types for its person. Anywhere else it is somebody's agent."""
        return bool(self.agent) and not (self.way == "cli" and self.person is not None)

    @property
    def blocked(self) -> bool:
        return any(x.blocked for x in (self.person, self._agent) if x is not None)

    is_owner: bool = False

    @property
    def ring(self) -> str:
        if not self.known or self.blocked:
            return PUBLIC
        theirs = self.person.ring if self.person else ""
        if not self.as_agent:
            return theirs
        return outer(self._agent.ring, theirs) if theirs else self._agent.ring


class People:
    """The people file, read again when it changes. Never raises: what can't be told is a no."""

    def __init__(self, path: os.PathLike | str) -> None:
        self.path = pathlib.Path(path)
        #: Told of each difference in ``compare``: ``(place, old, new)``, ids and yes or no, never words or addresses.
        self.on_difference: Optional[Callable[[str, Any, Any], None]] = None
        self._lock = threading.Lock()
        self._stamp: Any = ()
        self._record = Record()
        self._told: dict[Any, float] = {}

    # -- reading ------------------------------------------------------------------

    @property
    def record(self) -> Record:
        try:
            st = self.path.stat()
            stamp: Any = (st.st_mtime_ns, st.st_size, st.st_ino)
        except (FileNotFoundError, NotADirectoryError):
            stamp = None
        except OSError:
            stamp = "unreadable"
        with self._lock:
            if stamp != self._stamp:
                self._record, self._stamp = self._read(stamp), stamp
            return self._record

    def _read(self, stamp: Any) -> Record:
        if stamp is None:
            return Record()                        # no file: nothing of this is there
        try:
            text = self.path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as e:
            log.error("the people file can't be read (%s): nobody is let in by it", type(e).__name__)
            return Record(mode=self._record.mode if self._stamp else ON, broken="can't be read")
        try:
            got = parse(text)
        except Exception as e:  # noqa: BLE001 — whatever is wrong with it, it is no answer
            why = str(e) if isinstance(e, Broken) else type(e).__name__
            log.error("the people file is broken (%s): nobody is let in by it", why)
            return Record(mode=mode_in(text), broken=why)
        log.info("people: %s, %d there", got.mode, sum(not p.removed for p in got.people.values()))
        return got

    @property
    def mode(self) -> str:
        return self.record.mode

    @property
    def version(self) -> Any:
        """Changes with the file."""
        self.record  # noqa: B018 — reads it
        return self._stamp

    # -- who ----------------------------------------------------------------------

    def person_of(self, way: str, given: str) -> Who:
        """Whoever this address of this way belongs to. Unknown, or removed: a stranger."""
        if way not in WAYS or not isinstance(given, str) or not given.strip():
            return Who(way=way)
        rec, a = self.record, address(way, given)
        found = rec.ways.get((way, a))
        if found is None and way == "calls":
            found = rec.ways.get(("signal", a))           # the same number rings
        return self._who(rec, *found, way) if found else Who(way=way)

    def again(self, person_id: str, way: str, agent: str = "") -> Who:
        """The person, or the agent of theirs, that code has carried on by id. Looked up anew."""
        rec = self.record
        if agent:
            if (a := rec.agents.get(agent)) is None or a.person != (person_id or ""):
                return Who(way=way)
        elif person_id not in rec.people:
            return Who(way=way)
        return self._who(rec, person_id, agent, way)

    def by_id(self, some_id: str, way: str = "") -> Who:
        """By the id of a person or an agent. Without a way it is never ``sure``."""
        a = self.record.agents.get(some_id)
        return self.again(a.person, way, a.id) if a else self.again(some_id, way)

    def named(self, name: str) -> Who:
        """By id or name, in any case. For whom to write to, not for who somebody is."""
        rec, low = self.record, (name or "").strip().lower()
        if not low:
            return Who()
        there = [*(p for p in rec.people.values() if not p.removed), *rec.agents.values()]
        for hit in ([x for x in there if x.id.lower() == low], [x for x in there if x.name.lower() == low]):
            if len(hit) == 1:
                return self.by_id(hit[0].id)
        return Who()

    def _who(self, rec: Record, pid: str, aid: str, way: str) -> Who:
        person, agent = rec.people.get(pid), rec.agents.get(aid)
        if pid and (person is None or person.removed):
            return Who(way=way)
        who = Who(person, way, WAYS.get(way, LIKELY), aid, agent)
        return replace(who, is_owner=bool(pid) and pid == rec.owner and not who.as_agent)

    @property
    def everybody(self) -> tuple[Who, ...]:
        """All who are there, agents too."""
        rec = self.record
        who = (self.by_id(i) for i in (*(p.id for p in rec.people.values() if not p.removed), *rec.agents))
        return tuple(w for w in who if w.known)

    # -- what they may ----------------------------------------------------------------

    def why_not(self, who: Who, permission: str, within: Optional[Iterable[str]] = None) -> str:
        """What the record says: "" for yes, else :data:`STRANGER`, :data:`BLOCKED`, :data:`NOT_GIVEN` or
        :data:`NEEDS_A_YES`. ``within``: all that the agent who does it may do."""
        if not isinstance(who, Who) or not who.known:
            return STRANGER
        if who.blocked:
            return BLOCKED
        if within is not None and (isinstance(within, str) or permission not in within):
            return NOT_GIVEN
        rec, cat = self.record, catalogue()
        if who.person is not None and not self._has(rec, who.person, permission):
            return NOT_GIVEN
        if who.as_agent and permission not in self._of_roles(rec, who._agent.roles):
            return NOT_GIVEN
        return NEEDS_A_YES if cat.big(permission) and who.sure != SURE else ""

    @staticmethod
    def _of_roles(rec: Record, roles: Iterable[str]) -> frozenset[str]:
        return catalogue().everybody.union(*(rec.roles.get(r, frozenset()) for r in roles))

    def _has(self, rec: Record, person: Person, permission: str) -> bool:
        # The owner and the rights are those of the record now, not of when they came in.
        now = rec.people.get(person.id)
        if now is None or now.removed or now.blocked:
            return False
        return now.id == rec.owner or permission in self._of_roles(rec, rec.roles if now.home_admin else now.roles)

    def would(self, who: Who, permission: str, within: Optional[Iterable[str]] = None) -> bool:
        """By the record alone, whether it counts yet or not. For comparing; everything else asks :meth:`may`."""
        return not self.why_not(who, permission, within)

    def may(self, who: Who, permission: str, within: Optional[Iterable[str]] = None) -> bool:
        """The answer that counts today: by the record when it is ``on``, only the owner on ``compare``, else nobody."""
        mode = self.mode
        return (mode == ON or mode == COMPARE and isinstance(who, Who) and who.is_owner) and self.would(who, permission, within)

    # -- beside the old lists -----------------------------------------------------------

    def settle(self, place: str, old: T, new: Callable[[], T], closed: T) -> T:
        """The answer of a place that had lists of its own. ``off``: the old one, and nothing else happens.
        ``compare``: both are worked out, the old one counts. ``on``: the new one; ``closed`` if that fails."""
        rec = self.record
        if rec.mode == OFF:
            return old
        if rec.broken:
            if rec.mode == ON:
                return closed
            self._differs("the file", "", "broken")
            return old
        try:
            got = new()
        except Exception:  # noqa: BLE001 — unsure means no
            log.exception("people: %s couldn't be worked out", place)
            got = closed
        if rec.mode == ON:
            return got
        if got != old:
            self._differs(place, old, got)
        return old

    def _differs(self, place: str, old: Any, new: Any) -> None:
        key, now = (place, repr(old), repr(new)), time.monotonic()
        with self._lock:
            if now - self._told.get(key, -AGAIN_S) < AGAIN_S:
                return
            if len(self._told) > 2000:
                self._told.clear()
            self._told[key] = now
        try:
            if self.on_difference is not None:
                self.on_difference(place, old, new)
            else:
                log.info("people differ: %s: %r, by the record %r", place, old, new)
        except Exception:  # noqa: BLE001 — telling must not change the answer
            log.exception("people: a difference couldn't be told")


def is_home_admin(who: Who) -> bool:
    return who.ring == HOME_ADMINS and not who.as_agent


def file_in(mind: os.PathLike | str) -> pathlib.Path:
    return pathlib.Path(mind) / "config" / "people" / "people.yaml"


_open: dict[str, People] = {}


def at(mind: os.PathLike | str) -> People:
    """The one of this mind."""
    path = file_in(mind)
    return _open.setdefault(str(path), People(path))
