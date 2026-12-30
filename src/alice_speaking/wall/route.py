"""Which session a message belongs to, and whom a session can write to. By code, from the way in and the
record of people; nothing here looks at a text."""

from __future__ import annotations

import contextlib
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator, Optional

from core import people
from core.people import Who, is_home_admin

from ..retrieval.cue_query import OWNER_ONLY_TRANSPORTS
from ..signal_group import parse_group_address

SETTING = "public_alice"
OFF, COMPARE, ON = "off", "compare", "on"

ADMIN = "admin"
#: Nobody: dropped, as ever.
NOBODY = ""
#: It can't be told who that is. No turn anywhere, and at most a plain "not right now".
CLOSED = "closed"
#: Fixed words that plain code writes, about a message that has just come from there.
CODE = "code"
_PUBLIC = "public:"

#: Who is speaking. It starts as the admin session, so whoever forgets it reaches home admins only.
SPEAKER: ContextVar[str] = ContextVar("alice_speaker", default=ADMIN)


@contextlib.contextmanager
def speaking_as(session: str) -> Iterator[None]:
    token = SPEAKER.set(session)
    try:
        yield
    finally:
        SPEAKER.reset(token)


def mode_of(speaking: Any) -> str:
    """What is written there and isn't one of the three counts as ``on``: a typo doesn't open the wall."""
    raw = (speaking or {}).get(SETTING)
    if raw is None or raw is False or raw == OFF:
        return OFF
    return COMPARE if raw == COMPARE else ON


@dataclass(frozen=True)
class Route:
    session: str
    who: Who = field(default_factory=Who)

    @property
    def public(self) -> bool:
        return self.session.startswith(_PUBLIC)


def person_session(who: Who) -> str:
    return f"{_PUBLIC}agent:{who.agent}" if who.as_agent else f"{_PUBLIC}person:{who.id}"


def group_session(transport: str, group: str) -> str:
    return f"{_PUBLIC}group:{transport}:{group}"


def group_of(transport: str, address: str) -> str:
    """The group behind an address, else ""."""
    if transport == "signal":
        return parse_group_address(address) or ""
    return address if transport == "discord" and address.startswith("channel:") else ""


class Router:
    """``book``: gives the address book. ``owner_name``: from the personae, for when the record can't say."""

    def __init__(self, book: Callable[[], Any], owner_name: Callable[[], str], comparing: Callable[[], bool] = lambda: False) -> None:
        self._get_book, self._owner_name, self._comparing = book, owner_name, comparing
        #: Requests that have no lasting address (a connection, a call from the game), and whose they are.
        self._open: dict[tuple[str, str], tuple[str, str, str]] = {}

    @property
    def _book(self) -> Any:
        return self._get_book()

    @property
    def people(self) -> Optional[people.People]:
        return getattr(self._book, "people", None)

    @property
    def record_counts(self) -> bool:
        """Only once it is ``on``; for comparing, as soon as there is one."""
        p = self.people
        return p is not None and not p.record.broken and (p.mode == people.ON or p.mode == people.COMPARE and self._comparing())

    def who(self, way: str, address: str) -> Who:
        return self.people.person_of(way, address) if self.people is not None else Who(way=way)

    def session_for(self, way: str, address: str, group: str = "") -> Route:
        """``way``: signal, console, discord, gmail, modern-mud, a2a, cli, ws, viewer-chat."""
        if not self.record_counts:
            return Route(ADMIN if not group and self._is_owner_by_book(way, address) else CLOSED)
        if group:
            who = self.who(way, address)
            return Route(NOBODY if who.blocked else group_session(way, group), who)
        who = self.who(way, address)
        if not who.known or who.blocked:
            return Route(NOBODY, who)
        return Route(ADMIN if self.is_home(who) else person_session(who), who)

    @staticmethod
    def is_home(who: Who) -> bool:
        return who.known and not who.blocked and not who.as_agent and (who.is_owner or is_home_admin(who))

    def _is_owner_by_book(self, way: str, address: str) -> bool:
        if way in OWNER_ONLY_TRANSPORTS:
            return True
        name, book = self._owner_name(), self._book
        if way == "console":
            owner, found = book._find(name or ""), book._find(address)
            return owner is not None and found is not None and owner.id == found.id
        return _by_book(book, name, address, way)

    # -- whom a session can write to ----------------------------------------------

    def came_from(self, session: str, transport: str, address: str, way: str, whose: str) -> None:
        if transport == "signal":
            return                      # there everybody is looked up again before each message
        self._open.pop((transport, address), None)
        self._open[(transport, address)] = (session, way, whose)
        while len(self._open) > 200:
            self._open.pop(next(iter(self._open)))

    def may_reach(self, speaker: str, transport: str, address: str) -> bool:
        if speaker == CODE:
            return True
        group = group_of(transport, address)
        if group:
            return speaker == group_session(transport, group)
        # A request without an address of its own: whoever made it is looked up again.
        session, way, whose = self._open.get((transport, address), ("", transport, address))
        return (not session or session == speaker) and self.session_for(way, whose).session == speaker


def _by_book(book: Any, name: Optional[str], address: str, way: str) -> bool:
    """The owner by the old address book alone: the record, broken or off, isn't asked."""
    owner = book._find(name or "")
    pid = book._native_index.get((way, address))
    if owner is None or pid is None:
        return False
    behalf = book._by_id[pid].acts_on_behalf_of if way == "cli" else None
    meant = book._find(behalf) if behalf else None
    return pid == owner.id or meant is not None and meant.id == owner.id


__all__ = ["ADMIN", "CLOSED", "CODE", "COMPARE", "NOBODY", "OFF", "ON", "Route", "Router", "SETTING", "SPEAKER",
           "group_of", "group_session", "mode_of", "person_session", "speaking_as"]
