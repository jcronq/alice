"""The Echos in the settings, and which of them answers.

The settings are one file on the console's machine (``ALICE_CONSOLE_ECHO_CONFIG``), looked at
every few seconds. No file, ``enabled`` not ``true``, or anything in it that can't be right:
no Echo is connected to.
"""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import time
from collections import deque
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Awaitable, Callable

import yaml

from ..calls.phrases import Phrases
from ..calls.session import TAIL_S, Deps
from .guest import NO_MODEL, NOT_FOR_YOU
from .link import PORT, EchoAt, Link
from .sound import EchoAudio
from .visit import LATER, LATER_GUEST, Visit
from .who import MULTIPLE

log = logging.getLogger("alice-console.echo")

LOOK_S = 5.0
SAME_WORD_S = 0.7            # Echos that woke within this of each other heard the same word
FOLLOW_S = 6.0
_ROOM = re.compile(r"[A-Za-z][A-Za-z0-9 '-]{0,29}")
_PERSON = re.compile(r"[a-z][a-z0-9_-]{0,31}")


@dataclass(frozen=True)
class Settings:
    echos: tuple[EchoAt, ...]
    people: tuple[str, ...]
    model: str = ""
    follow_s: float = FOLLOW_S
    word: str = ""                     # it is sent along, and looked at again (word.py)


def _at_home(address: str) -> str:
    """Only an address, and only one of the home network: a name could lead anywhere."""
    ip = ipaddress.ip_address(address)
    if not ip.is_private or ip.is_unspecified or ip.is_multicast:
        raise ValueError("an Echo's address has to be one of the home network")
    return str(ip)


def parse(text: str) -> Settings | None:
    """``None``: off. ``ValueError``: something is wrong, so off as well."""
    d = yaml.safe_load(text)
    if not isinstance(d, dict) or d.get("enabled") is not True:
        return None
    echos = []
    for e in d.get("echos") or []:
        room, port = str(e["room"]).strip(), int(e.get("port") or PORT)
        if not _ROOM.fullmatch(room) or not 1024 <= port <= 65535:
            raise ValueError("room or port")
        echos.append(EchoAt(room, _at_home(str(e["address"])), port, str(e.get("name") or "")))
    people = tuple(str(p) for p in d.get("people") or [])
    if len({e.room for e in echos}) < len(echos) or len({(e.address, e.port) for e in echos}) < len(echos):
        raise ValueError("a room or an address stands there twice")
    if not all(_PERSON.fullmatch(p) and p not in (MULTIPLE, "unknown", "short") for p in people):
        raise ValueError("people")
    follow = float(d.get("follow_up_seconds", FOLLOW_S))
    if not 0 <= follow <= 20:
        raise ValueError("follow_up_seconds")
    word = " ".join(str(d.get("wake_word") or "").lower().split())
    if word and not re.fullmatch(r"[a-z]+(?: [a-z]+)?", word):
        raise ValueError("wake_word")
    return Settings(tuple(echos), people, str(d.get("guest_model") or ""), follow, word)


class House:
    def __init__(self, config: Path, deps: Deps, *, post: Callable[..., Awaitable[None]],
                 thread_of: Callable[[str], "str | None"], tell: Callable[..., bool] = lambda **_d: False) -> None:
        """``post``: text, thread, client_id, context → into the chat. ``thread_of``: a
        person → their chat; ``None`` is the owner's."""
        self._config, self._post, self._thread_of, self.tell = config, post, thread_of, tell
        self._deps = replace(deps, post=self._into_chat)
        self._phrases = Phrases()
        self._settings: Settings | None = None
        self._read: tuple[float, int] | None = None
        self.links: dict[EchoAt, asyncio.Task] = {}
        self.visits: dict[Link, Visit] = {}
        self._recent: deque[Visit] = deque(maxlen=8)
        self._running: set[asyncio.Task] = set()
        self._posting = asyncio.Lock()
        self._posted_at = 0
        self._preparing: asyncio.Task | None = None

    # ── on and off ──

    async def run(self) -> None:
        try:
            while True:
                self._look()
                if self._settings is not None and (self._preparing is None or self._preparing.done()):
                    self._preparing = asyncio.create_task(
                        self._phrases.prepare((), (LATER, LATER_GUEST, NO_MODEL, NOT_FOR_YOU)))
                await asyncio.sleep(LOOK_S)
        finally:
            if self._preparing is not None:
                self._preparing.cancel()
            self._follow(None)
            if self._running:
                await asyncio.wait(self._running, timeout=5)

    def _look(self) -> None:
        try:
            st = self._config.stat()
            now = (st.st_mtime_ns, st.st_size)
        except OSError:
            now = None
        if now == self._read and (now is not None or self._settings is None):
            return
        self._read, new = now, None
        if now is not None:
            try:
                new = parse(self._config.read_text())
                for person in new.people if new is not None else ():
                    self._thread_of(person)    # is there such a person?
            except (OSError, ValueError, TypeError, KeyError, AttributeError, yaml.YAMLError) as e:
                new = None
                log.warning("echo: the settings can't be used (%s), so it is off", type(e).__name__)
        self._follow(new)

    def _follow(self, new: Settings | None) -> None:
        old, self._settings = self._settings, new
        for at, task in list(self.links.items()):
            if new is None or at not in new.echos or new != old:
                task.cancel()
                del self.links[at]
        for link, visit in list(self.visits.items()):
            if link.at not in self.links:
                visit.over("switched_off")
        for at in new.echos if new is not None else ():
            if at not in self.links:
                self.links[at] = asyncio.create_task(Link(at, self._begins, self._lost).run())
        if (new is None) != (old is None):
            log.info("echo: %s", "off" if new is None else f"on, in {len(new.echos)} room(s)")

    # ── conversations ──

    def _begins(self, link: Link) -> EchoAudio | None:
        """The wake word was heard, or the button pressed."""
        s = self._settings
        if s is None or link.at not in self.links:
            return None
        sound = EchoAudio(link.send, lambda: link.up, link.drain)
        threads = tuple(dict.fromkeys([None, *map(self._thread_of, s.people)]))
        visit = Visit(self, link.at.room, sound, self._deps, self._phrases,
                      people=s.people, threads=threads, model=s.model, follow_s=s.follow_s, word=s.word)
        self.visits[link] = visit
        self._recent.append(visit)

        async def run() -> None:
            try:
                await visit.run()
            finally:
                if link.hears is sound:
                    link.hears = None
                if self.visits.get(link) is visit:
                    del self.visits[link]
                log.info("echo: %s: over (%s)", link.at.room, visit.reason)

        t = asyncio.create_task(run())
        self._running.add(t)
        t.add_done_callback(self._running.discard)
        return sound

    def _lost(self, link: Link) -> None:
        link.hears = None
        if (visit := self.visits.get(link)) is not None:
            visit.over("line_lost")

    def claims(self, visit: Visit) -> bool:
        """The first sentence is complete. If several Echos heard the same wake word, the one
        that hears the voice most clearly answers, and the others are quiet. Wyoming leaves
        that to the server: the Echos settle it among themselves only for Home Assistant."""
        same = [v for v in self._recent if abs(v.began - visit.began) <= SAME_WORD_S]
        others = [v for v in same if v is not visit]
        if any(v.answers_here or (v.hears_somebody and v.clearness > visit.clearness) for v in others):
            return False
        for v in others:
            v.over("another_echo")
        return True

    # ── the chat ──

    def thread(self, may: str) -> "str | None":
        """Whose chat it goes to. Several people at once: the owner's."""
        return None if may == MULTIPLE else self._thread_of(may)

    async def _into_chat(self, text: str, _thread: "str | None", client_id: str, about: dict[str, Any]) -> None:
        who = about.get("who") or {}
        may = who.get("may") or ""
        if self._settings is None or not may or (may != MULTIPLE and may not in self._settings.people):
            raise PermissionError("not a voice that may")
        async with self._posting:              # two messages are told apart by their second
            while int(time.time()) == self._posted_at:
                await asyncio.sleep(0.02)
            await self._post(text, self.thread(may), client_id, str(about.get("room") or ""),
                             {k: v for k, v in about.items() if k not in ("who", "room")}, who["speaker"])
            self._posted_at = int(time.time())

    async def visit_of(self, thread: "str | None", at: str) -> Visit | None:
        """In which conversation was the message from ``at`` in this chat said? Its row in
        the chat may not have been read yet."""
        until = time.monotonic() + 1.0
        while (v := next((v for v in self._recent if v.was_said(thread, at)), None)) is None:
            if time.monotonic() > until:
                return None
            await asyncio.sleep(TAIL_S)
        return None if v.ended else v

    def heard(self, row: dict[str, Any]) -> bool:
        """Has this message of hers been said aloud?"""
        return any(str(row.get("id")) in v.said for v in self._recent)
