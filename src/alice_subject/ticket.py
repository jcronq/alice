"""Who asks, signed by the daemon that knows it from its session.

The text of a request can claim anything. What counts is this header: it names the person, the way they came in and the
conversation, and it is signed together with the whole body, so that neither can be exchanged. It holds for two minutes and once.
It says who asks, never what they may do: that is looked up by whoever receives it.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import pathlib
import secrets
import time
from typing import Any, Optional

HEADER = "x-alice-ticket"
MAX_AGE_S = 120


class Refused(ValueError):
    pass


def key(kept: pathlib.Path) -> bytes:
    """The key both sides have, made by whoever is there first. It is outside the agent's reach."""
    path = kept / "key"
    kept.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not path.exists():
        new = kept / f".key-{secrets.token_hex(4)}"
        fd = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(secrets.token_bytes(32))
        try:
            os.link(new, path)      # whole or not at all, and never over another one
        except FileExistsError:
            pass
        finally:
            new.unlink()
    got = path.read_bytes()
    if len(got) != 32:
        raise Refused("the key is damaged")
    return got


def _mac(secret: bytes, claims: bytes, body: bytes) -> str:
    return hmac.new(secret, hashlib.sha256(claims).digest() + hashlib.sha256(body).digest(), "sha256").hexdigest()


#: ``out_to``: the ring of whoever else reads the answer, if they are further out than ``asked_by``.
#: ``to``: the subject agent. ``agent``: the program that asks for ``asked_by``, if it isn't they themselves.
def sign(secret: bytes, body: bytes, *, to: str, asked_by: str = "", way: str = "", agent: str = "", conversation: str = "",
         kind: str = "", out_to: str = "", now: Optional[float] = None) -> str:
    claims = json.dumps({"to": to, "asked_by": asked_by, "way": way, "agent": agent, "conversation": conversation, "kind": kind, "out_to": out_to,
                         "at": time.time() if now is None else now, "once": secrets.token_hex(8)}).encode()
    return f"{base64.urlsafe_b64encode(claims).decode()}.{_mac(secret, claims, body)}"


class Checker:
    def __init__(self, secret: bytes, agent: str) -> None:
        self._secret, self._agent = secret, agent
        self._seen: dict[str, float] = {}

    def check(self, ticket: str, body: bytes, *, now: Optional[float] = None) -> dict[str, Any]:
        """What the ticket says. Raises :class:`Refused`."""
        now = time.time() if now is None else now
        try:
            raw, mac = ticket.split(".")
            claims = base64.urlsafe_b64decode(raw.encode())
        except ValueError as exc:
            raise Refused("no ticket") from exc
        if not hmac.compare_digest(mac.encode(), _mac(self._secret, claims, body).encode()):
            raise Refused("the ticket isn't genuine")
        got = json.loads(claims)
        if got["to"] != self._agent:
            raise Refused("the ticket is for somebody else")
        if abs(now - got["at"]) > MAX_AGE_S:
            raise Refused("the ticket is too old")
        self._seen = {k: t for k, t in self._seen.items() if now - t <= 2 * MAX_AGE_S}
        if got["once"] in self._seen:
            raise Refused("the ticket was used already")
        self._seen[got["once"]] = now
        return got
