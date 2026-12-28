"""signal-cli's call events and commands, over its JSON-RPC socket.

Its HTTP interface can't deliver call events, so it needs ``--socket`` besides
``--http`` (sandbox/s6/signal-daemon/run, ``SIGNAL_CALLS=1``). Until somebody
subscribes, signal-cli ignores incoming calls altogether.

signal-cli also copies every message the account receives to each connection,
from inside its receive loop, and waits until the copy is written: a reader that
stalls would stop everybody's messages. So the first thing said here is that we
don't want them, and a thread that does nothing else reads the socket, whatever
the rest of the console is doing. Messages that come all the same are dropped
unread and never logged.
"""
from __future__ import annotations

import asyncio
import json
import logging
import socket
import threading
from pathlib import Path
from typing import Any, Awaitable, Callable

log = logging.getLogger("alice-console.calls")

RETRY_S = (1, 2, 5, 15, 30)
REQUEST_TIMEOUT_S = 20.0
MAX_LINE = 1 << 26


class SignalError(RuntimeError):
    pass


class SignalCli:
    def __init__(self, path: Path, on_event: Callable[[dict[str, Any]], None],
                 on_ready: Callable[[], Awaitable[None]], on_lost: Callable[[], None]) -> None:
        self._path = path
        self._on_event, self._on_ready, self._on_lost = on_event, on_ready, on_lost
        self._sock: socket.socket | None = None
        self._pending: dict[str, asyncio.Future] = {}
        self._n = 0

    @property
    def connected(self) -> bool:
        return self._sock is not None

    async def run(self) -> None:
        """Stay connected until cancelled."""
        failures = 0
        while True:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                sock.connect(str(self._path))
            except OSError as e:
                sock.close()
                if not failures:
                    log.warning("calls: signal-cli's socket isn't there (%s); trying again quietly",
                                type(e).__name__)
            else:
                failures = 0
                self._sock = sock
                ended = asyncio.Event()
                threading.Thread(target=self._drain, args=(sock, asyncio.get_running_loop(), ended),
                                 name="signal-cli-reader", daemon=True).start()
                try:
                    try:
                        await self.request("unsubscribeReceive")
                    except SignalError as e:        # one that serves several accounts
                        log.info("calls: signal-cli keeps sending messages here too: %s", e)
                    await self.request("subscribeCallEvents")
                    await self._on_ready()
                    log.info("calls: listening for calls")
                    await ended.wait()
                except SignalError as e:
                    log.warning("calls: signal-cli: %s", e)
                finally:
                    self._drop()
            await asyncio.sleep(RETRY_S[min(failures, len(RETRY_S) - 1)])
            failures += 1

    def _drop(self) -> None:
        if self._sock is not None:
            try:
                self._sock.shutdown(socket.SHUT_RDWR)      # the thread notices, and closes it
            except OSError:
                pass
            self._sock = None
        for f in self._pending.values():
            if not f.done():
                f.set_exception(SignalError("connection lost"))
        self._pending.clear()
        self._on_lost()

    def _drain(self, sock: socket.socket, loop: asyncio.AbstractEventLoop, ended: asyncio.Event) -> None:
        """The reader thread: take everything, pass on what is ours."""
        buf, too_long = b"", False
        try:
            while chunk := sock.recv(1 << 16):
                *lines, buf = (buf + chunk).split(b"\n")
                for line in lines:
                    if too_long:                            # the end of it
                        too_long = False
                        continue
                    try:
                        msg = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(msg, dict) and (msg.get("method") == "callEvent" or msg.get("id") is not None):
                        loop.call_soon_threadsafe(self._got, sock, msg)
                if len(buf) > MAX_LINE:
                    buf, too_long = b"", True
        except OSError:
            pass
        finally:
            sock.close()
            try:
                loop.call_soon_threadsafe(ended.set)
            except RuntimeError:                            # the console has stopped
                pass

    def _got(self, sock: socket.socket, msg: dict[str, Any]) -> None:
        if sock is not self._sock:
            return
        if msg.get("method") == "callEvent":
            ev = (msg.get("params") or {}).get("result")
            if isinstance(ev, dict):
                self._on_event(ev)
        elif msg["id"] in self._pending:
            f = self._pending.pop(msg["id"])
            if not f.done():
                if "error" in msg:
                    f.set_exception(SignalError(str((msg["error"] or {}).get("message"))[:200]))
                else:
                    f.set_result(msg.get("result"))

    async def request(self, method: str, **params: Any) -> Any:
        if self._sock is None:
            raise SignalError("not connected")
        self._n += 1
        rid = f"call-{self._n}"
        f = self._pending[rid] = asyncio.get_running_loop().create_future()
        body = json.dumps({"jsonrpc": "2.0", "id": rid, "method": method,
                           **({"params": params} if params else {})}).encode() + b"\n"
        try:
            # A few hundred bytes: they fit, or signal-cli has stopped reading.
            if self._sock.send(body, socket.MSG_DONTWAIT) != len(body):
                raise SignalError("signal-cli isn't reading")
            return await asyncio.wait_for(f, REQUEST_TIMEOUT_S)
        except asyncio.TimeoutError:
            raise SignalError(f"{method}: no answer") from None
        except OSError:
            raise SignalError("connection lost") from None
        finally:
            self._pending.pop(rid, None)
