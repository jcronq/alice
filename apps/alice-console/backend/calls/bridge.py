"""Who may call, one call at a time, and nothing left behind.

Alice's daemon decides who (``speaking.calls`` and the address book) and writes
it to ``policy.json``; this only ever compares Signal's own identity of a caller
with that list. No list, a broken one or ``enabled: false`` means no calls:
signal-cli then isn't even asked to report them.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .session import Call, Caller, Deps
from .signal_cli import SignalCli, SignalError

log = logging.getLogger("alice-console.calls")

POLICY_EVERY_S = 5.0
MAX_OPENING = 600


@dataclass(frozen=True)
class Policy:
    people: dict[str, Caller]
    max_s: float


def read_policy(path: Path) -> Policy | None:
    """Who may call, and for how long. ``None``: calls are off."""
    try:
        d = json.loads(path.read_text())
        if d.get("enabled") is not True:
            return None
        return Policy({p["id"]: Caller(id=str(p["id"]), name=str(p["name"]), thread=p.get("thread") or None,
                                       signal=tuple(str(s) for s in p["signal"] if s))
                       for p in d["people"]}, max_s=60 * float(d.get("max_minutes") or 60))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        log.warning("calls: policy.json can't be used (%s), so calls are off", type(e).__name__)
        return None


def _tail(ev: dict[str, Any]) -> str:
    """Enough of a stranger's identity to recognise it in the log."""
    return "…" + str(ev.get("number") or ev.get("uuid") or "????")[-4:]


class Bridge:
    def __init__(self, folder: Path, deps: Deps) -> None:
        self._folder, self._deps = folder, deps
        self._policy: Policy | None = None
        self.call: Call | None = None
        self._last: Call | None = None         # this one or the one before
        self._seen: set[int] = set()
        self._signal = SignalCli(folder / "signal-cli.sock", self.on_event, self._tidy, self._lost)
        self._tasks: set[asyncio.Task] = set()
        self._listening: asyncio.Task | None = None
        self._server: asyncio.AbstractServer | None = None

    # ── on and off ──

    async def run(self) -> None:
        """Follow the policy file until cancelled."""
        try:
            while True:
                self._policy = read_policy(self._folder / "policy.json")
                if self._policy is not None and self._listening is None:
                    await self._open()
                elif self._policy is None and self._listening is not None:
                    await self._close("calls_switched_off")
                elif self.call is not None and self.call.who.id not in self._policy.people:
                    self.call.over("no_longer_allowed")
                await asyncio.sleep(POLICY_EVERY_S)
        finally:
            await asyncio.shield(self._close("console_stopping"))

    async def _open(self) -> None:
        self._listening = asyncio.create_task(self._signal.run())
        path = self._folder / "bridge.sock"
        path.unlink(missing_ok=True)
        self._server = await asyncio.start_unix_server(self._serve, str(path))
        os.chmod(path, 0o600)
        log.info("calls: on, for %s", ", ".join(sorted(self._policy.people)) or "nobody")

    async def _close(self, why: str) -> None:
        if self.call is not None:
            self.call.over(why)
        if self._tasks:                        # calls hang up through signal-cli, so before it goes
            await asyncio.wait(self._tasks, timeout=6)
        if self._server is not None:
            self._server.close()
            self._server = None
            (self._folder / "bridge.sock").unlink(missing_ok=True)
        if self._listening is not None:
            self._listening.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._listening
            self._listening = None
            log.info("calls: off (%s)", why)

    # ── signal-cli ──

    async def _tidy(self) -> None:
        """Just connected: end calls nobody is attending to (left over from a
        console that crashed) and remove their sockets."""
        for c in await self._signal.request("listCalls") or []:
            if self.call is None or c.get("callId") != self.call.call_id:
                log.info("calls: ending a call left over from before")
                await self._quietly("hangupCall", c.get("callId"))
        if self.call is None:
            for p in self._folder.glob("call-*.sock"):
                p.unlink(missing_ok=True)

    def _lost(self) -> None:
        if self.call is not None:
            self.call.over("signal:connection_lost")

    async def _quietly(self, method: str, call_id: Any) -> None:
        try:
            await self._signal.request(method, callId=call_id)
        except SignalError as e:
            log.info("calls: %s: %s", method, e)

    def on_event(self, ev: dict[str, Any]) -> None:
        cid, state, call = ev.get("callId"), ev.get("state"), self.call
        if not isinstance(cid, int):
            return
        if call is not None and call.outgoing and call.call_id is None and ev.get("isOutgoing"):
            call.call_id = cid                 # the call we just asked for
        mine = call is not None and call.call_id == cid
        if state == "RINGING_INCOMING" and not ev.get("isOutgoing"):
            if cid not in self._seen:
                self._seen.add(cid)
                self._ringing(cid, ev)
        elif state == "CONNECTED" and mine:
            call.connected(ev.get("inputDeviceName"))
        elif state == "ENDED":
            self._seen.discard(cid)
            if mine:
                call.over(f"signal:{ev.get('reason') or 'ended'}")

    def _ringing(self, cid: int, ev: dict[str, Any]) -> None:
        ids = {str(ev[k]) for k in ("number", "uuid") if ev.get(k)}
        people = self._policy.people.values() if self._policy else ()
        who = next((p for p in people if ids & set(p.signal)), None)
        if who is None:
            log.warning("calls: turned away a call from someone not on the list (%s)", _tail(ev))
            self._spawn(self._quietly("rejectCall", cid))
        elif self.call is not None:
            log.info("calls: %s called during another call: busy", who.id)
            self._spawn(self._quietly("rejectCall", cid))
        else:
            log.info("calls: %s is calling", who.id)
            self._start(Call(who, self._deps, self._folder, self._signal, call_id=cid,
                             max_s=self._policy.max_s))

    async def _server_ready(self) -> bool:
        try:
            if await self._deps.server_ready():
                return True
            log.warning("calls: the status page doesn't know calls yet, so none are taken: restart it")
        except Exception as e:  # noqa: BLE001 — not knowing is a no
            log.warning("calls: the status page doesn't answer, so no calls are taken (%s)", type(e).__name__)
        return False

    def heard(self, row: dict[str, Any]) -> bool:
        """Has this message of hers been said on the phone?"""
        return self._last is not None and str(row.get("id")) in self._last.said

    def _start(self, call: Call) -> None:
        self.call = self._last = call

        async def run() -> None:
            try:
                if not call.outgoing and not await self._server_ready():
                    await self._quietly("rejectCall", call.call_id)
                elif not call.ended:            # they may have given up meanwhile
                    await call.run()
            finally:
                if self.call is call:
                    self.call = None

        self._spawn(run())

    def _spawn(self, coro: Any) -> None:
        t = asyncio.create_task(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    # ── Alice calls somebody ──

    async def _serve(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        async def say(**d: Any) -> None:
            w.write(json.dumps(d).encode() + b"\n")
            await w.drain()

        try:
            req = json.loads(await asyncio.wait_for(r.readline(), 5))
            if req.get("op") == "hang_up":
                if self.call is not None:
                    self.call.end_soon()
                await say(ok=self.call is not None)
            elif req.get("op") == "call":
                await self._call_out(str(req.get("to") or ""), str(req.get("opening") or ""), say)
            else:
                await say(ok=False, error="unknown request")
        except (ValueError, AttributeError, asyncio.TimeoutError, ConnectionError):
            pass
        finally:
            w.close()

    async def _call_out(self, to: str, opening: str, say: Any) -> None:
        who = self._policy.people.get(to) if self._policy else None
        if who is None or not who.signal:
            await say(ok=False, error="not_allowed")
            return
        ready = self.call is None and await self._server_ready()
        if self.call is not None:
            await say(ok=False, error="busy")
            return
        if not ready or not self._signal.connected or self._policy is None:
            await say(ok=False, error="unavailable")
            return
        call = Call(who, self._deps, self._folder, self._signal, opening=opening.strip()[:MAX_OPENING],
                    max_s=self._policy.max_s)
        self._start(call)                      # taken from here on: nobody else gets in between
        log.info("calls: calling %s", who.id)
        try:
            got = await self._signal.request("startCall", recipient=[who.signal[0]])
            if call.call_id is None and isinstance(got, dict):
                call.call_id = got.get("callId")
        except SignalError as e:
            log.warning("calls: calling failed: %s", e)
            call.over("failed")
            await say(ok=False, error="failed")
            return
        if self.call is not call and call.call_id is not None:   # called off while it was dialling
            await self._quietly("hangupCall", call.call_id)
        await say(ok=True, status="ringing")
        await say(status="answered" if await call.decided() else "no_answer")
