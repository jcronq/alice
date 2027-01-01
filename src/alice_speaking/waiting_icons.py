"""The ⏳ on a Signal message that waits, and that it never stays there.

Signal keeps one reaction per person per message, so the next one takes its
place: 👀 when Alice reads the message, or whatever comes after. For that to
hold:

* the reactions on one message go out one after the other, in the order they
  were asked for: a slow ⏳ can't land on top of the 👀, nor that on a ✅;
* a ⏳ whose message has been read before it went out isn't sent any more;
* which messages show one is on disk. After a restart those get the 👀 (what
  they said is picked up from the journals), and a 👀 that failed is tried again.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import pathlib
from contextlib import asynccontextmanager
from typing import AsyncIterator, Awaitable, Callable, Optional

log = logging.getLogger(__name__)

__all__ = ["WaitingIcons"]

#: ``(address, timestamp)`` of a message in a direct chat, or in a group.
Key = tuple[str, int]
_AGAIN_AFTER_S = 3.0


class WaitingIcons:
    def __init__(
        self, send: Callable[[str, int, str, str], Awaitable[None]], path: Optional[pathlib.Path] = None
    ) -> None:
        self._send = send
        self._path = path
        self._waiting: set[Key] = set()        # to get a ⏳, or has it
        self._shown: set[Key] = self._load()   # has it on their phone
        self._old = set(self._shown)           # from before the restart
        self._last: dict[Key, asyncio.Event] = {}  # the last in line for a message
        self._tasks: set[asyncio.Task] = set()

    def waits(self, address: str, ts: int) -> bool:
        return (address, ts) in self._waiting

    def wait(self, address: str, ts: int, emoji: str, *, after: float = 0.0) -> None:
        """The message waits from now on; show it, or only if it still waits ``after`` seconds."""
        self._waiting.add((address, ts))
        self._run(self._show((address, ts), emoji, after))

    def put(self, address: str, ts: int, emoji: str, *, author: str = "") -> Awaitable[None]:
        """Any other reaction of ours: the message doesn't wait any more. To be awaited; raises
        when it didn't go out. Its place in line is that of this call."""
        key = (address, ts)
        self._waiting.discard(key)
        return self._put(self._in_line(key), key, emoji, author or address)

    def put_soon(self, address: str, ts: int, emoji: str) -> None:
        asyncio.get_running_loop()             # none: raise before there is a coroutine
        self._run(self.put(address, ts, emoji))

    def settle_old(self, emoji: str) -> None:
        """Once, at the start: what waited when the last process ended."""
        old, self._old = self._old, set()
        for key in sorted(old):
            self._run(self._again(key, emoji, key[0], 0.0))

    async def _put(self, line, key: Key, emoji: str, author: str) -> None:
        async with line:
            try:
                await self._send(key[0], key[1], emoji, author)
            except Exception:
                if key in self._shown:
                    self._run(self._again(key, emoji, author))
                raise
            self._gone(key)

    async def _show(self, key: Key, emoji: str, after: float) -> None:
        if after:
            await asyncio.sleep(after)
        if key not in self._waiting:
            return
        async with self._in_line(key):
            if key not in self._waiting:
                return
            # Before it goes out: after a failure nobody knows whether it arrived.
            self._shown.add(key)
            self._save()
            await self._send(key[0], key[1], emoji, key[0])

    async def _again(self, key: Key, emoji: str, author: str, after: float = _AGAIN_AFTER_S) -> None:
        if after:
            await asyncio.sleep(after)
        async with self._in_line(key):
            if key in self._shown:             # else another one has taken its place
                await self._send(key[0], key[1], emoji, author)
                self._gone(key)

    def _in_line(self, key: Key):
        """The place is taken now; ``async with`` waits until it is its turn."""
        before, mine = self._last.get(key), asyncio.Event()
        self._last[key] = mine

        @asynccontextmanager
        async def turn() -> AsyncIterator[None]:
            try:
                if before is not None:
                    await before.wait()
                yield
            finally:
                mine.set()
                if self._last.get(key) is mine:
                    del self._last[key]

        return turn()

    def _run(self, work) -> None:
        async def go() -> None:
            try:
                await work
            except Exception as exc:  # noqa: BLE001 — an icon must never break anything
                log.warning("waiting icon: %s", type(exc).__name__)

        task = asyncio.get_running_loop().create_task(go(), name="sig-waiting-icon")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _gone(self, key: Key) -> None:
        if key in self._shown:
            self._shown.discard(key)
            self._save()

    def _load(self) -> set[Key]:
        if self._path is None:
            return set()
        try:
            return {(str(a), int(ts)) for a, ts in json.loads(self._path.read_text())}
        except FileNotFoundError:
            return set()
        except (OSError, ValueError, TypeError) as exc:
            log.warning("waiting icons: unreadable list (%s)", type(exc).__name__)
            return set()

    def _save(self) -> None:
        if self._path is None:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps(sorted(self._shown)))
            os.replace(tmp, self._path)
        except OSError as exc:
            log.warning("waiting icons: couldn't write the list (%s)", type(exc).__name__)
