"""After a phone call: the minutes, on Signal, to the person whose phone it was.

The console notes when a call begins and ends (``talk-<id>.json`` in the calls folder,
apps/alice-console/backend/calls/journal.py). About a minute after the end Alice gets a turn
in her normal session, with what was said, and writes the minutes herself.

What the code sees to, whatever she writes:

* One set of minutes, also for several short calls in a row, and only when the last turn of
  the call is over.
* They go to that person's own Signal chat and nowhere else (:meth:`CallMinutes.send`).
* A call goes first. If one begins while she is writing, the turn ends, and the minutes come
  after that call, for both.
* A restart neither loses them nor sends them twice. ``minutes.json`` says ``sending`` before
  the message leaves. If she was cut off right then, nobody knows whether it did, and it
  isn't sent again.

Off with ``"minutes": false`` under ``speaking.calls``.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import pathlib
import re
import time
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Iterable, Optional

import httpx

from core.kernel import NullHandler

from . import note_owner, other_people, soul
from .call_answer import SAID
from .call_director import _rows
from .domain.principals import PrincipalRecord
from .internal.surfaces import hand_in
from .outbound_privacy import OutboundRefused
from .transports.base import ChannelRef

if TYPE_CHECKING:
    from .calls import Calls

log = logging.getLogger(__name__)

MINUTES = "minutes.json"
KIND = "call_minutes"
#: After the end of a call: they may ring again, and she may still be at the last turn.
WAIT_S = 60.0
POLL_S = 5.0
#: This long after the call they are surely awake, whatever the time.
AWAKE_S = 3600.0
#: Minutes nobody could write for so long are of no use any more.
MAX_AGE_S = 12 * 3600.0
TRIES = 3
#: So often they wait for a console that doesn't answer. Then they are written from memory.
WAITS = 5
#: A message being sent isn't broken off.
SENDING_S = 15.0
#: One Signal message (``SIGNAL_CAPS.max_message_bytes``).
MAX_BYTES = 1900
MAX_CHARS = 60_000
_CALL_SURFACE = re.compile(r"^voice_mode:\s*call\s*$", re.M)


@dataclass(frozen=True)
class CallMinutesEvent:
    """It is time for these minutes."""

    entry: str


class Writing(NullHandler):
    """The turn she writes them in; for the turn runner it is like an answer on the phone."""

    #: Sending nothing is fine, so it is never a missed reply.
    answered = True

    def __init__(self, entry: dict[str, Any], who: PrincipalRecord, channel: ChannelRef) -> None:
        self.entry, self.who, self.channel = entry["id"], who, channel
        self.ended = max(c["ended"] for c in entry["calls"])
        #: Somebody is on the phone.
        self.stopped = asyncio.Event()
        #: Part of the call was private: no words of this turn in a log.
        self.wordless = False
        self.state = ""                 # sending | sent | unsure
        self._free = asyncio.Event()
        self._free.set()

    async def finish_tools(self) -> None:
        try:
            await asyncio.wait_for(self._free.wait(), SENDING_S)
        except asyncio.TimeoutError:
            pass


class CallMinutes:
    """An event source of the daemon's: hands out the turns and runs them."""

    name = "call-minutes"
    event_type = CallMinutesEvent

    def __init__(self, calls: "Calls") -> None:
        self._calls = calls
        self._queued: set[str] = set()
        self.on_the_phone = False
        #: The turn that is going on.
        self.writing: Optional[Writing] = None
        #: …and perhaps in another session (:mod:`.talk_session`).
        self.others: list["CallMinutes"] = []

    def _all_writing(self) -> list[Writing]:
        return [m.writing for m in {id(m): m for m in (self, *self.others)}.values() if m.writing is not None]

    def wanted(self) -> bool:
        from .calls import settings

        return settings(self._calls._speaking).get("minutes", True) is True

    # -- what is to be written ----------------------------------------------

    def _load(self) -> list[dict[str, Any]]:
        try:
            entries = json.loads((self._calls._folder / MINUTES).read_text())
            return [e for e in entries if time.time() - max(c["ended"] for c in e["calls"]) < 2 * MAX_AGE_S]
        except FileNotFoundError:
            return []
        except (OSError, ValueError, KeyError, TypeError):
            log.exception("calls: %s can't be used", MINUTES)
            return []

    def _save(self, entries: list[dict[str, Any]]) -> None:
        self._calls._write(self._calls._folder / MINUTES, entries)

    def _note(self, entry_id: str, **more: Any) -> None:
        self._save([{**e, **more} if e["id"] == entry_id else e for e in self._load()])

    def look(self) -> None:
        """Take in the calls that are over, and see whether one is going on."""
        from .calls import max_minutes

        now, busy = time.time(), False
        entries, taken, new = self._load(), [], False
        for path in sorted(self._calls._folder.glob("talk-*.json")):
            try:
                doc = json.loads(path.read_text())
                if "closed" not in doc:
                    if now - doc["began"] < 60 * max_minutes(self._calls._speaking) + 600:
                        busy = True
                        continue
                    doc |= {"ended": now, "closed": now, "why": "crash"}      # the console never came back
                call = {k: doc[k] for k in ("id", "began", "ended", "closed")}
                call |= {"why": str(doc.get("why") or ""), "opening": str(doc.get("opening") or "")}
                person = str(doc["person"])
            except FileNotFoundError:
                continue
            except (OSError, ValueError, KeyError, TypeError) as e:
                log.warning("calls: %s can't be used (%s)", path.name, type(e).__name__)
                continue
            taken.append(path)
            if now - call["ended"] < MAX_AGE_S and not any(call["id"] == c["id"] for e in entries for c in e["calls"]):
                new = True
                self._add(entries, person, call)
        if new:
            self._save(entries)
        for path in taken:
            path.unlink(missing_ok=True)
        self.on_the_phone = busy
        if busy:
            for w in self._all_writing():
                w.stopped.set()

    def _add(self, entries: list[dict[str, Any]], person: str, call: dict[str, Any]) -> None:
        for e in entries:
            if e["person"] != person or e["state"] != "waiting":
                continue
            writing = [w for w in self._all_writing() if w.entry == e["id"]]
            if any(w.state for w in writing):
                continue                          # on its way already, without this call
            for w in writing:
                w.stopped.set()
            e["calls"].append(call)
            return
        entries.append({"id": uuid.uuid4().hex, "person": person, "calls": [call], "state": "waiting", "tries": 0})

    def due(self, surface_dir: pathlib.Path) -> list[str]:
        now = time.time()
        ready = [e["id"] for e in self._load() if e["state"] == "waiting" and e["id"] not in self._queued
                 and now >= max(max(c["ended"] for c in e["calls"]) + WAIT_S, e.get("not_before", 0))]
        return [] if not ready or self.on_the_phone or _call_turns_left(surface_dir) else ready

    # -- whose turn it is -----------------------------------------------------

    def producer(self, ctx: Any) -> asyncio.Task:
        return asyncio.create_task(self._run(ctx), name="minutes-produce")

    async def _run(self, ctx: Any) -> None:
        while not ctx._stop.is_set():
            try:
                self.look()
                for entry in self.due(ctx._surface_watcher.surface_dir):
                    self._queued.add(entry)
                    await hand_in(ctx, CallMinutesEvent(entry))
            except Exception:  # noqa: BLE001 — the next look may work
                log.exception("calls: looking for minutes to write failed")
            await asyncio.sleep(POLL_S)

    async def handle(self, ctx: Any, event: CallMinutesEvent) -> None:
        try:
            self.look()                           # it may have waited behind something long
            entry = next((e for e in self._load() if e["id"] == event.entry), None)
            if entry is None or entry["state"] != "waiting" or self.on_the_phone:
                return
            why_not, who, what = self._why_not(entry)
            private = SAID in what
            if private:
                got = await self._calls.private.words(person=who.id, calls=[c["id"] for c in entry["calls"]])
                if got is None and entry.get("waited", 0) < WAITS:      # the console is being restarted
                    self._note(entry["id"], waited=entry.get("waited", 0) + 1, not_before=time.time() + WAIT_S)
                    return
                self.look()
                if self.on_the_phone:
                    return
                words = (got or {}).get("words")
                why_not, who, what = self._why_not(entry, words if isinstance(words, dict) else {})
            if why_not:
                self._note(entry["id"], state="done")
                ctx.events.emit("call_minutes", person=entry["person"], outcome=why_not)
            else:
                await self._write(ctx, entry, who, what, private)
            if all(e["state"] not in ("waiting", "sending") for e in self._load() if e["id"] == entry["id"]):
                await self._calls._ask(op="told", person=entry["person"], calls=[c["id"] for c in entry["calls"]])
        finally:
            self._queued.discard(event.entry)

    def _why_not(self, entry: dict[str, Any], words: Optional[dict[str, str]] = None) -> tuple[str, Any, str]:
        """…they aren't written, or else for whom and what was said. ``words``: of private messages."""
        from .calls import _chat_log, signal_ids, spoken_name

        calls = self._calls
        if not self.wanted():
            return "switched off", None, ""
        if time.time() - max(c["ended"] for c in entry["calls"]) > MAX_AGE_S:
            return "too late", None, ""
        who = calls._book.lookup_by_id(entry["person"])
        if who is None or not who.allowed or not signal_ids(who):
            return "nobody to write to", None, ""
        rows = _rows(_chat_log(calls._chat_dir(), None if who.id == calls._owner_id else who.id))
        for row in rows if words else ():
            if row.get("from") != "alice":            # they may have asked for a note
                calls.private.heard(words.get(str(row.get("id"))) or words.get(str(row.get("client_id"))))
        what = transcript(rows, entry["calls"], spoken_name(who), words)
        return ("", who, what) if what else ("nothing was said", None, "")

    async def _write(self, ctx: Any, entry: dict[str, Any], who: PrincipalRecord, what: str,
                     private: bool = False) -> None:
        from prompts import load as load_prompt

        from .calls import signal_ids, spoken_name

        address = signal_ids(who)[0]
        w = self.writing = Writing(entry, who, ChannelRef("signal", address, durable=True))
        w.wordless = private
        prompt = load_prompt("speaking.turn.minutes", name=spoken_name(who), recipient=who.id, calls=len(entry["calls"]),
                             transcript=what, private=private, unread=SAID in what, again=entry["tries"] > 0, max_chars=MAX_BYTES - 300)
        before = ctx._current_turn_kind, ctx._current_turn_replied
        ctx._current_turn_kind = KIND
        turn_id, text, error = uuid.uuid4().hex[:12], "", ""
        note_owner.expect(ctx, turn_id, note_owner.of_person(who.id, "call"))
        try:
            text = await ctx._run_turn(
                prompt, turn_id=turn_id, outbound_recipient=None, on_call=w,
                **soul.kwargs(ctx, soul.for_message, ctx, transport="signal", native_id=address),
                **other_people.kwargs(other_people.for_message(ctx, transport="signal", native_id=address)))
        except Exception as e:  # noqa: BLE001
            log.exception("calls: writing the minutes failed")
            error = type(e).__name__
        finally:
            ctx._current_turn_kind, ctx._current_turn_replied = before
            self.writing = None
        if w.state:
            outcome = w.state
        elif w.stopped.is_set():
            outcome = "after the next call"
        elif not error and (text or "").strip(" \n`.") in ("-", "–", "—"):
            outcome = "nothing worth noting"
        elif entry["tries"] + 1 < TRIES:
            outcome = "again"                     # an error, or she wrote them and forgot to send them
            self._note(entry["id"], tries=entry["tries"] + 1, not_before=time.time() + WAIT_S)
        else:
            outcome = "given up"
            log.error("calls: no minutes for %s after %d tries", who.id, TRIES)
        if outcome in ("nothing worth noting", "given up"):
            self._note(entry["id"], state="done")
        ctx.events.emit("call_minutes", turn_id=turn_id, person=who.id, outcome=outcome, error=error or None)

    # -- sending ----------------------------------------------------------------

    async def send(self, daemon: Any, to: Any, text: str, attachments: Optional[list[str]]) -> None:
        """``send_message`` in that turn: once, and to nobody else."""
        w = self.writing
        assert w is not None
        if w.stopped.is_set():
            raise RuntimeError("they are on the phone again. The minutes come after that call: stop here")
        if w.state:
            raise RuntimeError("the minutes have gone out, or may have. Don't send anything more in this turn")
        if isinstance(to, ChannelRef) and not any(
                (c.transport, c.address) == (to.transport, to.address) for c in w.who.channels):
            raise PermissionError(f"the minutes go to {w.who.id} only, whose phone it was")
        if attachments:
            raise PermissionError("the minutes are text only")
        if len(text.encode()) > MAX_BYTES:
            raise ValueError(f"too long for one message. Say it in under {MAX_BYTES - 300} characters")
        self._note(w.entry, state="sending")      # if this fails, nothing is sent
        w.state = "sending"
        w._free.clear()
        try:
            await daemon._dispatch_outbound(w.channel, text, bypass_quiet=time.time() - w.ended < AWAKE_S)
            w.state = "sent"
        except (httpx.ConnectError, httpx.ConnectTimeout, OutboundRefused):
            w.state = ""                          # it surely hasn't left
            raise
        except BaseException:
            w.state = "unsure"
            raise
        finally:
            w._free.set()
            self._note(w.entry, state=w.state or "waiting")
        daemon._turn_last_outbound = text
        daemon._turn_did_send = daemon._current_turn_replied = True


def _call_turns_left(surface_dir: pathlib.Path) -> bool:
    """Is something that was said on the phone still waiting for its turn, or in it?"""
    for path in surface_dir.glob("*.md"):
        try:
            if _CALL_SURFACE.search(path.read_text(errors="replace")[:2048].split("\n---", 1)[0]):
                return True
        except OSError:
            pass
    return False


# -- what was said ---------------------------------------------------------------


def _time(at: Any) -> float:
    try:
        return dt.datetime.fromisoformat(str(at)).timestamp()
    except ValueError:
        return 0.0


def _by(speaker: Any) -> str:
    """Whose voice it was. Nobody is taken for the owner of the phone."""
    who = str(speaker or "short").removeprefix("unconfirmed:")
    if who in ("short", "unknown") or who != str(speaker):
        return "somebody"
    if who == "multiple":
        return "several people"
    guess = who.startswith("probably:")
    return ("probably " if guess else "") + who.removeprefix("probably:").capitalize()


def _line(text: Any) -> str:
    return " / ".join(" ".join(x.split()) for x in str(text or "").splitlines() if x.strip())


def _answers(row: dict[str, Any]) -> set[str]:
    also = row.get("also_in_reply_to")
    return {str(a) for a in (row.get("in_reply_to"), *(also if isinstance(also, list) else ())) if a}


def _one_call(rows: Iterable[dict[str, Any]], call: dict[str, Any], words: dict[str, str]) -> tuple[bool, list[str]]:
    """The lines of one call, and whether anybody but Alice said something. Only what
    belongs to it: other messages in the same chat are left out."""
    theirs: set[str] = set()
    out = []
    if call["opening"]:
        opening = words.get(f"opening-{call['id']}", SAID) if call["opening"] == SAID else call["opening"]
        out.append(f"you, when they picked up: {_line(opening)}")
    for row in rows:
        text, at = row.get("text"), _time(row.get("at"))
        if text == SAID:
            text = words.get(str(row.get("id"))) or words.get(str(row.get("client_id"))) or SAID
        text = _line(text)
        if not text:
            continue
        if row.get("from") != "alice":
            # The chat counts in whole seconds.
            if row.get("voice_mode") == "call" and call["began"] - 1 <= at <= call["closed"] + 1:
                theirs.add(str(row.get("at")))
                out.append(f"{_by(row.get('speaker'))}: {text}")
        elif (to := _answers(row)) and to <= theirs:
            if not (row.get("turn_id") or row.get("by") == "quick"):
                you = "you, in writing in the console's chat"
            elif at > call["ended"]:
                you = "you, but the call was over by then, so they may not have heard it"
            else:
                you = "you"
            out.append(f"{you}: {text}{' (cut off there)' if row.get('cut') else ''}"
                       f"{' [promised to look into it]' if row.get('owed') else ''}")
    return bool(theirs), out


def _hung_up(why: str, name: str) -> str:
    if why == "alice_hung_up":
        return "you hung up"
    if why.lower().replace("_", "") == "signal:remotehangup":
        return f"{name} hung up"
    return "the line broke off"


def transcript(rows: list[dict[str, Any]], calls: list[dict[str, Any]], name: str,
               words: Optional[dict[str, str]] = None) -> str:
    """What was said on these calls, oldest first; ``""`` if nobody but her said anything.
    ``words``: those of private messages, by the ``id`` or ``client_id`` of their row."""
    out, talked = [], False
    for call in sorted(calls, key=lambda c: c["began"]):
        said, lines = _one_call(rows, call, words or {})
        talked |= said
        began, ended = (dt.datetime.fromtimestamp(call[k]).astimezone() for k in ("began", "ended"))
        secs = round(call["ended"] - call["began"])
        lasted = f"{secs} seconds" if secs < 90 else f"{round(secs / 60)} minutes"
        out.append(f"[{began:%A %d %B, %H:%M} to {ended:%H:%M}, {lasted}; {_hung_up(call['why'], name)}]")
        out += lines or ["(nothing was said)"]
        out.append("")
    text = "\n".join(out).strip()
    if len(text) > MAX_CHARS:
        text = "[the beginning is left out]\n" + text[-MAX_CHARS:].split("\n", 1)[-1]
    return text if talked else ""
