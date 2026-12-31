"""What the owner is told about stopped messages, and his "send it".

A notice goes to his own Signal chat by plain code and is kept until Signal has
taken it. It may quote a private message, so it lives only in a file nobody else
can read, for as long as it is needed: until it is delivered, or until the half
hour is over in which he can let the message go out after all.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import pathlib
import shutil
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Awaitable, Callable, Optional

from .sources import covers

log = logging.getLogger(__name__)

#: How long he can let a stopped message go out as it is.
RELEASE_S = 30 * 60
#: How long a late 👍 still gets an answer.
_REMEMBER_S = 24 * 3600
_RETRY_S = (5, 15, 30, 60, 120, 300)

#: Sends one text to the owner's own chat; returns the Signal timestamps.
Send = Callable[[str], Awaitable[list[int]]]


@dataclass
class Notice:
    text: str
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    made_at: float = field(default_factory=time.time)
    #: Signal timestamps, once delivered: what a reaction or a reply refers to.
    delivered: list[int] = field(default_factory=list)
    delivered_at: float = 0.0
    #: The chat it was for, and the turn it was written in.
    transport: str = ""
    address: str = ""
    turn: str = ""
    #: The stopped message, if he may let it go out: text, files.
    message: str = ""
    files: list[str] = field(default_factory=list)
    #: He can answer this one at all (it is about a stopped message).
    stop: bool = False
    #: He has let it go out, or it can't any more.
    closed: bool = False
    #: Withdrawn, because the message was written anew; that one was "stopped" or "sent".
    replaced: str = ""

    @property
    def releasable(self) -> bool:
        return bool(self.message) and not self.closed

    def expired(self, now: float) -> bool:
        return bool(self.delivered_at) and now - self.delivered_at > RELEASE_S


class Notices:
    def __init__(self, path: pathlib.Path, send: Send) -> None:
        self._path = path
        self._files = path.with_suffix(".files")
        self._send = send
        self._lock = asyncio.Lock()
        self._worker: Optional[asyncio.Task] = None
        self._all: list[Notice] = self._load()

    # -- the file ----------------------------------------------------------

    def _load(self) -> list[Notice]:
        try:
            return [Notice(**row) for row in json.loads(self._path.read_text())]
        except FileNotFoundError:
            return []
        except (OSError, ValueError, TypeError) as exc:
            log.error("privacy notices: can't read the kept ones: %s", type(exc).__name__)
            return []

    def _save(self) -> None:
        now = time.time()
        for n in self._all:
            if n.closed or n.expired(now):
                self._drop_message(n)
        self._all = [n for n in self._all
                     if not n.delivered_at or (n.stop and now - n.delivered_at < _REMEMBER_S)]
        tmp = self._path.with_suffix(".tmp")
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp.unlink(missing_ok=True)
            with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
                json.dump([asdict(n) for n in self._all], f, ensure_ascii=False)
            os.replace(tmp, self._path)
        except OSError as exc:
            log.error("privacy notices: can't keep them on disk: %s", type(exc).__name__)

    def _drop_message(self, n: Notice) -> None:
        n.message = ""
        if n.delivered_at:
            n.text = ""
        for path in n.files:
            with contextlib.suppress(OSError):
                os.unlink(path)
        n.files = []

    def keep_files(self, paths: list[str]) -> list[str]:
        """Copies of a stopped message's files: the staged ones are deleted now."""
        kept = []
        self._files.mkdir(mode=0o700, parents=True, exist_ok=True)
        for path in paths:
            folder = self._files / uuid.uuid4().hex
            folder.mkdir(mode=0o700)
            kept.append(str(shutil.copyfile(path, folder / os.path.basename(path))))
        return kept

    # -- telling him -------------------------------------------------------

    async def tell(self, notice: Notice, *, wait_s: float = 4.0) -> bool:
        """Keep ``notice`` and send it. True once Signal has it; if that takes
        longer than ``wait_s``, it goes on trying by itself."""
        self._all.append(notice)
        self._save()
        self.start()
        deadline = time.monotonic() + wait_s
        while not notice.delivered_at and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        return bool(notice.delivered_at)

    def start(self) -> None:
        """Send whatever hasn't been delivered, also from before a restart, and
        forget the texts when their time is over."""
        if any(n.message for n in self._all):
            asyncio.get_running_loop().call_later(RELEASE_S + 1, self._save)
        if (self._worker is None or self._worker.done()) and any(not n.delivered_at for n in self._all):
            self._worker = asyncio.get_running_loop().create_task(self._deliver(), name="privacy-notices")

    async def _deliver(self) -> None:
        tries = 0
        while (n := next((n for n in self._all if not n.delivered_at), None)) is not None:
            try:
                n.delivered = await self._send(n.text)
                if not n.delivered:
                    raise RuntimeError("Signal didn't confirm it")
            except Exception as exc:  # noqa: BLE001 — kept until it is through
                log.warning("privacy notice not delivered yet (try %d): %s", tries + 1, type(exc).__name__)
                await asyncio.sleep(_RETRY_S[min(tries, len(_RETRY_S) - 1)])
                tries += 1
                continue
            n.delivered_at, tries = time.time(), 0
            self._save()
            if n.message:
                asyncio.get_running_loop().call_later(RELEASE_S + 1, self._save)

    # -- his answer --------------------------------------------------------

    def find(self, timestamp: int) -> Optional[Notice]:
        """The notice about a stopped message that he reacted or replied to."""
        return next((n for n in self._all if n.stop and timestamp in n.delivered), None)

    def open_ones(self) -> list[Notice]:
        now = time.time()
        return [n for n in self._all if n.delivered_at and n.releasable and not n.expired(now)]

    def last_stop(self) -> Optional[Notice]:
        """The last stopped message he heard of and hasn't settled, also one that he
        can't let go out."""
        return max((n for n in self._all if n.stop and n.delivered_at and not n.closed),
                   key=lambda n: max(n.delivered, default=0), default=None)

    def close(self, notice: Notice) -> None:
        notice.closed = True
        self._save()

    def replace(self, transport: str, address: str, text: str, *, turn: str, began: float, by: str) -> bool:
        """``text`` was stopped or sent (``by``): withdraw the notices about older versions of
        it. That is what was stopped in the same chat and in the same turn, or says much the
        same. Not what was stopped after ``began``: she didn't know of that when she wrote this."""
        now, old = time.time(), []
        for n in self._all:
            if (n.stop and not n.closed and not n.expired(now) and (n.transport, n.address) == (transport, address)
                    and n.made_at <= began and (n.turn == turn or covers(text, n.message))):
                n.closed, n.replaced = True, by
                old.append(n)
        if old:
            self._save()
        return bool(old)

    @property
    def lock(self) -> asyncio.Lock:
        return self._lock
