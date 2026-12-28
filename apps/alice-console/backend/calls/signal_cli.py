"""signal-cli's call events and commands, over its JSON-RPC socket.

Its HTTP interface can't deliver call events, so it needs ``--socket`` besides
``--http`` (sandbox/s6/signal-daemon/run, ``SIGNAL_CALLS=1``). Until somebody
subscribes, signal-cli ignores incoming calls altogether.

The socket also carries every message the account receives. Those lines are
dropped unread here and never logged.
"""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any, Awaitable, Callable

log = logging.getLogger("alice-console.calls")

RETRY_S = (1, 2, 5, 15, 30)
REQUEST_TIMEOUT_S = 20.0


class SignalError(RuntimeError):
    pass


class SignalCli:
    def __init__(self, path: Path, on_event: Callable[[dict[str, Any]], None],
                 on_ready: Callable[[], Awaitable[None]], on_lost: Callable[[], None]) -> None:
        self._path = path
        self._on_event, self._on_ready, self._on_lost = on_event, on_ready, on_lost
        self._w: asyncio.StreamWriter | None = None
        self._pending: dict[str, asyncio.Future] = {}
        self._n = 0

    @property
    def connected(self) -> bool:
        return self._w is not None

    async def run(self) -> None:
        """Stay connected until cancelled."""
        failures = 0
        while True:
            try:
                r, self._w = await asyncio.open_unix_connection(str(self._path), limit=1 << 26)
            except OSError as e:
                self._w = None
                if not failures:
                    log.warning("calls: signal-cli's socket isn't there (%s); trying again quietly",
                                type(e).__name__)
            else:
                failures = 0
                reading = asyncio.create_task(self._read(r))
                try:
                    await self.request("subscribeCallEvents")
                    await self._on_ready()
                    log.info("calls: listening for calls")
                    await reading
                except SignalError as e:
                    log.warning("calls: signal-cli: %s", e)
                finally:
                    reading.cancel()
                    self._drop()
            await asyncio.sleep(RETRY_S[min(failures, len(RETRY_S) - 1)])
            failures += 1

    def _drop(self) -> None:
        if self._w is not None:
            self._w.close()
            self._w = None
        for f in self._pending.values():
            if not f.done():
                f.set_exception(SignalError("connection lost"))
        self._pending.clear()
        self._on_lost()

    async def _read(self, r: asyncio.StreamReader) -> None:
        while True:
            try:
                line = await r.readline()
            except (ConnectionError, ValueError):   # ValueError: a line beyond the limit
                return
            if not line:
                return
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if msg.get("method") == "callEvent":
                ev = (msg.get("params") or {}).get("result")
                if isinstance(ev, dict):
                    self._on_event(ev)
            elif msg.get("id") in self._pending:
                f = self._pending.pop(msg["id"])
                if not f.done():
                    if "error" in msg:
                        f.set_exception(SignalError(str((msg["error"] or {}).get("message"))[:200]))
                    else:
                        f.set_result(msg.get("result"))

    async def request(self, method: str, **params: Any) -> Any:
        if self._w is None:
            raise SignalError("not connected")
        self._n += 1
        rid = f"call-{self._n}"
        f = self._pending[rid] = asyncio.get_running_loop().create_future()
        body = {"jsonrpc": "2.0", "id": rid, "method": method, **({"params": params} if params else {})}
        try:
            self._w.write(json.dumps(body).encode() + b"\n")
            await self._w.drain()
            return await asyncio.wait_for(f, REQUEST_TIMEOUT_S)
        except asyncio.TimeoutError:
            raise SignalError(f"{method}: no answer") from None
        except ConnectionError:
            raise SignalError("connection lost") from None
        finally:
            self._pending.pop(rid, None)
