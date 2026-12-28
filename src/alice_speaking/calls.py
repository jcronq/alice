"""Signal voice calls, the daemon's part: who may call, and calling somebody.

The call itself is held by the web console, which has the speech models
(``apps/alice-console/backend/calls``). The two share one directory, ``calls/``
next to the daemon's state directory:

* ``policy.json``: written here at start and when the settings change. Who may
  call, by the Signal numbers and account ids in the address book. The console
  goes by nothing else, and without this file there are no calls.
* ``bridge.sock``: where the console takes requests to call or hang up.
* ``rings.json``: whom she has rung, when and for which request. Written before
  the phone rings, so neither a turn that runs twice nor a restart rings twice.

Settings (``speaking.calls`` in ``alice.config.json``)::

    "calls": {"enabled": true, "allow": ["<principal id>", ...], "max_minutes": 60}

People are listed by their id in ``principals.yaml``; a display name doesn't
work, because people choose their own on Signal.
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
from typing import Any, Callable, Optional

from .domain.principals import AddressBook, PrincipalRecord
from .pipeline.quiet_hours import is_quiet_hours
from .retrieval.cue_query import OWNER_ONLY_TRANSPORTS

log = logging.getLogger(__name__)

POLICY = "policy.json"
BRIDGE = "bridge.sock"
RINGS = "rings.json"
#: The bridge answers once Signal has started ringing.
RING_TIMEOUT_S = 40.0
#: Signal gives up after a minute.
ANSWER_TIMEOUT_S = 90.0
#: After a call, one that nobody asked for has to wait this long.
RETRY_AFTER_S = 600.0
#: How long a request is remembered. Nothing repeats a turn after days.
FORGET_AFTER_S = 30 * 86400.0
MAX_MINUTES = 60.0

_ERRORS = {
    "not_allowed": "they are not on the list of people you may call",
    "busy": "there is already a call going on",
    "unavailable": "calling isn't working right now (the console isn't connected to Signal)",
    "failed": "Signal couldn't place the call",
}
#: Answers after which no phone has rung.
_NOT_RUNG = frozenset({"not_allowed", "busy", "unavailable"})

NOT_FROM_A_GROUP = "not from a group chat: somebody on the list has to ask you directly"


@dataclass(frozen=True)
class Turn:
    """What a turn is about, as far as ringing somebody goes."""

    turn_id: str
    #: Stays the same when the turn is run again.
    requests: frozenset[str]
    #: Principal id of whom the turn is for; ``""``: nobody, a thought of hers.
    person: str = ""
    #: That person is talking to her now, as opposed to a job they once started.
    live: bool = False
    emergency: bool = False


def settings(speaking: dict[str, Any]) -> dict[str, Any]:
    s = (speaking or {}).get("calls")
    return s if isinstance(s, dict) else {}


def enabled(speaking: dict[str, Any]) -> bool:
    return settings(speaking).get("enabled") is True


def max_minutes(speaking: dict[str, Any]) -> float:
    m = settings(speaking).get("max_minutes", MAX_MINUTES)
    ok = isinstance(m, (int, float)) and not isinstance(m, bool) and m >= 1
    return float(m) if ok else MAX_MINUTES


def allowed_people(speaking: dict[str, Any], book: AddressBook) -> list[PrincipalRecord]:
    """The people who may call and be called. Empty when calls are off."""
    listed = settings(speaking).get("allow")
    if not enabled(speaking) or not isinstance(listed, (list, tuple)):
        return []
    out = []
    for record in book.all_principals():
        if record.id not in listed or not record.allowed or record.acts_on_behalf_of:
            continue
        if signal_ids(record):
            out.append(record)
        else:
            log.warning("calls: %s has no Signal address in the address book", record.id)
    unknown = {str(x) for x in listed} - {r.id for r in book.all_principals()}
    if unknown:
        log.warning("calls: no such people in the address book: %s", ", ".join(sorted(unknown)))
    return out


def signal_ids(record: PrincipalRecord) -> list[str]:
    """Their Signal number and account id, the preferred one first."""
    own = [c for c in record.channels if c.transport == "signal" and not c.address.startswith("group")]
    return [c.address for c in sorted(own, key=lambda c: not c.preferred)]


def spoken_name(record: PrincipalRecord) -> str:
    """"Carolyn (my mother)" is "Carolyn" on the phone."""
    return re.sub(r"\s*\(.*?\)", "", record.display_name).strip() or record.id


class Calls:
    def __init__(
        self,
        *,
        folder: pathlib.Path,
        speaking: dict[str, Any],
        book: AddressBook,
        owner_id: Optional[str],
        on_no_answer: Callable[[str], None],
    ) -> None:
        self._folder = folder
        self._speaking = speaking
        self._book = book
        self._owner_id = owner_id
        self._on_no_answer = on_no_answer
        self._expected: Optional[Turn] = None
        self._turn: Optional[Turn] = None
        #: Calls this process is waiting to see answered, by their time.
        self._following: set[float] = set()
        self._tasks: set[asyncio.Task] = set()

    # -- who may call ------------------------------------------------------

    def write_policy(self) -> None:
        """Tell the console who may call. An installation that never had
        calls gets no file and no directory."""
        path = self._folder / POLICY
        on = enabled(self._speaking)
        if not on and not path.exists():
            return
        doc = {
            "enabled": on,
            "max_minutes": max_minutes(self._speaking),
            "people": [
                {
                    "id": r.id,
                    "name": spoken_name(r),
                    # Their own thread in the console; the owner's is the default one.
                    "thread": None if r.id == self._owner_id else r.id,
                    "signal": signal_ids(r),
                }
                for r in allowed_people(self._speaking, self._book)
            ],
        }
        try:
            self._write(path, doc)
        except OSError:
            log.exception("calls: couldn't write %s", path)

    def _write(self, path: pathlib.Path, doc: Any) -> None:
        self._folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(doc, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)

    # -- whose turn it is --------------------------------------------------

    def expect(
        self,
        turn_id: str,
        *requests: str,
        speaking_to: Optional[tuple[str, Optional[str]]] = None,
        started_by: Optional[str] = "",
        emergency: bool = False,
    ) -> None:
        """What the turn ``turn_id``, about to start, is about.

        ``speaking_to``: ``(transport, native id)`` of whoever wrote to her, or
        ``("console", thread)``. ``started_by``: for a finished job, the person
        whose turn started it (``None``: not known). Neither: a thought."""
        person: Optional[str] = started_by
        if speaking_to is not None:
            person = self._person(*speaking_to)
        if person is None:
            self._expected = None       # nobody we know: this turn can't ring
            return
        self._expected = Turn(
            turn_id, frozenset(requests), person, live=speaking_to is not None, emergency=emergency
        )

    def _person(self, transport: str, native_id: Optional[str]) -> Optional[str]:
        if transport in OWNER_ONLY_TRANSPORTS or (transport == "console" and native_id is None):
            return self._owner_id
        record = (
            self._book.lookup_by_id(native_id or "")
            if transport == "console"
            else self._book.lookup_by_native(transport, native_id or "")
        )
        return (record.acts_on_behalf_of or record.id) if record is not None else None

    def new_turn(self, turn_id: str) -> None:
        expected, self._expected = self._expected, None
        self._turn = expected if expected is not None and expected.turn_id == turn_id else None

    def end_turn(self) -> None:
        self._turn = None

    @property
    def asker(self) -> Optional[str]:
        """Whom the running turn is for (``Turn.person``); ``None``: not known."""
        return self._turn.person if self._turn is not None else None

    # -- calling somebody --------------------------------------------------

    async def place(self, person: str, opening: str, *, urgent: bool) -> tuple[bool, str]:
        """Ring ``person`` once, if the running turn may."""
        if not enabled(self._speaking):
            return False, "calls are switched off"
        turn = self._turn
        if turn is None:
            return False, "nobody who may have you call people has asked for it"
        people = allowed_people(self._speaking, self._book)
        if turn.person and turn.person not in {r.id for r in people}:
            return False, "the person you are talking to may not have you call people"
        wanted = person.strip().lower()
        who = next((r for r in people if wanted in (r.id.lower(), r.display_name.lower())), None)
        if who is None:
            return False, _ERRORS["not_allowed"]
        if turn.person and turn.person not in (who.id, self._owner_id):
            return False, "they can only ask you to call themselves"
        # In a turn nobody is talking in, "urgent" may come from any text she
        # has read. Alarms have a turn of their own kind.
        urgent = turn.emergency or (urgent and turn.live)
        if not urgent and is_quiet_hours({"quiet_hours": settings(self._speaking).get("quiet_hours")}):
            return False, "it is night. Only an emergency, or being asked to call right now, is urgent enough"
        try:
            rings = self._rings()
            why_not = self._rung_already(turn, who, rings)
            if why_not:
                return False, why_not
            ring = {"requests": sorted(turn.requests), "person": who.id, "at": time.time(), "state": "ringing"}
            self._write(self._folder / RINGS, [*rings, ring])
        except (OSError, ValueError, KeyError, TypeError) as e:
            log.error("calls: %s can't be used, so nobody is rung: %s", self._folder / RINGS, e)
            return False, "you can't tell whether you have rung them already. Send a message instead"
        self._following.add(ring["at"])
        ok, error = await self._ring(who, opening, ring)
        if ok:
            return True, spoken_name(who)
        self._done(ring, None if error in _NOT_RUNG else "missed")
        return False, _ERRORS[error]

    def _rings(self) -> list[dict[str, Any]]:
        try:
            rings = json.loads((self._folder / RINGS).read_text())
        except FileNotFoundError:
            return []
        return [r for r in rings if time.time() - float(r["at"]) < FORGET_AFTER_S and r["requests"] and r["person"]]

    def _rung_already(self, turn: Turn, who: PrincipalRecord, rings: list[dict[str, Any]]) -> Optional[str]:
        if any(turn.requests & set(r["requests"]) for r in rings):
            return "you have already rung for this; don't try again unless you are asked to"
        recent = [r for r in rings if r["person"] == who.id and time.time() - r["at"] < RETRY_AFTER_S]
        if any(r["state"] == "ringing" and r["at"] not in self._following for r in recent):
            return (
                "you were restarted while you were calling them a few minutes ago, so you may just "
                "have spoken. Send a message instead"
            )
        if turn.live or not recent:
            return None
        if not turn.emergency:
            return "you called them a few minutes ago. Send a message instead"
        if any(r["state"] == "missed" for r in recent):
            return "they didn't answer a few minutes ago. Send a message instead"
        return None

    def _done(self, ring: dict[str, Any], state: Optional[str]) -> None:
        """How the call went; ``None``: their phone never rang."""
        self._following.discard(ring["at"])
        try:
            rings = [r for r in self._rings() if r["at"] != ring["at"]]
            self._write(self._folder / RINGS, [*rings, {**ring, "state": state}] if state else rings)
        except (OSError, ValueError, KeyError, TypeError):
            log.exception("calls: couldn't note how the call went")

    async def _ring(self, who: PrincipalRecord, opening: str, ring: dict[str, Any]) -> tuple[bool, str]:
        try:
            reader, writer = await asyncio.open_unix_connection(str(self._folder / BRIDGE))
        except OSError:
            return False, "unavailable"
        try:
            writer.write(json.dumps({"op": "call", "to": who.id, "opening": opening}).encode() + b"\n")
            await writer.drain()
            answer = json.loads(await asyncio.wait_for(reader.readline(), RING_TIMEOUT_S))
        except (OSError, ValueError, asyncio.TimeoutError):
            writer.close()
            return False, "failed"
        if not answer.get("ok"):
            writer.close()
            error = str(answer.get("error"))
            return False, error if error in _ERRORS else "failed"
        task = asyncio.create_task(self._follow(who, ring, reader, writer))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return True, ""

    async def _follow(self, who: PrincipalRecord, ring: dict[str, Any], reader: Any, writer: Any) -> None:
        """Wait for them to answer; the turn that called is long over."""
        try:
            status = json.loads(await asyncio.wait_for(reader.readline(), ANSWER_TIMEOUT_S)).get("status")
        except (OSError, ValueError, asyncio.TimeoutError):
            status = "no_answer"
        finally:
            writer.close()
        answered = status == "answered"
        self._done(ring, "answered" if answered else "missed")
        if not answered:
            self._on_no_answer(spoken_name(who))

    async def hang_up(self) -> bool:
        """End the call that is going on, after what she still has to say."""
        try:
            reader, writer = await asyncio.open_unix_connection(str(self._folder / BRIDGE))
            try:
                writer.write(b'{"op": "hang_up"}\n')
                await writer.drain()
                return bool(json.loads(await asyncio.wait_for(reader.readline(), 5)).get("ok"))
            finally:
                writer.close()
        except (OSError, ValueError, asyncio.TimeoutError):
            return False


def drop_no_answer_surface(surface_dir: pathlib.Path, name: str) -> None:
    """Let her know, as a thought of her own, so she can write instead."""
    now = time.strftime("%Y-%m-%dT%H-%M-%S")
    tmp = surface_dir / f".tmp-{now}-call"
    try:
        surface_dir.mkdir(parents=True, exist_ok=True)
        tmp.write_text(
            f"""---
priority: action
type: call-not-answered
reply_expected: false
created: {time.strftime("%Y-%m-%d")}
source: speaking
---

# {name} didn't answer your call

You just called {name} on Signal and nobody picked up. Don't call again. If it
still matters, send {name} a short message saying what it was about.
""",
            encoding="utf-8",
        )
        os.replace(tmp, surface_dir / f"{now}-call-not-answered.md")
    except OSError:
        log.exception("calls: couldn't note the unanswered call")
