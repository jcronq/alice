"""Signal voice calls, the daemon's part: who may call, and calling somebody.

The call itself is held by the web console, which has the speech models
(``apps/alice-console/backend/calls``). The two share one directory, ``calls/``
next to the daemon's state directory:

* ``policy.json``: written here at start and when the settings change. Who may
  call, by the Signal numbers and account ids in the address book. The console
  goes by nothing else, and without this file there are no calls.
* ``bridge.sock``: where the console takes requests to call or hang up.

Settings (``speaking.calls`` in ``alice.config.json``)::

    "calls": {"enabled": true, "allow": ["<principal id>", ...]}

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
from typing import Any, Callable, Optional

from .domain.principals import AddressBook, PrincipalRecord
from .pipeline.quiet_hours import is_quiet_hours
from .retrieval.cue_query import OWNER_ONLY_TRANSPORTS

log = logging.getLogger(__name__)

POLICY = "policy.json"
BRIDGE = "bridge.sock"
#: The bridge answers once Signal has started ringing.
RING_TIMEOUT_S = 40.0
#: Signal gives up after a minute.
ANSWER_TIMEOUT_S = 90.0
#: After an unanswered call, one that nobody asked for has to wait this long.
RETRY_AFTER_S = 600.0

_ERRORS = {
    "not_allowed": "they are not on the list of people you may call",
    "busy": "there is already a call going on",
    "unavailable": "calling isn't working right now (the console isn't connected to Signal)",
    "failed": "Signal couldn't place the call",
}


def settings(speaking: dict[str, Any]) -> dict[str, Any]:
    s = (speaking or {}).get("calls")
    return s if isinstance(s, dict) else {}


def enabled(speaking: dict[str, Any]) -> bool:
    return settings(speaking).get("enabled") is True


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
        self._placed_this_turn = False
        self._missed: dict[str, float] = {}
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
            self._folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            tmp = path.with_suffix(".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as fh:
                json.dump(doc, fh)
            os.replace(tmp, path)
        except OSError:
            log.exception("calls: couldn't write %s", path)

    # -- calling somebody --------------------------------------------------

    def new_turn(self) -> None:
        self._placed_this_turn = False

    def refusal(self, *, in_group: bool, channel: Any) -> Optional[str]:
        """Why this turn may not start a call, or ``None``. Somebody who may
        not call her may not have her call others either."""
        if not enabled(self._speaking):
            return "calls are switched off"
        if in_group:
            return "not from a group chat: somebody on the list has to ask you directly"
        if channel is None or channel.transport in OWNER_ONLY_TRANSPORTS:
            return None
        asking = self._book.lookup_by_native(channel.transport, channel.address)
        ids = {asking.id, asking.acts_on_behalf_of} if asking is not None else set()
        if ids & {r.id for r in allowed_people(self._speaking, self._book)}:
            return None
        return "the person you are talking to may not have you call people"

    async def place(self, person: str, opening: str, *, urgent: bool, asked: bool) -> tuple[bool, str]:
        """Ring ``person`` once. ``asked``: somebody is talking to her right
        now, as opposed to a thought or an alarm of her own."""
        people = allowed_people(self._speaking, self._book)
        wanted = person.strip().lower()
        who = next((r for r in people if wanted in (r.id.lower(), r.display_name.lower())), None)
        if who is None:
            return False, _ERRORS["not_allowed"]
        if self._placed_this_turn:
            return False, "you have already rung once; don't try again unless you are asked to"
        if not urgent and is_quiet_hours({"quiet_hours": settings(self._speaking).get("quiet_hours")}):
            return False, "it is night. Only an emergency, or being asked to call right now, is urgent enough"
        waited = time.monotonic() - self._missed.get(who.id, -RETRY_AFTER_S)
        if not asked and waited < RETRY_AFTER_S:
            return False, "they didn't answer a few minutes ago. Send a message instead"
        self._placed_this_turn = True
        try:
            reader, writer = await asyncio.open_unix_connection(str(self._folder / BRIDGE))
        except OSError:
            return False, _ERRORS["unavailable"]
        try:
            writer.write(json.dumps({"op": "call", "to": who.id, "opening": opening}).encode() + b"\n")
            await writer.drain()
            answer = json.loads(await asyncio.wait_for(reader.readline(), RING_TIMEOUT_S))
        except (OSError, ValueError, asyncio.TimeoutError):
            writer.close()
            return False, _ERRORS["failed"]
        if not answer.get("ok"):
            writer.close()
            return False, _ERRORS.get(str(answer.get("error")), _ERRORS["failed"])
        task = asyncio.create_task(self._follow(who, reader, writer))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return True, spoken_name(who)

    async def _follow(self, who: PrincipalRecord, reader: Any, writer: Any) -> None:
        """Wait for them to answer; the turn that called is long over."""
        try:
            status = json.loads(await asyncio.wait_for(reader.readline(), ANSWER_TIMEOUT_S)).get("status")
        except (OSError, ValueError, asyncio.TimeoutError):
            status = "no_answer"
        finally:
            writer.close()
        if status == "answered":
            self._missed.pop(who.id, None)
            return
        self._missed[who.id] = time.monotonic()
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
