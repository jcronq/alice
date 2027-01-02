"""Who may call, one call at a time, and nothing left behind.

Alice's daemon decides who (``speaking.calls`` and the address book) and writes
it to ``policy.json``; this only ever compares Signal's own identity of a caller
with that list. No list, a broken one or ``enabled: false`` means no calls:
signal-cli then isn't even asked to report them.

One console attends to a calls folder (``console.lock``). A second one would hang up the
calls of the first and take its socket away.
"""
from __future__ import annotations

import asyncio
import contextlib
import fcntl
import json
import logging
import os
import socket
import sys
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..playing.library import Library
from .journal import close_left_over
from .phrases import Phrases, ring_back
from .private import Texts
from .session import ELSEWHERE, PATHS, Call, Caller, Deps
from .signal_cli import SignalCli, SignalError
from .tail import _rows

log = logging.getLogger("alice-console.calls")

POLICY_EVERY_S = 5.0
MAX_OPENING = 600
PAGE_S = 8.0                 # a page she is to read to them has to be found by then
RING_BACK_S = 45.0           # how long she tries to reach somebody whose call didn't connect
RING_BACK_AGAIN_S = 180.0    # …and not again this soon after
LINE_CHECK_S = (0.0, 0.5, 2.0)   # before she dials: is signal-cli's own connection alive? waits between tries
LINE_CHECK_TIMEOUT_S = 5.0
ANSWER_NOTED_S = 5.0         # her daemon puts what was heard in the chat
MAX_WORDS = 120_000          # characters, for the minutes: twice what goes into them


@dataclass(frozen=True)
class Policy:
    people: dict[str, Caller]
    max_s: float
    quick: str = ""                    # the model that answers at once while Alice thinks; "": nobody does
    folders: dict[str, list[str]] = field(default_factory=dict)      # what may be played: books, music, sounds


def read_policy(path: Path) -> Policy | None:
    """Who may call, and for how long. ``None``: calls are off."""
    try:
        d = json.loads(path.read_text())
        if d.get("enabled") is not True:
            return None
        return Policy({p["id"]: Caller(id=str(p["id"]), name=str(p["name"]), thread=p.get("thread") or None,
                                       signal=tuple(str(s) for s in p["signal"] if s),
                                       path=PATHS[PATHS.index(p.get("path", "relay"))],
                                       private=p.get("private") is True, audio=p.get("audio") is True)
                       for p in d["people"]}, max_s=60 * float(d.get("max_minutes") or 60),
                      quick=str(d.get("quick") or ""),
                      folders={str(k): [str(f) for f in v] for k, v in (d.get("folders") or {}).items()})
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
        self.talks: dict[str, Call] = {}       # person → their conversation in the console (backend/conversation)
        self._before: deque[set[str]] = deque(maxlen=5)    # the times of what was said on the last calls
        self._asked: Call | None = None        # what her running turn is about
        self._seen: set[int] = set()
        self._signal = SignalCli(folder / "signal-cli.sock", self.on_event, self._tidy, self._lost)
        self._tasks: set[asyncio.Task] = set()
        self._listening: asyncio.Task | None = None
        self._server: asyncio.AbstractServer | None = None
        self._socket_id: tuple[int, ...] | None = None     # which file is the server's own
        self._lock: int | None = None          # we attend to this folder
        self._refused = False
        self._phrases = Phrases()
        self._preparing: asyncio.Task | None = None
        self._rang_back: dict[str, float] = {}
        self._quick_ok = False                 # does the status page know about the quick one?
        self._library: Library | None = None
        self._texts = Texts()                  # who has texted, before a call, that it isn't private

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
                for c in self._live() if self._policy is not None else []:
                    if c.who.id not in self._policy.people:
                        c.over("no_longer_allowed")
                    elif not self._policy.people[c.who.id].private:
                        c.careful("switched off")
                if self._listening is not None:
                    await self._keep_socket()
                await self._look_for_quick()
                if self._policy is not None and (self._preparing is None or self._preparing.done()):
                    self._preparing = asyncio.create_task(
                        self._phrases.prepare([p.name for p in self._policy.people.values()]))
                await asyncio.sleep(POLICY_EVERY_S)
        finally:
            if self._preparing is not None:
                self._preparing.cancel()
            await asyncio.shield(self._close("console_stopping"))

    async def _look_for_quick(self) -> None:
        """Her part of a turn is written by the status page. An older one would have
        both of them answer."""
        ok = False
        if self._policy is not None and self._policy.quick and self._deps.quick_ready is not None:
            try:
                ok = await self._deps.quick_ready()
            except Exception:  # noqa: BLE001 — it is being restarted; ask again
                return
            if ok != self._quick_ok:
                log.info("calls: the quick one is %s", f"on ({self._policy.quick})" if ok
                         else "off: the status page doesn't know her yet, restart it")
        self._quick_ok = ok

    async def _open(self) -> None:
        if not self._claim():
            return
        close_left_over(self._folder)
        self._listening = asyncio.create_task(self._signal.run())
        await self._keep_socket()
        log.info("calls: on, for %s", ", ".join(sorted(self._policy.people)) or "nobody")

    def _claim(self) -> bool:
        """Is there no other console that attends to this folder? The system takes the
        lock back when a process ends, however it ends."""
        try:
            fd = os.open(self._folder / "console.lock", os.O_RDWR | os.O_CREAT, 0o600)
        except OSError as e:
            log.warning("calls: no console.lock (%s), so no calls yet", type(e).__name__)
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            if not self._refused:
                log.warning("calls: another console attends to %s, so this one takes no calls", self._folder)
            self._refused = True
            return False
        self._lock, self._refused = fd, False
        return True

    def _file(self) -> tuple[int, ...] | None:
        """Which file is at bridge.sock now? The number of a deleted one is soon used again,
        so that alone doesn't tell."""
        try:
            st = os.lstat(self._folder / "bridge.sock")
            return st.st_dev, st.st_ino, st.st_mtime_ns
        except OSError:
            return None

    async def _keep_socket(self) -> None:
        """Without bridge.sock Alice can't be heard on a call, and nobody would notice: so
        look whether it is there and ours, and make it again if not. What is connected stays."""
        there = self._file()
        if self._server is not None:
            if there is not None and there == self._socket_id:
                return
            log.warning("calls: bridge.sock %s; making it again", "was replaced" if there else "has vanished")
            self._server.close()
            self._server = self._socket_id = None
        path = self._folder / "bridge.sock"
        try:
            path.unlink(missing_ok=True)
            # From 3.13 on asyncio deletes the file itself, going by its number only.
            self._server = await asyncio.start_unix_server(
                self._serve, str(path), **({"cleanup_socket": False} if sys.version_info >= (3, 13) else {}))
            os.chmod(path, 0o600)
            self._socket_id = self._file()
        except OSError as e:                   # the next look tries again
            log.warning("calls: no bridge.sock (%s)", type(e).__name__)

    async def _close(self, why: str) -> None:
        for c in self._live():
            c.over(why)
        if self._tasks:                        # calls hang up through signal-cli, so before it goes
            await asyncio.wait(self._tasks, timeout=10)
        if self._server is not None:
            self._server.close()
            if self._socket_id is not None and self._file() == self._socket_id:     # another's stays
                (self._folder / "bridge.sock").unlink(missing_ok=True)
            self._server = self._socket_id = None
        if self._listening is not None:
            self._listening.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._listening
            self._listening = None
            log.info("calls: off (%s)", why)
        if self._lock is not None:
            os.close(self._lock)
            self._lock = None

    # ── signal-cli ──

    async def _tidy(self) -> None:
        """Just connected: end calls nobody is attending to (left over from a
        console that crashed) and remove their sockets."""
        # Looked for first: one that is made from now on belongs to a call that is just beginning.
        old = list(self._folder.glob("call-*.sock"))
        for c in await self._signal.request("listCalls") or []:
            if self.call is None or c.get("callId") != self.call.call_id:
                log.info("calls: ending a call left over from before")
                await self._quietly("hangupCall", c.get("callId"))
        if self.call is None:
            for p in old:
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
        if mine:
            call.step(f"{state}{f' ({r})' if (r := ev.get('reason')) else ''}")
        if state == "RINGING_INCOMING" and not ev.get("isOutgoing"):
            if cid not in self._seen:
                self._seen.add(cid)
                self._ringing(cid, ev)
        elif state == "CONNECTED" and mine:
            call.connected(ev.get("inputDeviceName"))
        if self.call is not None and self.call.call_id == cid and state != "ENDED":
            self.call.path_news(str(ev.get("reason") or ""))
        if state == "ENDED":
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
        elif self.call is not None and self.call.outgoing and self.call.who.id == who.id and not self.call.answered:
            log.info("calls: %s calls while she is calling them: theirs is taken", who.id)
            hers = self.call
            hers.over("they_called_again")
            # What she wanted to say she says on theirs; that their first call didn't connect they know.
            hers.instead = self._answer(cid, who, opening="" if hers.ring_back else hers.opening)
            if hers.page:
                self._spawn(hers.instead.player.ready(hers.page))
        elif self.call is not None:
            log.info("calls: %s called during another call: busy", who.id)
            self._spawn(self._quietly("rejectCall", cid))
        else:
            log.info("calls: %s is calling", who.id)
            self._answer(cid, who)

    def _new_call(self, who: Caller, **kw: Any) -> Call:
        return Call(who, self._deps, self._folder, self._signal, max_s=self._policy.max_s,
                    phrases=self._phrases, tell=self.tell, quick=self._policy.quick if self._quick_ok else "",
                    texts=self._texts, library=self.library, **kw)

    @property
    def library(self) -> Library | None:
        folders = self._policy.folders if self._policy is not None else {}
        if self._library is None or self._library.folders != folders:
            self._library = Library(folders) if folders else None
        return self._library

    def _answer(self, cid: int, who: Caller, *, opening: str = "") -> Call:
        if (talk := self.talks.get(who.id)) is not None:
            talk.over("on_the_phone")
        self._start(call := self._new_call(who, call_id=cid, opening=opening))
        return call

    def tell(self, **msg: Any) -> bool:
        """A word to Alice's daemon. She may be restarting, or from before this:
        then she finds a new message by looking for it every few seconds."""
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.setblocking(False)
            try:
                s.sendto(json.dumps(msg).encode(), str(self._folder / "wake.sock"))
                return True
            except OSError:
                return False

    async def _server_ready(self) -> bool:
        try:
            if await self._deps.server_ready():
                return True
            log.warning("calls: the status page doesn't know calls yet, so none are taken: restart it")
        except Exception as e:  # noqa: BLE001 — not knowing is a no
            log.warning("calls: the status page doesn't answer, so no calls are taken (%s)", type(e).__name__)
        return False

    def heard(self, row: dict[str, Any]) -> bool:
        """Has this message of hers been said on the phone, or in a conversation?"""
        return any(str(row.get("id")) in c.said for c in (self._last, *self.talks.values()) if c is not None)

    # ── conversations in the console ──

    def _live(self) -> list[Call]:
        return [c for c in (self.call, *self.talks.values()) if c is not None]

    def person_of(self, thread: "str | None") -> Caller | None:
        """Whose chat this is, if they are on the list and calls are on."""
        if self._policy is None or self._listening is None:
            return None
        return next((p for p in self._policy.people.values() if p.thread == thread), None)

    async def converse(self, who: Caller, make: Any) -> Call | None:
        """Begin a conversation that comes over the web instead of the phone. ``make``: what
        :class:`Call` needs → the conversation. ``None``: the status page isn't up to it."""
        if not await self._server_ready() or self._policy is None:
            return None
        if (old := self.talks.get(who.id)) is not None:
            old.over("elsewhere")
        talk = make(who, self._deps, self._folder, None, phrases=self._phrases, tell=self.tell,
                    quick=self._policy.quick if self._quick_ok else "", texts=self._texts, library=self.library)
        self.talks[who.id] = talk

        async def run() -> None:
            try:
                await talk.run()
            finally:
                self._before.append(set(talk._ours))
                if self.talks.get(who.id) is talk:
                    del self.talks[who.id]

        self._spawn(run())
        return talk

    async def _said_on(self, req: dict[str, Any]) -> Call | None:
        """On which call, or in which conversation, was the message from ``at`` said?"""
        if not self.talks:
            return self.call
        at, until = str(req.get("at") or ""), time.monotonic() + 1.0
        while True:                            # its row in the chat may not have been read yet
            for c in self._live():
                if at in c._ours and ("thread" not in req or c.who.thread == (req["thread"] or None)):
                    return c
            if time.monotonic() > until or any(at in b for b in self._before):
                return None
            await asyncio.sleep(0.02)

    def _start(self, call: Call) -> None:
        self.call = self._last = call

        async def run() -> None:
            ready = True
            try:
                ready = call.outgoing or await self._server_ready()
                if not ready:
                    await self._quietly("rejectCall", call.call_id)
                elif not call.ended:            # they may have given up meanwhile
                    await call.run()
                elif call.no_line:
                    await self._quietly("hangupCall", call.call_id)
            finally:
                self._before.append(set(call._ours))
                if self.call is call:
                    self.call = None
            if ready and call.no_line and self.call is None and self._listening is not None:
                self._line_failed(call.who)

        self._spawn(run())

    # ── a call that didn't connect ──

    def _line_failed(self, who: Caller) -> None:
        """Signal gave us no way to reach them (its list of relay servers comes
        from a connection that can be dead without signal-cli knowing, and it asks
        only once per call). They have just asked to talk, so she calls back: once."""
        if self._policy is None or who.id not in self._policy.people:
            return
        if who.path == "direct":
            # Their network has no direct way, and calling back wouldn't find one.
            log.warning("calls: no direct way to %s's phone; telling them in writing", who.id)
            self._write_instead(who, "no_direct")
            return
        now = time.monotonic()
        if now - self._rang_back.get(who.id, -RING_BACK_AGAIN_S) < RING_BACK_AGAIN_S:
            log.warning("calls: %s's call didn't connect either; telling them in writing", who.id)
            self._write_instead(who)
            return
        self._rang_back[who.id] = now
        log.warning("calls: %s's call didn't connect; calling back", who.id)
        call = self._new_call(who, opening=ring_back(who.name), answer_s=RING_BACK_S)
        call.ring_back = True
        self._start(call)

        async def go() -> None:
            if await self._dial(call) is None:
                await call.decided()
            if not call.answered and call.reason not in ("they_called_again", "console_stopping", "calls_switched_off"):
                log.warning("calls: calling %s back failed (%s)", who.id, call.reason)
                self._write_instead(who)

        self._spawn(go())

    def _write_instead(self, who: Caller, op: str = "no_line") -> None:
        if not self.tell(op=op, person=who.id):
            log.warning("calls: and there is nobody to write to %s", who.id)

    async def _line_is_up(self) -> bool:
        """Any request over signal-cli's connection to Signal finds out whether
        that is dead, and has it replaced. Better now than when the call needs it."""
        for wait in LINE_CHECK_S:
            await asyncio.sleep(wait)
            try:
                await asyncio.wait_for(self._signal.request("listDevices"), LINE_CHECK_TIMEOUT_S)
                return True
            except (SignalError, asyncio.TimeoutError):
                log.info("calls: signal-cli's connection didn't answer")
        return False

    async def _dial(self, call: Call) -> str | None:
        """Ring them. Returns what went wrong."""
        if not await self._line_is_up():
            call.over("failed")
            return "unavailable"
        if call.ended:                         # called off meanwhile
            return "failed"
        try:
            got = await self._signal.request("startCall", recipient=[call.who.signal[0]])
        except SignalError as e:
            log.warning("calls: calling failed: %s", e)
            call.over("failed")
            return "failed"
        if call.call_id is None and isinstance(got, dict):
            call.call_id = got.get("callId")
        if self.call is not call and call.call_id is not None:   # called off while it was dialling
            await self._quietly("hangupCall", call.call_id)
        return None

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
                c = self.call or self._asked
                if c is not None and not c.ended:
                    c.end_soon()
                await say(ok=c is not None and not c.ended)
            elif req.get("op") == "learn_voice":
                c = await self._said_on(req)
                await say(**(c.learn_voice(str(req.get("at") or ""), req.get("stop") is True)
                             if c is not None else {"ok": False, "error": "not_now"}))
            elif req.get("op") == "audio":
                c = next((c for c in self._live() if c.who.id == req.get("person") and c.answered and not c.ended), None)
                await say(**(await c.player.ask(req) if c is not None else {"ok": False, "error": "no_conversation"}))
            elif req.get("op") in ("words", "told", "keep"):
                await say(**self._words(req))
            elif req.get("op") == "private":
                error = self._private(str(req.get("person") or ""), req.get("on") is True, req.get("at"))
                await say(ok=not error, **({"error": error} if error else {}))
            elif req.get("op") == "speak":
                await self._speak(req, r, say)
            elif req.get("op") == "direct" and req.get("opening") is True:
                # Before the first word: only the page.
                c = next((c for c in self._live() if c.who.id == req.get("person") and c.answered and not c.ended), None)
                await (c.duo.direct("", r, say) if c is not None and c.duo is not None else say(ok=False))
            elif req.get("op") == "direct":
                self._asked = c = await self._said_on(req)
                if self._is_over(req, c):
                    await say(ok=False, over=True)
                elif c is not None and c.duo is not None:
                    await c.duo.direct(str(req.get("at") or ""), r, say)
                else:
                    await say(ok=False)
            elif req.get("op") == "call":
                await self._call_out(str(req.get("to") or ""), str(req.get("opening") or ""), say,
                                     str(req.get("read_page") or ""))
            else:
                await say(ok=False, error="unknown request")
        except (ValueError, AttributeError, asyncio.TimeoutError, ConnectionError):
            pass
        finally:
            w.close()

    def _words(self, req: dict[str, Any]) -> dict[str, Any]:
        """What stands as the marker in the chat, between Alice's daemon and :mod:`.kept`.

        ``words``: she wants to know it, of the message from ``at``, for a turn after the call, or
        of ``calls``, for the minutes. Only what she isn't done with. ``told``: now she is.
        ``keep``: she has put a message of hers (``id``) into the chat as the marker."""
        who = self._policy.people.get(str(req.get("person") or "")) if self._policy else None
        if who is None:
            return {"ok": False, "error": "not_allowed"}
        kept, person, op = self._deps.kept, self._deps.whose(who.thread), req["op"]
        if op != "keep" and isinstance(calls := req.get("calls"), list):
            if op == "told":
                kept.done(person, calls)
                return {"ok": True}
            words, left = {}, MAX_WORDS
            for key, text in reversed(kept.of_calls(person, calls).items()):      # the last ones matter most
                if (left := left - len(text)) < 0:
                    break
                words[key] = text
            return {"ok": True, "words": words}
        key = self._client_id(who, str(req.get("at") or ""))
        if op == "words":
            real = kept.owed(person, key) if key else None
            return {"ok": True, "real": real} if real is not None else {"ok": False, "error": "nothing"}
        if op == "told":
            if key:
                kept.told(person, key)
            return {"ok": True}
        call = kept.call_of(person, key) or next((c.words.id for c in (*self._live(), self._last) if c is not None and c.who.id == who.id), "")
        row, text = str(req.get("id") or ""), str(req.get("text") or "")
        if not call or not row or not text:
            return {"ok": False, "error": "nothing"}
        kept.put(person, call, row, text, "alice")
        self._deps.changed(who.thread)         # the row may be on their screen already
        return {"ok": True}

    def _client_id(self, who: Caller, at: str) -> str:
        """The message of a call from ``at``, by the name it was given here."""
        return next((str(r.get("client_id") or "") for r in reversed(_rows(self._deps.chat_log(who.thread)))
                     if at and r.get("at") == at and r.get("from") != "alice" and r.get("voice_mode") == "call"), "")

    def _private(self, person: str, on: bool, at: Any) -> str:
        """They have texted that it is private, or isn't: for the call that is going on or
        the next one. Returns why it doesn't count."""
        call = next((c for c in self._live() if c.who.id == person and not c.ended), None)
        if not on:
            for c in self._live():
                if c.who.id == person:
                    c.careful("a text")
            if call is None or not call.answered:
                self._texts.careful(person)
            return ""
        who = self._policy.people.get(person) if self._policy else None
        if who is None or not who.private:
            return "not_allowed"
        if self._texts.too_late(at):
            return "late"
        if call is not None and call.answered:
            return call.go_private()
        self._texts.private(person)
        return ""

    def _is_over(self, req: dict[str, Any], call: Call | None) -> bool:
        """Was that said on a call that is over?"""
        return call is None or call.ended or any(str(req.get("at")) in b for b in self._before)

    async def _speak(self, req: dict[str, Any], r: asyncio.StreamReader, say: Any) -> None:
        """Alice's answer to the message from ``at``, word by word as she writes it:
        for the call, or (``mode`` "conversation") for the browser.

        Lines from her daemon: ``text`` (the next few letters), ``pause`` (a
        paragraph ends, or a tool is next), ``tool`` (one is; only for the browser), ``message`` (a new message of hers
        begins), ``again`` (this one is written once more), ``elsewhere`` (from
        here on it is no longer for the phone), ``end``, ``noted`` (it is in the
        chat). It gets one: ``why`` it is over and what was ``heard``. Not taken, and
        ``over``: that call has ended, so there is nobody to speak to."""
        at, row_id = str(req.get("at") or ""), str(req.get("id") or "")
        call = await self._said_on(req) if req.get("mode") != "conversation" else None
        over = self._is_over(req, call)
        if over:
            call = None
        self._asked = call
        if req.get("mode") == "conversation":
            a = self._deps.live(req.get("thread") or None, at, row_id)
        else:
            a = await call.answer(at, row_id) if call is not None else None
        await say(ok=a is not None, **({"over": True} if a is None and req.get("mode") != "conversation" and (over or call is None or call.ended) else {}),
                  **(call.for_her(a.turn, a.private) if a is not None and call is not None else {}))
        if a is None:
            return

        async def read() -> None:
            async def over(failed: bool) -> None:
                await (a.close() if call is None else call.written(a, failed=failed))

            failed = True                      # until she says she is done
            try:
                while line := await r.readline():
                    m = json.loads(line)
                    if "text" in m:
                        await a.feed(str(m["text"]))
                    elif "elsewhere" in m:
                        await a.pause()
                        call.say(ELSEWHERE)
                    elif "end" in m:
                        failed = False
                        await over(bool(m.get("failed")))
                    elif "noted" in m:
                        a.noted.set()
                    else:
                        for what in ("pause", "message", "again"):
                            if what in m:
                                await getattr(a, what)()
                        if "tool" in m and call is None:
                            a.look()
            finally:
                a.noted.set()
                if failed and not (call is not None and call.ended):
                    await over(bool(a.text))

        reading = asyncio.create_task(read())
        try:
            await say(**await a.result)
            await asyncio.wait({reading}, timeout=ANSWER_NOTED_S)
        finally:
            reading.cancel()
            with contextlib.suppress(asyncio.CancelledError, ValueError, AttributeError, ConnectionError):
                await reading

    async def _call_out(self, to: str, opening: str, say: Any, page: str = "") -> None:
        """``page``: she calls to read this to them. It is looked for, and its sound begun, before their phone
        rings; if there is none, it doesn't ring."""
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
        call = self._new_call(who, opening=opening.strip()[:MAX_OPENING])
        call.page = page
        self._start(call)                      # taken from here on: nobody else gets in between
        if page:
            try:
                why = await asyncio.wait_for(call.player.ready(page), PAGE_S)
            except asyncio.TimeoutError:
                why = {"error": "unreadable"}
            if why and call.instead is None:
                call.over("no_page")
                await say(ok=False, error="no_page", why=why["error"], items=why.get("items") or [])
                return
        log.info("calls: calling %s", who.id)
        error = await self._dial(call)
        if error is not None and call.instead is None:
            await say(ok=False, error=error)
            return
        await say(ok=True, status="ringing")
        while not (answered := await call.decided()) and call.instead is not None:
            call = call.instead                # they have called meanwhile
        await say(status="answered" if answered else "no_answer")
