"""The connection to one Echo. Alice calls the Echo, never the other way round, so only an
address in the settings can ever be heard.

Wyoming knows neither keys nor names that prove anything. The name the Echo gives is
compared with the settings, which finds a mix-up, not an attacker.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any, Callable, Protocol

from . import wyoming

log = logging.getLogger("alice-console.echo")

PORT = 16700
CONNECT_S = 5.0
AGAIN_S = (1.0, 2.0, 5.0, 10.0, 30.0)
PING_S = 10.0
SILENT_S = 25.0              # not even an answer to a ping
HIGH = 1 << 20               # so much is waiting to be sent: nobody reads it
WRONG_S = 300.0


@dataclass(frozen=True)
class EchoAt:
    room: str
    address: str
    port: int = PORT
    name: str = ""                     # as the Echo calls itself; "": any


class Hears(Protocol):
    """A conversation, as far as the link needs one."""

    @property
    def closed(self) -> bool: ...
    def feed(self, pcm: bytes) -> None: ...
    def played(self) -> None: ...
    def again(self) -> None: ...


class Link:
    def __init__(self, at: EchoAt, begins: Callable[["Link"], "Hears | None"], lost: Callable[["Link"], None]) -> None:
        self.at = at
        self._begins, self._lost = begins, lost
        self.hears: Hears | None = None        # the conversation that is going on
        self._w: asyncio.StreamWriter | None = None
        self._known = False                    # it has said its name, and that was right
        self.version = ""

    @property
    def up(self) -> bool:
        return self._w is not None and not self._w.is_closing()

    def send(self, type_: str, data: dict[str, Any] | None = None, payload: bytes = b"") -> None:
        if self.up:
            if self._w.transport.get_write_buffer_size() > HIGH:
                log.warning("echo: %s doesn't take what is sent, so the line is closed", self.at.room)
                self._w.transport.abort()
                return
            self._w.write(wyoming.encode(type_, data, payload))

    async def drain(self) -> None:
        if self.up:
            await self._w.drain()

    async def run(self) -> None:
        tries = 0
        while True:
            began, wait = time.monotonic(), 0.0
            try:
                r, self._w = await asyncio.wait_for(
                    asyncio.open_connection(self.at.address, self.at.port, limit=wyoming.MAX_HEADER), CONNECT_S)
                wait = await self._talk(r)
            except (OSError, asyncio.TimeoutError, wyoming.BadEvent) as e:
                if tries == 0:
                    log.info("echo: %s: no line (%s)", self.at.room, type(e).__name__)
            except Exception as e:  # noqa: BLE001 — whatever it was, that Echo is tried again
                log.warning("echo: %s: %s", self.at.room, type(e).__name__)
            finally:
                w, self._w, self._known = self._w, None, False
                if w is not None:
                    w.close()
                if self.hears is not None:
                    self._lost(self)
            tries = 0 if time.monotonic() - began > 60 else tries + 1
            await asyncio.sleep(wait or AGAIN_S[min(tries, len(AGAIN_S)) - 1])

    async def _talk(self, r: asyncio.StreamReader) -> float:
        """Until the line is closed. Returns how long to stay away; 0: as usual."""
        self.send("describe")
        last, waiting = time.monotonic(), False
        while True:
            reading = asyncio.ensure_future(wyoming.read(r))
            while not (await asyncio.wait({reading}, timeout=PING_S))[0]:
                if waiting and time.monotonic() - last > SILENT_S:
                    reading.cancel()
                    log.info("echo: %s is silent", self.at.room)
                    return 0.0
                self.send("ping")
                waiting = True
            ev = reading.result()
            if ev is None:
                return 0.0
            last, waiting = time.monotonic(), False
            if ev.type == "info":
                if not self._hello(ev.data):
                    return WRONG_S
            elif self._known:
                self._take(ev)

    def _hello(self, info: dict[str, Any]) -> bool:
        sat = info.get("satellite")
        name = str(sat.get("name") or "") if isinstance(sat, dict) else ""
        if not isinstance(sat, dict) or (self.at.name and name != self.at.name):
            log.warning("echo: at the address for %s is something else, so it isn't used", self.at.room)
            return False
        if not self._known:
            self._known, self.version = True, str(sat.get("version") or "")[:40]
            self.send("run-satellite")
            self.send("audio-stop")            # whatever a broken line has left open there
            log.info("echo: %s is there", self.at.room)
        return True

    def _take(self, ev: wyoming.Event) -> None:
        if ev.type == "run-pipeline":
            if self.hears is not None and not self.hears.closed:
                self.hears.again()
            else:
                self.hears = self._begins(self)
                if self.hears is None:         # not now
                    self.send("error", {"text": "", "code": "stt-no-text-recognized"})
        elif self.hears is not None:
            if ev.type == "audio-chunk":
                self.hears.feed(ev.payload)
            elif ev.type == "played":
                self.hears.played()
