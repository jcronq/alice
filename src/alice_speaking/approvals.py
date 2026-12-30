"""The daemon's side of asking for a yes (:mod:`core.approvals`, ``docs/components/approvals.md``).

It brings his answer to the code that asked (:meth:`Approvals.when`), writes to him on Signal if no phone of his was told or it is
urgent, and reads his 👍 or "yes" there. None of Alice's tools reaches this: an answer comes from the console, signed, or
from his own Signal chat through the transport.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import pathlib
import re
import time
from dataclasses import dataclass
from typing import Awaitable, Callable, Optional

from core import approvals as core
from core.approvals import APPROVE, DECLINE, Box, Request, Words, Yes

from .signal_reactions import clean_emoji, plain as plain_emoji

log = logging.getLogger(__name__)

POLL_S = 2.0
#: So long a phone has to be told, before it goes by Signal.
GRACE_S = 90.0
#: The kind anybody may use from the command line: its answer goes to Alice as a surface.
ASK = "ask"

_YES = re.compile(r"(?:(?:yes|yeah|yep|ok|okay|sure|please)[ ,]*)?(?:yes|yeah|yep|ok|okay|sure|approve|approved|do it|go ahead|send it)(?: please| now| anyway| as it is)?", re.I)
_NO = re.compile(r"(?:no|nope|no,? don't|don't|decline|declined|not now)(?: thanks| thank you)?", re.I)
_LIST = re.compile(r"approvals?\??|what needs my (?:yes|ok|approval)\??", re.I)

#: outcome: "approved" (with the yes), "declined", "expired"
Handler = Callable[[Request, str, Optional[Yes]], Awaitable[None]]
#: (person, text, files) -> Signal timestamps. ``person`` "" is the owner.
Send = Callable[[str, str, list], Awaitable[list]]


@dataclass
class _Texted:
    request: Request
    stamps: list


class Approvals:
    def __init__(self, box: Box, send: Send, *, surface_dir: Optional[pathlib.Path] = None,
                 unsend: Optional[Callable[[str, int], Awaitable[None]]] = None, clock: Callable[[], float] = time.time) -> None:
        self.box, self._send, self._unsend, self._surfaces, self._clock = box, send, unsend, surface_dir, clock
        self._kinds: dict[str, tuple[Handler, Optional[Words], Optional[Handler]]] = {}
        #: Only here and not on disk: a file could make his 👍 on something else count for a request.
        self._texted: dict[str, _Texted] = {}
        self._task: Optional[asyncio.Task] = None
        self._swept = 0.0
        self.when(ASK, self._to_alice, words=None)

    @property
    def on(self) -> bool:
        return self.box.on

    def when(self, kind: str, handler: Handler, words: Optional[Words], *, before: Optional[Handler] = None) -> None:
        """``handler`` gets every answer to requests of this kind, also one given while the daemon was down. ``words``: see
        :meth:`core.approvals.Box.take`; None only where a yes makes nothing happen by itself. ``before``: called before a yes
        is taken, to find out what ``words`` needs (what a chat is called)."""
        self._kinds[kind] = (handler, words, before)

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.get_running_loop().create_task(self._run(), name="approvals")

    async def _run(self) -> None:
        while True:
            try:
                await self.look()
            except Exception as exc:  # noqa: BLE001 — one bad round must not end the next ones
                log.error("approvals: a round failed: %s", type(exc).__name__)
            await asyncio.sleep(POLL_S)

    async def look(self) -> None:
        if not self.box.on:
            return
        for r in self.box.all():
            if (self.box.folder / r.id / "handled").exists():
                continue
            state = self.box.state(r.id)
            if state == "open":
                await self._maybe_text(r)
            else:
                await self._over(r, state)
        if self._clock() - self._swept > 3600:
            self._swept = self._clock()
            self.box.sweep()

    # -- the answer --------------------------------------------------------------------

    async def _over(self, r: Request, state: str) -> None:
        handler, words, before = self._kinds.get(r.kind, (None, None, None))
        yes = None
        if handler is not None and state == "approved":
            if before is not None:
                await before(r, state, None)
            yes = await asyncio.to_thread(self.box.take, r.id, kind=r.kind, words=words)
        # First noted, then done: whatever stops us in between, nothing is done twice.
        (self.box.folder / r.id / "handled").touch(mode=0o600)
        texted = self._texted.pop(r.id, None)
        if texted is not None and not self.box.by_signal(r.id):
            await self._take_back(r.for_, texted.stamps)
        if handler is None or state in ("withdrawn", "used"):
            return       # nobody here waits for it: whoever asked takes it with Box.take
        outcome = "approved" if yes is not None else "declined" if state == "declined" else "expired"
        if state == "approved" and yes is None:
            await self._say(r.for_, f"Your yes couldn't be used, so nothing happened: {r.title}")
        try:
            await handler(r, outcome, yes)
        except Exception as exc:  # noqa: BLE001
            log.error("approval %s: %s failed after the answer: %s", r.id, r.kind, type(exc).__name__)
            await self._say(r.for_, f"That didn't work: {r.title} Nothing more happens by itself.")
        finally:
            if yes is not None:
                yes.done()

    async def _take_back(self, person: str, stamps: list) -> None:
        """Answered or gone elsewhere: the text in his Signal chat goes, too."""
        for ts in stamps if self._unsend is not None else ():
            try:
                await self._unsend(person, ts)      # type: ignore[misc]
            except Exception as exc:  # noqa: BLE001 — then it stays, and a 👍 on it is too late
                log.warning("approvals: a Signal text couldn't be taken back: %s", type(exc).__name__)

    async def _to_alice(self, r: Request, outcome: str, yes: Optional[Yes]) -> None:
        if self._surfaces is None:
            return
        said = {"approved": "Yes. Do exactly what stands there, now, and nothing beyond it.", "declined": "No. Don't do it, and don't ask again unless something has changed.",
                "expired": "No answer in time. That is a no: don't do it."}[outcome]
        text = (f"---\npriority: action\ntype: approval-answer\noutcome: {outcome}\napproval: {r.id}\nreply_expected: false\nsource: approvals\n---\n\n"
                f"You asked: {r.title}\nAfter a yes: {r.does}\n\nThe answer: {said}\n")
        now = time.strftime("%Y-%m-%dT%H-%M-%S")
        self._surfaces.mkdir(parents=True, exist_ok=True)
        tmp = self._surfaces / f".tmp-{r.id}"
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, self._surfaces / f"{now}-approval-{r.id[-6:]}.md")

    # -- Signal ---------------------------------------------------------------------------

    async def _maybe_text(self, r: Request) -> None:
        note = self.box.folder / r.id / "signal.json"
        if r.kind not in self._kinds or r.id in self._texted or note.exists():
            return       # another program asked: a 👍 heard here would never reach it, and it may have written to him itself
        due = core.due(r.created, r.urgent or r.night)
        if self._clock() < due or not r.urgent and (self.box.told(r.id) or self._clock() < due + GRACE_S):
            return
        await self._text(r)

    async def _text(self, r: Request) -> None:
        """Everything he says yes to is in it: the words and the files."""
        # Noted first: if it is sent and the note then fails, he would get it again every two seconds.
        (self.box.folder / r.id / "signal.json").write_text(json.dumps({"at": self._clock()}), encoding="utf-8")
        names = "".join(f"\nWith: {f['name']}" for f in r.files)
        text = (f"{r.title}\n\nAfter a yes: {r.does}" + (f"\nWhy I ask: {r.why}" if r.why else "") + names
                + (f"\n\nWord for word:\n{r.text}" if r.text else "")
                + f"\n\n👍 this or answer “yes”, 👎 or “no”. No answer by {self._until(r.expires)} is a no.")
        try:
            stamps = await self._send(r.for_, text, [str(self.box.folder / r.id / "files" / f["id"]) for f in r.files])
        except Exception as exc:  # noqa: BLE001
            log.warning("approvals: %s not sent by Signal: %s", r.id, type(exc).__name__)
            stamps = []
        if stamps:
            old = self._texted.get(r.id)
            self._texted[r.id] = _Texted(r, [*(old.stamps if old else ()), *stamps])
        elif self._clock() - r.created < 600:
            (self.box.folder / r.id / "signal.json").unlink(missing_ok=True)      # tried again

    @staticmethod
    def _until(at: float) -> str:
        import datetime as dt

        t = dt.datetime.fromtimestamp(at, core.HOME)
        return f"{t:%H:%M}" if at - time.time() < 20 * 3600 else f"{t:%A %H:%M}"

    async def _say(self, person: str, text: str) -> None:
        try:
            await self._send(person, text, [])
        except Exception as exc:  # noqa: BLE001
            log.warning("approvals: a word on Signal got lost: %s", type(exc).__name__)

    async def reacted(self, person: str, timestamp: int, emoji: str, removed: bool) -> bool:
        """His 👍 or 👎 in his own chat. True if it was about a request."""
        plain = plain_emoji(clean_emoji(emoji or ""))
        t = next((t for t in self._texted.values() if timestamp in t.stamps and t.request.for_ == person), None)
        if t is None or removed or plain not in ("👍", "👎"):
            return False
        await self._answer(t.request, APPROVE if plain == "👍" else DECLINE, person)
        return True

    async def answered(self, person: str, text: str, quoted: Optional[int], last_sent: int) -> bool:
        """He wrote in his own chat. ``last_sent``: timestamp of the last ordinary message he got from her; a bare "yes" to that means that."""
        if not self.box.on:
            return False
        said = (text or "").strip().rstrip(".!👍 ")
        if _LIST.fullmatch(said):
            waiting = [r for r in self.box.open_ones() if r.for_ == person]
            elsewhere = [r for r in waiting if r.kind not in self._kinds]
            for r in [r for r in waiting if r not in elsewhere][-5:]:
                await self._text(r)
            if elsewhere:
                await self._say(person, "To answer in the app, under Tasks: " + " ".join(r.title for r in elsewhere))
            if not waiting:
                await self._say(person, "Nothing needs your yes.")
            return True
        action = APPROVE if _YES.fullmatch(said) else DECLINE if _NO.fullmatch(said) else ""
        if not action:
            return False
        mine = [t for t in self._texted.values() if t.request.for_ == person]
        if quoted:
            t = next((t for t in mine if quoted in t.stamps), None)
            if t is None:
                return False
        else:
            mine = [t for t in mine if self.box.state(t.request.id) == "open"]
            if not mine or max(max(t.stamps) for t in mine) < last_sent:
                return False       # he means something else
            if len(mine) > 1:
                await self._say(person, "More than one thing is waiting for your yes. Put a 👍 or 👎 on the one you mean.")
                return True
            t = mine[0]
        await self._answer(t.request, action, person)
        return True

    async def _answer(self, r: Request, action: str, person: str) -> None:
        if not self.box.heard(r.id, r.digest, action, person or "owner"):
            now = self.box.state(r.id)
            await self._say(person, "Too late: the time for that one is over, so it is a no." if now == "expired" else "That one is already settled.")
            return
        await self._say(person, f"{'Approved' if action == APPROVE else 'Declined'}: {r.title}")
        await self.look()


__all__ = ["ASK", "Approvals", "Handler"]
