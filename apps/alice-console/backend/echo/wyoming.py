"""Wyoming's framing, as echo-dot-assist's daemon (hassmic) speaks it: a JSON header line,
then so many bytes of JSON data, then so many bytes of payload.

What comes in is from the network, unencrypted and unsigned, so every length has a limit.
Going out, hassmic takes at most 8 KB of header and data together, and finds its fields by
name in the whole text of them: data goes in a block of its own, and never has a key
called "type".
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any

MAX_HEADER = 8 << 10
MAX_DATA = 64 << 10
MAX_PAYLOAD = 256 << 10      # a piece of microphone sound is 2 KB


class BadEvent(ValueError):
    """That isn't Wyoming, or too big to be an Echo."""


@dataclass
class Event:
    type: str
    data: dict[str, Any] = field(default_factory=dict)
    payload: bytes = b""


def encode(type_: str, data: dict[str, Any] | None = None, payload: bytes = b"") -> bytes:
    body = json.dumps(data).encode() if data else b""
    head: dict[str, Any] = {"type": type_, "version": "1.5.4"}
    if body:
        head["data_length"] = len(body)
    if payload:
        head["payload_length"] = len(payload)
    return json.dumps(head).encode() + b"\n" + body + payload


def _length(head: dict[str, Any], key: str, most: int) -> int:
    n = head.get(key) or 0
    if not isinstance(n, int) or isinstance(n, bool) or not 0 <= n <= most:
        raise BadEvent(key)
    return n


async def read(r: asyncio.StreamReader) -> Event | None:
    """The next event. ``None``: the other side has closed."""
    try:
        line = await r.readuntil(b"\n")
    except asyncio.IncompleteReadError:
        return None
    except asyncio.LimitOverrunError:
        raise BadEvent("header") from None
    if len(line) > MAX_HEADER:
        raise BadEvent("header")
    try:
        head = json.loads(line)
        if not isinstance(head, dict) or not isinstance(head.get("type"), str):
            raise BadEvent("type")
        n, m = _length(head, "data_length", MAX_DATA), _length(head, "payload_length", MAX_PAYLOAD)
        data = head.get("data") or {}
        if n:
            data = {**data, **json.loads(await r.readexactly(n))}
        return Event(head["type"], data, await r.readexactly(m) if m else b"")
    except asyncio.IncompleteReadError:
        return None
    except BadEvent:
        raise
    except (ValueError, TypeError) as e:
        raise BadEvent(type(e).__name__) from None
