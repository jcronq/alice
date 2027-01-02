"""The listener, the dialling, and what is said on the line.

One record is one line of JSON over TLS 1.3 with a certificate on both sides:

    {"k": "join", "name", "cert"}         with the code's throwaway certificate, once; answered by
    {"k": "welcome", "name"}
    {"k": "state", "name", "yes", "paused"}   where that side stands; on connecting and when it changes
    {"k": "msg", "id", "text", "hop"}     answered by {"k": "got", "id"} or {"k": "no", "id", "why"}
    {"k": "ping"}  {"k": "bye"}

Anything else ends the line. There are no paths, no files and nothing is passed on to another port. Whoever made the
invitation listens; whoever entered the code dials, and has no listener. No word of a message is logged here.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import hmac
import json
import logging
import random
import re
import ssl
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

from .identity import PORT, Code, CodeError, checked_cert, compare_number, context, join_address, mark, split_address
from .store import Partner, Store, clean_name

log = logging.getLogger(__name__)

CODE_LIVES_S = 15 * 60
UNCONFIRMED_LIVES_S = 24 * 3600
#: What the privacy check reads at most.
MAX_TEXT = 12_000
#: JSON writes a character as up to 12 bytes.
MAX_RECORD = 300_000
PER_HOUR = 30
#: So many messages may answer one another before somebody's owner has to say something.
MAX_HOPS = 6
PING_S, QUIET_S = 30.0, 90.0
HANDSHAKE_S, WAIT_FOR_LINE_S, WAIT_FOR_RECEIPT_S = 10.0, 10.0, 45.0
BACKOFF_MAX_S = 60.0

_WHY = {
    "paused": "they have paused the connection",
    "unconfirmed": "their side hasn't confirmed the connection yet",
    "limit": "too many messages in the last hour; try again later",
    "busy": "she has too much waiting; try again later",
    "long": "the message is too long",
    "refused": "it was turned away",
}


class LinkError(RuntimeError):
    """The text is for the owner, or for Alice."""


@dataclass(eq=False)
class _Line:
    pid: str
    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter
    waiting: dict[str, asyncio.Future] = field(default_factory=dict)
    #: Their state has come: they know us, and the line works.
    up: bool = False
    paused: bool = False

    async def say(self, **record: Any) -> None:
        self.writer.write(json.dumps(record).encode() + b"\n")
        await self.writer.drain()

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self.writer.close()
        for f in self.waiting.values():
            if not f.done():
                f.set_exception(LinkError("the line broke off; it may or may not have arrived"))
        self.waiting.clear()


@dataclass
class _Invitation:
    code: Code
    cert: bytes
    ends: float


async def _record(reader: asyncio.StreamReader, wait: float) -> Optional[dict[str, Any]]:
    """The next one, or ``None`` when that was all or it makes no sense."""
    try:
        raw = await asyncio.wait_for(reader.readline(), wait)
        got = json.loads(raw) if raw.endswith(b"\n") else None
    except (ValueError, RecursionError, OSError, asyncio.TimeoutError):      # too long is a ValueError, TLS an OSError
        return None
    return got if isinstance(got, dict) else None


class Links:
    """All lines of this Alice. Everything runs on the daemon's event loop."""

    def __init__(self, store: Store, *, port: Optional[int], host: str = "0.0.0.0",
                 take: Callable[[Partner, str, int], Awaitable[str]], changed: Callable[[], None] = lambda: None,
                 emit: Callable[..., None] = lambda event, **kw: None, unfit: str = "",
                 clock: Callable[[], float] = time.time) -> None:
        self.store, self._port, self._host = store, port, host
        self._take, self._changed, self._emit, self._clock = take, changed, emit, clock
        #: Why this can't be switched on here at all.
        self.unfit = unfit
        #: Why nobody can reach us at the moment.
        self.problem = ""
        self._invitation: Optional[_Invitation] = None
        self._server: Optional[asyncio.AbstractServer] = None
        self._trusted: frozenset[bytes] = frozenset()
        self._lines: dict[str, _Line] = {}
        self._dials: dict[str, asyncio.Task] = {}
        self._trouble: dict[str, str] = {}
        self._hits: dict[str, deque[float]] = {}
        self._numbers: dict[bytes, str] = {}
        self._keeper: Optional[asyncio.Task] = None
        self._running = False
        self._applying = asyncio.Lock()
        self._later: set[asyncio.Task] = set()

    # -- on and off -------------------------------------------------------------

    @property
    def on(self) -> bool:
        return self.store.enabled and not self.unfit

    async def start(self) -> None:
        self._running = True
        self._keeper = asyncio.create_task(self._keep(), name="link-keeper")
        await self._apply()

    async def stop(self) -> None:
        self._running = False
        self._invitation = None
        if self._keeper is not None:
            self._keeper.cancel()
        await self._apply()

    async def switch(self, on: bool) -> None:
        if on and self.unfit:
            raise LinkError(self.unfit)
        self.store.enabled = on
        self.store.save()
        if not on:
            self._invitation = None
        self._emit("link_switched", on=on)
        await self._apply()

    async def _keep(self) -> None:
        while True:
            await asyncio.sleep(15)
            try:
                await self._tidy()
            except Exception:  # noqa: BLE001
                log.exception("link: tidying failed")

    async def _tidy(self) -> None:
        now = self._clock()
        if self._invitation is not None and self._invitation.ends <= now:
            self._invitation = None
        for p in [p for p in self.store.partners if not p.confirmed and not p.ended and p.made + UNCONFIRMED_LIVES_S <= now]:
            await self._cut(p.id, bye=True)
            self.store.drop(p.id)
        await self._apply()                      # also tries a port again that was taken

    async def _apply(self) -> None:
        """Listen, dial and hang up as the partners and the switch say."""
        async with self._applying:
            await self._applied()

    async def _applied(self) -> None:
        live = {p.id: p for p in self.store.partners if self._running and self.on and not p.ended}
        for pid in [pid for pid in self._lines if pid not in live]:
            await self._cut(pid)
        for pid, task in list(self._dials.items()):
            if pid not in live or task.done():
                task.cancel()
                del self._dials[pid]
        for pid, p in live.items():
            if p.address and pid not in self._dials:
                self._dials[pid] = asyncio.create_task(self._dial(pid), name=f"link-dial-{pid}")
        trusted = {p.cert for p in live.values() if not p.address}
        if self._invitation is not None and self._running and self.on:
            trusted.add(self._invitation.cert)
        await self._listen(frozenset(trusted))
        self._changed()

    async def _listen(self, trusted: frozenset[bytes]) -> None:
        if trusted == self._trusted and (self._server is not None or not trusted):
            return
        if self._server is not None:
            self._server.close()                 # lines that are up stay up
            self._server = None
        self._trusted, self.problem = trusted, ""
        if not trusted:
            return
        try:
            if self._port is None:
                raise OSError("no port")
            self._server = await asyncio.start_server(
                self._came, self._host, self._port, ssl=context(self.store.identity(), server=True, trust=trusted),
                ssl_handshake_timeout=HANDSHAKE_S, limit=MAX_RECORD)
        except OSError as exc:
            log.warning("link: can't listen on port %s (%s)", self._port, type(exc).__name__)
            self.problem = ("Another part of Alice (A2A) uses the port for this. Set ALICE_LINK_PORT in alice.env." if self._port is None
                            else f"Port {self._port} is in use, so nobody can reach her.")

    @property
    def port(self) -> Optional[int]:
        """The port we listen on, if we do."""
        return self._server.sockets[0].getsockname()[1] if self._server is not None and self._server.sockets else None

    # -- inviting and joining ------------------------------------------------------

    def _named(self, name: object) -> str:
        name = clean_name(name)
        if not name:
            raise LinkError("Say under which name the other side sees you.")
        return name

    async def invite(self, name: object, address: object) -> None:
        self._need_on()
        name = self._named(name)
        # Without a port it is the one we listen on, which isn't 7878 where A2A has that. CodeError
        address = join_address(*split_address(address if isinstance(address, str) else "", self._port or PORT))
        code = Code.new(address, self.store.identity())
        self.store.name, self.store.address = name, code.address
        self.store.save()
        before = self._invitation
        self._invitation = _Invitation(code, code.guest().cert, self._clock() + CODE_LIVES_S)
        await self._apply()
        if self._server is None:
            self._invitation = before
            raise LinkError(self.problem or "Nobody can reach her at the moment.")
        self._emit("link_invited")

    async def withdraw(self) -> None:
        self._invitation = None
        await self._apply()

    async def join(self, name: object, text: object) -> Partner:
        """Enter a code. Nothing is sent before the other side has shown the certificate the code speaks of."""
        self._need_on()
        name = self._named(name)
        code = Code.read(text if isinstance(text, str) else "")
        me = self.store.identity()
        if hmac.compare_digest(code.mark, mark(me.cert)):
            raise LinkError("That is your own invitation. Send it to the other owner, who enters it there.")
        host, port = split_address(code.address)
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_connection(
                host, port, ssl=context(code.guest(), server=False, any_server=True), limit=MAX_RECORD), HANDSHAKE_S)
        except (OSError, asyncio.TimeoutError, UnicodeError):
            raise LinkError(f"Nobody answers at {code.address}. Either the code has run out (it works for 15 minutes), or the one who "
                            "invited you still has to forward that port in their router to the computer their Alice runs on.") from None
        try:
            cert = writer.get_extra_info("ssl_object").getpeercert(True) or b""
            if not hmac.compare_digest(mark(cert), code.mark):
                raise LinkError(f"Somebody else answers at {code.address}, not the Alice this code is from. Nothing was sent.")
            cert = checked_cert(cert)
            with contextlib.suppress(OSError):
                writer.write(json.dumps({"k": "join", "name": name, "cert": base64.b64encode(me.cert).decode()}).encode() + b"\n")
                await writer.drain()
            got = await _record(reader, HANDSHAKE_S)
        except ValueError:
            raise LinkError("The other side isn't an Alice this one understands.") from None
        finally:
            writer.close()
        if not got or got.get("k") != "welcome":
            raise LinkError("The code isn't valid any more: it works once, and for 15 minutes. Ask for a new one.")
        self.store.name = name
        partner = await self._met(got.get("name"), cert, code.address)
        return partner

    async def _met(self, name: object, cert: bytes, address: str) -> Partner:
        if (old := self.store.by_cert(cert)) is not None:
            await self._cut(old.id)
            if task := self._dials.pop(old.id, None):
                task.cancel()
        partner = self.store.add(clean_name(name) or "Another Alice", cert, address, self._clock())
        self._emit("link_met", partner=partner.id)
        await self._apply()
        return partner

    async def _welcome(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Somebody has come with the code."""
        invitation = self._invitation
        got = await _record(reader, HANDSHAKE_S)
        if (not got or got.get("k") != "join" or invitation is None or invitation is not self._invitation
                or invitation.ends <= self._clock() or not self.on):
            return
        try:
            cert = checked_cert(base64.b64decode(got["cert"], validate=True))
            if cert in (invitation.cert, self.store.identity().cert):
                raise ValueError("not a certificate of their own")
        except (KeyError, TypeError, ValueError):
            return
        self._invitation = None                 # used, before anything else can happen
        await self._met(got.get("name"), cert, "")
        writer.write(json.dumps({"k": "welcome", "name": self.store.name}).encode() + b"\n")
        await writer.drain()

    # -- what the owner decides ---------------------------------------------------------

    def _need_on(self) -> None:
        if not self.on:
            raise LinkError(self.unfit or "This is switched off.")

    def _partner(self, pid: object) -> Partner:
        p = self.store.get(pid) if isinstance(pid, str) else None
        if p is None:
            raise LinkError("That connection isn't there any more.")
        return p

    async def confirm(self, pid: object) -> None:
        self._need_on()
        p = self._partner(pid)
        if p.ended:
            raise LinkError("They have ended this connection.")
        p.mine = True
        self.store.save()
        self._emit("link_confirmed", partner=p.id)
        await self._tell_state(p.id)
        self._changed()

    async def pause(self, pid: object, paused: bool) -> None:
        p = self._partner(pid)
        p.paused = paused
        self.store.save()
        self._emit("link_paused", partner=p.id, paused=paused)
        await self._tell_state(p.id)

    async def move(self, pid: object, address: object) -> None:
        """They have another address now. A wrong one does no harm: the certificate won't fit."""
        p = self._partner(pid)
        if not p.address:
            raise LinkError("They dial in here, so there is no address to change.")
        p.address = join_address(*split_address(address if isinstance(address, str) else ""))
        self.store.save()
        await self._cut(p.id)
        if task := self._dials.pop(p.id, None):
            task.cancel()
        self._trouble.pop(p.id, None)
        await self._apply()

    async def remove(self, pid: object) -> None:
        p = self._partner(pid)
        self.store.drop(p.id)                   # first of all: no longer trusted, whatever comes after
        self._emit("link_removed", partner=p.id)
        await self._cut(p.id, bye=True)
        await self._apply()

    async def _tell_state(self, pid: str) -> None:
        line, p = self._lines.get(pid), self.store.get(pid)
        if line is not None and p is not None:
            with contextlib.suppress(OSError):
                await line.say(k="state", name=self.store.name, yes=p.mine, paused=p.paused)

    async def _cut(self, pid: str, *, bye: bool = False) -> None:
        line = self._lines.pop(pid, None)
        if line is None:
            return
        if bye:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(line.say(k="bye"), 2)
        line.close()

    # -- the line ---------------------------------------------------------------------------

    async def _came(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Somebody got through the handshake, so theirs is one of the certificates we trusted when the port was opened."""
        try:
            cert = writer.get_extra_info("ssl_object").getpeercert(True) or b""
            if self._invitation is not None and cert == self._invitation.cert:
                await self._welcome(reader, writer)
            elif self.on and (p := self.store.by_cert(cert)) is not None and not p.address and not p.ended:
                await self._hold(p.id, reader, writer)
        except (OSError, asyncio.TimeoutError):
            pass
        except Exception:  # noqa: BLE001
            log.exception("link: a line failed")
        finally:
            with contextlib.suppress(Exception):
                writer.close()

    async def _dial(self, pid: str) -> None:
        wait = 1.0
        while (p := self.store.get(pid)) is not None and p.address:
            try:
                host, port = split_address(p.address)
                reader, writer = await asyncio.wait_for(asyncio.open_connection(
                    host, port, ssl=context(self.store.identity(), server=False, trust=[p.cert]), limit=MAX_RECORD), HANDSHAKE_S)
            except ssl.SSLCertVerificationError:
                self._trouble[pid] = f"Somebody else answers at {p.address}. Perhaps their address has changed."
            except (OSError, asyncio.TimeoutError, UnicodeError, CodeError):
                self._trouble[pid] = f"Nobody answers at {p.address}. Their Alice is off, has this switched off, or has another address now."
            else:
                try:
                    if await self._hold(pid, reader, writer):
                        wait = 1.0
                        self._trouble[pid] = "The line broke off. It is being dialled again."
                    else:
                        self._trouble[pid] = "They don't let us in. Perhaps they have ended the connection."
                finally:
                    writer.close()
            await asyncio.sleep(wait * random.uniform(0.8, 1.2))
            wait = min(wait * 2, BACKOFF_MAX_S)

    async def _hold(self, pid: str, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> bool:
        """Until the line ends. Whether it ever worked."""
        await self._cut(pid)                     # a new line takes the old one's place
        line = self._lines[pid] = _Line(pid, reader, writer)
        ping = asyncio.create_task(self._ping(line))
        jobs: set[asyncio.Task] = set()
        try:
            await self._tell_state(pid)
            while (got := await _record(reader, QUIET_S)) is not None:
                if self._lines.get(pid) is not line or (p := self.store.get(pid)) is None:
                    break
                kind = got.get("k")
                if kind == "state":
                    self._state(p, line, got)
                elif kind == "msg":
                    if len(jobs) >= 4:
                        break                    # nobody of good will sends five at once
                    job = asyncio.create_task(self._message(p, line, got))
                    jobs.add(job)
                    job.add_done_callback(jobs.discard)
                elif kind in ("got", "no"):
                    f = line.waiting.get(str(got.get("id")))
                    if f is not None and not f.done():
                        f.set_result("" if kind == "got" else str(got.get("why")))
                elif kind == "bye":
                    p.ended = True
                    self.store.save()
                    self._emit("link_ended_by_them", partner=pid)
                    later = asyncio.create_task(self._apply())      # not from in here: it ends this very task
                    self._later.add(later)
                    later.add_done_callback(self._later.discard)
                    break
                elif kind != "ping":
                    log.warning("link: %s said something this version doesn't know; line closed", pid)
                    break
        except OSError:
            pass
        finally:
            ping.cancel()
            if line.up and (p := self.store.get(pid)) is not None:
                p.seen = self._clock()
                self.store.save()
            line.close()
            if self._lines.get(pid) is line:
                del self._lines[pid]
        return line.up

    async def _ping(self, line: _Line) -> None:
        with contextlib.suppress(OSError):
            while True:
                await asyncio.sleep(PING_S)
                await line.say(k="ping")

    def _state(self, p: Partner, line: _Line, got: dict[str, Any]) -> None:
        line.up, line.paused = True, got.get("paused") is True
        self._trouble.pop(p.id, None)
        yes = got.get("yes") is True
        # The name counts until our owner has said yes to it.
        name = p.name if p.mine else clean_name(got.get("name")) or p.name
        if (yes, name) != (p.theirs, p.name):
            p.theirs, p.name = yes, name
            self.store.save()
        self._changed()

    # -- messages ---------------------------------------------------------------------------------

    def _over_limit(self, pid: str) -> bool:
        now, hits = self._clock(), self._hits.setdefault(pid, deque())
        while hits and hits[0] <= now - 3600:
            hits.popleft()
        if len(hits) >= PER_HOUR:
            return True
        hits.append(now)
        return False

    async def _message(self, p: Partner, line: _Line, got: dict[str, Any]) -> None:
        mid, text, hop = got.get("id"), got.get("text"), got.get("hop")
        if not isinstance(mid, str) or not re.fullmatch(r"[0-9a-f]{32}", mid):
            return line.close()
        if not isinstance(text, str) or not text.strip() or type(hop) is not int or hop < 0:
            why = "refused"
        elif not p.confirmed:
            why = "unconfirmed"
        elif p.paused:
            why = "paused"
        elif len(text) > MAX_TEXT:
            why = "long"
        elif self._over_limit(p.id):
            why = "limit"
        else:
            try:
                why = await self._take(p, text, min(hop, MAX_HOPS))
            except Exception:  # noqa: BLE001
                log.exception("link: a message couldn't be taken in")
                why = "busy"
        self._emit("link_message_in", partner=p.id, chars=len(text) if isinstance(text, str) else 0, refused=why)
        if not why:
            p.used = self._clock()
            self.store.save()
        with contextlib.suppress(OSError):
            await (line.say(k="no", id=mid, why=why) if why else line.say(k="got", id=mid))

    async def send(self, pid: str, text: str, hop: int = 0) -> None:
        """Until they have it. :class:`LinkError` says why not."""
        p = self.store.get(pid)
        if not self.on:
            raise LinkError("not sent: the person you work for has switched connections with other households off")
        if p is None:
            raise LinkError("not sent: there is no connection with them any more")
        if p.ended:
            raise LinkError("not sent: they have ended the connection. For a new one, one of the two owners invites the other again")
        if not p.confirmed:
            raise LinkError("not sent: the connection isn't confirmed on both sides yet")
        if p.paused:
            raise LinkError("not sent: the person you work for has paused the connection")
        if len(text) > MAX_TEXT:
            raise LinkError(f"not sent: {MAX_TEXT} characters at most")
        if hop > MAX_HOPS:
            raise LinkError("not sent: enough back and forth by yourselves. Leave it here, or ask the person you work for")
        until = time.monotonic() + WAIT_FOR_LINE_S
        while (line := self._lines.get(pid)) is None or not line.up:
            if time.monotonic() > until:
                raise LinkError("not sent: the line to them is down at the moment")
            await asyncio.sleep(0.1)
        mid = uuid.uuid4().hex
        answer = line.waiting[mid] = asyncio.get_running_loop().create_future()
        try:
            await line.say(k="msg", id=mid, text=text, hop=hop)
            why = await asyncio.wait_for(answer, WAIT_FOR_RECEIPT_S)
        except (OSError, asyncio.TimeoutError):
            raise LinkError("no receipt came: it may or may not have arrived. Don't send it again by yourself") from None
        finally:
            line.waiting.pop(mid, None)
        self._emit("link_message_out", partner=pid, chars=len(text), refused=why)
        if why:
            raise LinkError(f"not delivered: {_WHY.get(why, _WHY['refused'])}")
        p.used = self._clock()
        self.store.save()

    # -- for the app ------------------------------------------------------------------------------------

    def _number(self, cert: bytes) -> str:
        if cert not in self._numbers:
            self._numbers[cert] = compare_number(self.store.identity().cert, cert)
        return self._numbers[cert]

    def view(self) -> dict[str, Any]:
        s, i = self.store, self._invitation
        out: dict[str, Any] = {"on": self.on, "unfit": self.unfit, "problem": self.problem, "name": s.name, "address": s.address, "port": self._port,
                               "invitation": None, "partners": []}
        if i is not None and i.ends > self._clock():
            out["invitation"] = {"code": i.code.text(), "address": i.code.address, "left": int(i.ends - self._clock())}
        for p in s.partners:
            line = self._lines.get(p.id)
            up = line is not None and line.up
            state = ("ended" if p.ended else "confirm" if not p.mine else "waiting" if not p.theirs else "paused" if p.paused
                     else "off" if not self.on else "down" if not up else "paused_by_them" if line.paused else "up")
            out["partners"].append({
                "id": p.id, "name": p.name, "state": state, "line": up, "number": "" if p.confirmed or p.ended else self._number(p.cert),
                "seen": p.seen, "used": p.used, "dials": bool(p.address), "address": p.address, "paused": p.paused,
                "trouble": "" if up or p.ended or not self.on else self._trouble.get(p.id, "") if p.address else self.problem})
        return out

