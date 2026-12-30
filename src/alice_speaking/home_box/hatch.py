"""The hatch: single steps outside of the box, each with one permission, looked up anew each time and logged by name.

A turn, or a job, gets a token that is good for it alone and carries whose it is. It is no secret from the commands of that turn: it opens
nothing they may not have done. When the turn is over it is worth nothing. What the steps are: :mod:`.steps`.

It listens on this machine only, on a port of its own; the way to the web (:mod:`.web`) asks for the same token.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from .whose import Whose

log = logging.getLogger(__name__)

MAX_BODY, A_MINUTE = 64 << 10, 60


@dataclass(eq=False)
class Grant:
    """Who somebody at the hatch is. Made by the daemon when a turn begins."""

    whose: Whose
    #: Turn id, or the handle of a job.
    name: str
    job: bool = False
    #: The daemon as this turn sees it (a copy of the session has one of its own).
    daemon: Any = None
    #: Whose what is noted here is.
    noted: Any = None
    #: The closed room it belongs to: what goes out of it is opened there.
    room: Any = None
    token: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    used: list[float] = field(default_factory=list)

    def too_often(self) -> bool:
        now = time.monotonic()
        self.used = [t for t in self.used if now - t < 60.0] + [now]
        return len(self.used) > A_MINUTE


class Grants:
    def __init__(self) -> None:
        self._all: dict[str, Grant] = {}

    def add(self, grant: Grant) -> Grant:
        self._all[grant.token] = grant
        return grant

    def over(self, grant: Grant) -> None:
        self._all.pop(grant.token, None)

    def of(self, token: str) -> Optional[Grant]:
        return self._all.get(token)


async def read_head(reader: asyncio.StreamReader) -> tuple[str, dict[str, str]]:
    """The first line of a request and its headers. Raises ``ValueError`` for what isn't one."""
    head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 20.0)
    first, *rest = head.decode("latin-1").split("\r\n")
    headers = {}
    for line in filter(None, rest):
        name, colon, value = line.partition(":")
        if not colon or name != name.strip():
            raise ValueError("an odd header")
        headers[name.lower()] = value.strip()
    return first, headers


class Hatch:
    def __init__(self, grants: Grants, use: Callable[[Grant, str, dict[str, Any]], Any], offered: Callable[[Grant], list[dict[str, Any]]]) -> None:
        self._grants, self._use, self._offered = grants, use, offered
        self._server: Optional[asyncio.Server] = None
        self.port = 0

    async def open(self) -> None:
        if self._server is None:
            self._server = await asyncio.start_server(self._one, "127.0.0.1", 0, limit=MAX_BODY)
            self.port = self._server.sockets[0].getsockname()[1]

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            self._server = None

    async def _one(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        code, answer = 400, {"ok": False, "text": "that isn't a request"}
        try:
            first, headers = await read_head(reader)
            grant = self._grants.of(headers.get("authorization", "").removeprefix("Bearer "))
            if grant is None:
                code, answer = 401, {"ok": False, "text": "this turn is over, or it was never one"}
            elif first.startswith("GET / "):
                code, answer = 200, {"ok": True, "steps": self._offered(grant)}
            elif first.startswith("POST / ") and 0 < (size := int(headers.get("content-length") or 0)) <= MAX_BODY:
                asked = json.loads(await asyncio.wait_for(reader.readexactly(size), 20.0))
                ok, text = await self._use(grant, str(asked["step"]), dict(asked.get("args") or {}))
                code, answer = 200, {"ok": ok, "text": text}
        except (ValueError, KeyError, TypeError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError):
            pass
        except Exception:  # noqa: BLE001
            log.exception("the hatch")
            code, answer = 500, {"ok": False, "text": "it went wrong, and nothing more is known"}
        with contextlib.suppress(ConnectionError, OSError):
            body = json.dumps(answer).encode()
            writer.write(f"HTTP/1.1 {code} x\r\ncontent-type: application/json\r\ncontent-length: {len(body)}\r\nconnection: close\r\n\r\n".encode() + body)
            await writer.drain()
        with contextlib.suppress(Exception):
            writer.close()


__all__ = ["Grant", "Grants", "Hatch", "read_head"]
