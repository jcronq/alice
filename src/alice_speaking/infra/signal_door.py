"""The Signal door: what may pass to signal-cli, whichever program asks (``docs/components/public_alice.md``).

signal-cli does what anybody says who reaches it, so a command, a job or a script could write to anybody. With the door
(``SIGNAL_DOOR=1``) nothing reaches it but the proxy in front (:mod:`.signal_outbound_proxy`), and that asks here:

* What the daemon has signed passes: there the wall has looked already.
* Unsigned, looking things up passes, and writing to home admins.
* Everything else doesn't, a call by anybody but the console included.

The key is made anew at each start of the container by root, in a file only root can open. The daemon and the proxy
are given it as an open file; neither has it in its environment. ``speaking.public_alice`` decides whether the door
only writes down what it would have refused (``compare``) or refuses it (``on``).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import os
import pathlib
import secrets
import time
from typing import Any, Callable, Optional

from core import people

log = logging.getLogger("signal_door")

HEADER = "x-alice-door"
KEY_FD = "ALICE_DOOR_KEY_FD"
MAX_AGE_S = 60.0
#: Parameters of a message that a program of ours may use. Another could name one more recipient.
_WRITES = {
    "send": {"account", "message", "recipient", "recipients", "attachment", "attachments", "textStyle", "textStyles", "previewUrl"},
    "sendReaction": {"account", "emoji", "recipient", "recipients", "targetAuthor", "targetTimestamp", "remove"},
    "sendTyping": {"account", "recipient", "recipients", "stop"},
}
_LOOKS = frozenset({"version", "listGroups", "listContacts", "listAccounts", "listDevices", "listIdentities", "listCalls", "getUserStatus"})
#: On the socket of the console, for calls (``apps/alice-console/backend/calls``).
CALLS = frozenset({"unsubscribeReceive", "subscribeCallEvents", "listCalls", "listDevices", "acceptCall", "hangupCall", "rejectCall", "startCall"})


def take_key() -> Optional[bytes]:
    """The key this process was given, and no trace of it for those it starts."""
    raw = os.environ.pop(KEY_FD, "")
    if not raw.isdigit():
        return None
    fd = int(raw)
    try:
        got = os.pread(fd, 32, 0)       # after a hot restart the same open file is read again
    except OSError as exc:
        log.error("the door's key can't be read: %s", type(exc).__name__)
        return None
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)
    with contextlib.suppress(OSError):
        if pathlib.Path("/proc/sys/kernel/yama/ptrace_scope").read_text().strip() == "0":
            log.error("any program can look into the memory of another here, so the door's key is no secret (kernel.yama.ptrace_scope)")
    return got if len(got) == 32 else None


def sign(key: bytes, body: bytes, *, now: Optional[float] = None) -> str:
    head = f"{time.time() if now is None else now:.3f}.{secrets.token_hex(8)}"
    return f"{head}.{_mac(key, head, body)}"


def _mac(key: bytes, head: str, body: bytes) -> str:
    return hmac.new(key, head.encode() + b"\n" + hashlib.sha256(body).digest(), "sha256").hexdigest()


class Door:
    def __init__(self, mind: pathlib.Path, key: Optional[bytes], emit: Callable[..., None] = lambda **kw: None) -> None:
        self._config, self._people, self._key, self._emit = mind / "config" / "alice.config.json", people.at(mind), key, emit
        self._seen: dict[str, float] = {}

    @property
    def mode(self) -> str:
        """Can't it be read, the door is shut."""
        from ..wall.route import ON, mode_of

        try:
            return mode_of(json.loads(self._config.read_text(encoding="utf-8")).get("speaking"))
        except FileNotFoundError:
            return "off"
        except (OSError, ValueError, AttributeError):
            return ON

    def signed(self, header: str, body: bytes, *, now: Optional[float] = None) -> bool:
        now = time.time() if now is None else now
        head, _, mac = header.rpartition(".")
        if self._key is None or not head or not hmac.compare_digest(mac.encode(), _mac(self._key, head, body).encode()):
            return False
        at, _, once = head.rpartition(".")
        self._seen = {k: t for k, t in self._seen.items() if now - t < 2 * MAX_AGE_S}
        if abs(now - float(at)) > MAX_AGE_S or once in self._seen:
            return False
        self._seen[once] = now
        return True

    def why_not(self, call: Any) -> str:
        """Why this unsigned call doesn't pass, or ""."""
        if not isinstance(call, dict) or not isinstance(method := call.get("method"), str):
            return "it can't be read"
        if method in _LOOKS:
            return ""
        params = call.get("params")
        if method not in _WRITES or not isinstance(params, dict):
            return f"{method[:30]} is for the daemon only"
        if odd := set(params) - _WRITES[method]:
            return f"{method} with {', '.join(sorted(map(str, odd)))[:80]} is for the daemon only"
        to: list[Any] = []
        for name in ("recipient", "recipients"):
            to += got if isinstance(got := params.get(name) or [], list) else [got]
        if not to or not all(isinstance(x, str) and self._home(x) for x in to):
            return "only home admins can be written to from here"
        return ""

    def name_of(self, address: str) -> str:
        """What somebody is called: in the record of people, else in ``ALLOWED_SENDERS``."""
        who = self._people.person_of("signal", address)
        listed = dict(pair.split(":", 1) for pair in os.environ.get("ALLOWED_SENDERS", "").split(",") if ":" in pair)
        return (who.person.name if who.person else "") or {k.strip(): v.strip() for k, v in listed.items()}.get(address, "")

    def _home(self, address: str) -> bool:
        who = self._people.person_of("signal", address)
        return self._people.mode == people.ON and not who.blocked and not who.as_agent and (who.is_owner or people.is_home_admin(who))

    def refuses(self, calls: list[Any], header: str, raw: bytes, *, where: str = "") -> str:
        """Why these don't pass, or "". On ``compare`` it is only written down, without a word or an address."""
        if (mode := self.mode) == "off" or self.signed(header, raw):
            return ""
        why = next((w for c in calls if (w := self.why_not(c))), "")
        if why:
            first = calls[0].get("method") if calls and isinstance(calls[0], dict) else None
            self._emit(refused=mode == "on", method=str(first)[:30], why=why, where=where)
        return why if mode == "on" else ""


def answer(call: Any, why: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": call.get("id") if isinstance(call, dict) else None, "error": {"code": -32000, "message": f"The Signal door: {why}."}}


def strict(raw: bytes) -> Any:
    """The body as it is sent on: read once and written anew, so that signal-cli can't read it another way."""
    def once(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out = dict(pairs)
        if len(out) != len(pairs):
            raise ValueError("a name stands there twice")
        return out

    return json.loads(raw, object_pairs_hook=once)


async def over_socket(path: str, call: dict[str, Any], seconds: float = 60.0) -> dict[str, Any]:
    """One request over signal-cli's own socket. It also copies every message that comes in to it: not ours."""
    reader, writer = await asyncio.open_unix_connection(path, limit=64 * 1024 * 1024)
    try:
        wanted = f"door-{secrets.token_hex(6)}"
        writer.write(json.dumps({**call, "id": wanted}).encode() + b"\n")
        await writer.drain()
        async with asyncio.timeout(seconds):
            while line := await reader.readline():
                got = json.loads(line)
                if isinstance(got, dict) and got.get("id") == wanted:
                    return {**got, "id": call.get("id")}
        raise ConnectionError("signal-cli hung up")
    finally:
        writer.close()


class CallsSocket:
    """The console's socket for calls, in front of signal-cli's: only what is about calls, and calls to home admins only."""

    def __init__(self, door: Door, path: str, upstream: str, *, always: bool = False) -> None:
        """``always``: nothing but calls, whatever the wall is on (the file lock)."""
        self._door, self._path, self._upstream, self._always = door, path, upstream, always

    async def serve(self) -> asyncio.AbstractServer:
        pathlib.Path(self._path).unlink(missing_ok=True)
        server = await asyncio.start_unix_server(self._client, self._path, limit=64 * 1024 * 1024)
        os.chmod(self._path, 0o600)
        return server

    def _refuses(self, call: Any) -> str:
        on = self._door.mode == "on"
        method = call.get("method") if isinstance(call, dict) else None
        if (on or self._always) and method not in CALLS:
            return "this socket is for calls"
        if on and method == "startCall":
            to = (call.get("params") or {}).get("recipient")
            to = to if isinstance(to, list) else [to]
            if set(call["params"]) - {"recipient", "account"} or not to or not all(isinstance(x, str) and self._door._home(x) for x in to):
                return "only home admins can be called"
        return ""

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            up_reader, up_writer = await asyncio.open_unix_connection(self._upstream, limit=64 * 1024 * 1024)
        except OSError:
            writer.close()
            return

        async def out() -> None:
            while line := await reader.readline():
                try:
                    call = strict(line)
                    why = self._refuses(call)
                except ValueError:
                    call, why = None, "it can't be read"
                if why:
                    writer.write(json.dumps(answer(call, why)).encode() + b"\n")
                else:
                    up_writer.write(json.dumps(call).encode() + b"\n")
                    await up_writer.drain()

        async def back() -> None:
            while line := await up_reader.readline():
                writer.write(line)
                await writer.drain()

        both = [asyncio.create_task(out()), asyncio.create_task(back())]
        try:
            await asyncio.wait(both, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in both:
                t.cancel()
            await asyncio.gather(*both, return_exceptions=True)
            for w in (writer, up_writer):
                w.close()


__all__ = ["CALLS", "CallsSocket", "Door", "HEADER", "KEY_FD", "answer", "over_socket", "sign", "strict", "take_key"]
