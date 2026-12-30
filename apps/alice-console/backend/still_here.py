"""Streams and sockets that stay open: is that person still signed in?

A request is checked when it comes in. A chat stream or a WebSocket then stays open for
hours, so it is checked again every few seconds and ends when a new request of the same
browser would be turned away: signed out everywhere, removed from principals.yaml, another
role, the cookie run out. The browser connects again by itself, and gets the sign-in page
if it has to.

One look isn't enough to end anything: a file may be being written just then.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any, AsyncIterator, Callable

log = logging.getLogger("alice-console.still_here")

EVERY_S = 3.0
TRIES = 3                    # so many looks in a row have to say "gone"
AGAIN_S = 0.5
LEAVE_S = 5.0                # a socket's handler has so long to clear up


class StillHere:
    """``who()`` says whose session it is and what it may see; ``None`` if it isn't one."""

    def __init__(self, who: Callable[[], Any]) -> None:
        self._who = who
        self._was = who()
        self._next = self._now() + EVERY_S

    @staticmethod
    def _now() -> float:
        return asyncio.get_running_loop().time()

    def _same(self) -> bool:
        try:
            return self._was is not None and self._who() == self._was
        except Exception:  # noqa: BLE001 — can't tell: looked at again
            log.exception("the check of an open connection failed")
            return False

    async def gone(self) -> bool:
        """Looks at most every :data:`EVERY_S`; in between the answer is no."""
        if self._now() < self._next:
            return False
        for i in range(TRIES):
            if i:
                await asyncio.sleep(AGAIN_S)
            if self._same():
                self._next = self._now() + EVERY_S
                return False
        log.info("an open connection ends: its session is gone")
        return True

    async def until_gone(self) -> None:
        while not await self.gone():
            await asyncio.sleep(max(0.01, self._next - self._now()))


async def while_here(stream: AsyncIterator[bytes], here: StillHere) -> AsyncIterator[bytes]:
    """The frames of ``stream`` until the session is gone, also while nothing comes."""
    coming: asyncio.Future | None = None
    try:
        while True:
            coming = coming or asyncio.ensure_future(stream.__anext__())
            await asyncio.wait({coming}, timeout=EVERY_S)
            if await here.gone():
                return
            if not coming.done():
                continue
            frame, coming = coming, None
            try:
                out = frame.result()
            except StopAsyncIteration:
                return
            yield out
    finally:
        if coming is not None:
            coming.cancel()
            await asyncio.gather(coming, return_exceptions=True)
        with contextlib.suppress(Exception):
            await stream.aclose()  # type: ignore[attr-defined]


async def socket_while_here(app: Callable, scope: dict, receive: Callable, send: Callable, here: StillHere) -> None:
    """Run a WebSocket's handler. When the session is gone the socket is closed, and the
    handler sees that as a client that has left."""
    gone = asyncio.Event()

    async def watch() -> None:
        await here.until_gone()
        gone.set()
        with contextlib.suppress(Exception):   # it may have closed by itself
            await send({"type": "websocket.close", "code": 1008})

    async def receive_() -> dict:
        if not gone.is_set():
            jobs = [asyncio.ensure_future(receive()), asyncio.ensure_future(gone.wait())]
            try:
                await asyncio.wait(jobs, return_when=asyncio.FIRST_COMPLETED)
                if not gone.is_set():
                    return jobs[0].result()
            finally:
                for j in jobs:
                    j.cancel()
                await asyncio.gather(*jobs, return_exceptions=True)
        return {"type": "websocket.disconnect", "code": 1008}

    async def send_(message: dict) -> None:
        if not gone.is_set():
            await send(message)

    handler, guard = asyncio.ensure_future(app(scope, receive_, send_)), asyncio.ensure_future(watch())
    try:
        await asyncio.wait({handler, guard}, return_when=asyncio.FIRST_COMPLETED)
        if not handler.done():
            await asyncio.wait({handler}, timeout=LEAVE_S)
        if handler.done():
            handler.result()
    finally:
        for j in (handler, guard):
            j.cancel()
        await asyncio.gather(handler, guard, return_exceptions=True)
