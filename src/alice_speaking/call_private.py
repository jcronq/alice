"""Private mode on a call, the daemon's part: only he hears her.

Calls with somebody whom ``speaking.calls.private`` lists are private from the first word,
until he says that somebody else is there; all other calls are careful, as if a stranger were
listening. The console knows which it is and hears what he says about it
(``apps/alice-console/backend/calls/private.py``). He can also text it from his own direct Signal
chat, "not private" or "private", before a call or during one. Code decides here whether a
message is that (:meth:`Private.texted`), as signal-cli delivered it, and tells the console.
Each of her turns asks the console when it begins. Without a clear yes it is careful.

A private turn (``CallAnswer.private``) sees what one in the direct chat sees. What was
private about it must not be found anywhere a careful call leaves nothing private:

* in the console's chat stands :data:`SAID` instead of what the two said, and so in every
  message about it. The console keeps the words for the one whose call it was, and tells them
  to her when a turn of hers needs them, over ``bridge.sock`` (:meth:`Private.words`);
* the event log, the working status and the trace get no words (:class:`Quiet`);
* a finished job of hers starts careful, under a neutral name;
* a message in the console that copies something private is refused (:meth:`Private.refuse`).
  Retelling in other words isn't caught by that. Notes, events and tasks aren't refused: they are hers, as
  after a text message, and say whose they are (:mod:`.note_owner`);
* once the call is careful again, sentences that copy something private are taken out of what
  she wants said and of the page.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import TYPE_CHECKING, Any, Iterable, Optional

from core import secret_net
from core.config.personae import goes_by, placeholder

from . import private_notes
from .call_answer import SAID  # noqa: F401 — it belongs here for whoever looks for it
from .call_director import _runs, without_private
from .domain.principals import PrincipalRecord
from .domain.turn_log import new_turn
from .transports.base import ChannelRef, OutboundMessage

if TYPE_CHECKING:
    from .calls import Calls

log = logging.getLogger(__name__)

#: The name of a job she starts in a private turn.
JOB = "something from a phone call"
#: So many runs of words are kept in memory, the newest.
MAX_RUNS = 200_000
MAX_TEXT = 100_000
#: Without the console's note of when a call began, what comes so long after a private turn belongs to it.
LATER_S = 3600.0
OFF_TRIES = 3
OFF_WAIT_S = 1.0
#: The console may be restarting: waits before each try to reach it.
TRY_S = (0.0, 1.0, 3.0, 10.0)
WORDS_TRIES = 3              # …of those, while a turn waits

_BUDS = r"(?:my )?(?:ear ?buds?|ear ?phones|head ?phones|air ?pods)(?: are)?"
_ON = re.compile(rf"\s*(?:{_BUDS} in|(?:it'?s |we'?re )?private(?: mode)?(?: again| now| on)?)\s*[.!]*\s*", re.I)
_OFF = re.compile(rf"\W*(?:{_BUDS} (?:out|off)|(?:(?:it'?s|we'?re|this is|it|this) )?(?:not|isn'?t) private(?: any ?more| now| right now)?"
                  r"|private(?: mode)? off)\W*", re.I)
#: These are ordinary words as well, so they count only while he is on the phone.
_ALONE = re.compile(r"\s*(?:(?:it'?s )?just (?:us|me)|(?:i'?m|we'?re) alone|(?:he|she|they)(?:'s|'re)? gone|nobody'?s here)"
                    r"(?: again| now)?\s*[.!]*\s*", re.I)
_COMPANY = re.compile(r"\W*(?:(?:somebody|someone)(?:'?s| is)(?: here| with me| listening| in the room)|(?:i'?m|we'?re) not alone|not alone"
                      r"|you'?re on speaker)(?: now| any ?more)?\W*", re.I)

_NOT_ON = {
    "late": "That text came in too late to count, so I'm staying careful on the phone. Text it again.",
}
_NOT_ON_ELSE = "That didn't work, so I'm staying careful on the phone. Text it again in a minute."
_NOT_OFF = "I couldn't switch that off. If we're on the phone, better hang up."

#: Fields of an event that say nothing about what was said.
_PLAIN_FIELDS = frozenset({
    "turn_id", "id", "tool_use_id", "tool_call_id", "session_id", "previous_session_id", "subtype", "name", "tool",
    "stop_reason", "outbound_recipient",
})
_NOTES = frozenset({
    "append_note", "write_directive", "resolve_surface", "write_file", "edit_file", "Write", "Edit", "MultiEdit", "NotebookEdit"})
#: What in a shell command writes into the console, a list of hers, or the mind.
_WRITES = re.compile(r"\bstatus-\w+|\bwaiting-ask\b|\btask\b|inner/|soul/|memory/")
#: …and what of that others may see.
_SHOWS = re.compile(r"\bstatus-\w+|\bwaiting-ask\b|inner/(?!notes|thoughts|surface|tasks|ideas|directive)|soul/")
_REFUSED = (
    "Blocked: this copies something private from the phone call, and others could see it there. "
    "Leave it out. What they should have in "
    "writing goes to them with send_message, in their own Signal chat."
)


def switch(text: str, *, on_the_phone: bool = False) -> Optional[bool]:
    """Is this message "private" (True) or "not private" (False), and nothing else?"""
    text = (text or "").replace("’", "'")
    if _ON.fullmatch(text) or on_the_phone and _ALONE.fullmatch(text):
        return True
    return False if _OFF.fullmatch(text) or on_the_phone and _COMPANY.fullmatch(text) else None


def people(speaking: dict[str, Any]) -> frozenset[str]:
    """Principal ids of those whose text counts. Anything but a list of ids means nobody."""
    calls = (speaking or {}).get("calls")
    listed = calls.get("private") if isinstance(calls, dict) else None
    return frozenset(x for x in listed if isinstance(x, str) and x) if isinstance(listed, (list, tuple)) else frozenset()


class Quiet:
    """An event log that keeps what happened and when, and no words."""

    def __init__(self, events: Any) -> None:
        self._events = events

    def emit(self, event: str, **fields: Any) -> None:
        self._events.emit(event, **{k: self._field(event, k, v) for k, v in fields.items()})

    @staticmethod
    def _field(event: str, key: str, value: Any) -> Any:
        if value is None or isinstance(value, (bool, int, float)) or key in _PLAIN_FIELDS or key == "usage":
            return value
        if event == "system" and key == "data" and isinstance(value, dict):
            return {k: v for k, v in value.items() if k in ("session_id", "model")}
        return "(private)"


class Private:
    def __init__(self, calls: "Calls") -> None:
        self._calls = calls
        self._hers: dict[str, None] = {}       # what she read, wrote and said in private turns
        self._theirs: dict[str, None] = {}     # what was said to her in them
        #: Person → when they last had a private turn, and one of which nothing is noted; channel → when it last went quiet.
        self._was: dict[str, float] = {}
        self._unnoted: dict[str, float] = {}
        self._quiet: dict[tuple[str, str], float] = {}

    # -- the switch ----------------------------------------------------------

    def _who(self, source: str) -> Optional[PrincipalRecord]:
        """The person a direct Signal message is from, if their text counts."""
        from .calls import allowed_people

        speaking = self._calls._speaking
        record = self._calls._book.lookup_by_native("signal", source)
        if record is None or record.id not in people(speaking) or record.acts_on_behalf_of:
            return None
        return next((r for r in allowed_people(speaking, self._calls._book) if r.id == record.id), None)

    def texted(self, env: Any) -> Optional[bool]:
        """Does this message switch private mode on (True) or off (False)? ``None``: it is a
        message like any other. On only if it is exactly that, written by that person: no
        reply to something, no attachment, not what Alice's own account has sent."""
        body = getattr(env, "body", "")
        on = switch(body)
        if on is None and switch(body, on_the_phone=True) is not None and self._calls.talking_to(env.source):
            on = switch(body, on_the_phone=True)
        if (on is None or getattr(env, "group_id", None) is not None or getattr(env, "reaction", None) is not None
                or self._who(env.source) is None):
            return None
        if on and (getattr(env, "plain", False) is not True or getattr(env, "from_self_sync", False)):
            return None
        return on

    async def switch(self, ctx: Any, env: Any, sender_name: str, on: bool) -> None:
        """Tell the console, and them: a reaction if it worked, else a line. No turn of hers."""
        transport, channel = ctx.signal_transport, ChannelRef("signal", env.source, durable=True)
        who, line = self._who(env.source), ""
        got: dict[str, Any] = {}
        for i in range(1 if on else OFF_TRIES):
            if i:
                await asyncio.sleep(OFF_WAIT_S)
            got = await self._calls._ask(op="private", person=who.id if who else "", on=on, at=env.timestamp / 1000)
            if got:
                break
        if got.get("ok") is not True:
            line = _NOT_ON.get(str(got.get("error")), _NOT_ON_ELSE) if on else _NOT_OFF
        log.info("calls: %s texted %s: %s", who.id if who else "?", "on" if on else "off", "done" if not line else
                 got.get("error") or "the console doesn't answer")
        try:
            if line:
                await transport.send(OutboundMessage(destination=channel, text=line))
            else:
                await transport.react(channel, env.timestamp, "👍")
        except Exception:  # noqa: BLE001 — the mode is what it is
            log.exception("calls: couldn't confirm it")
        ctx.turns.append(new_turn(sender_number=env.source, sender_name=sender_name, inbound=env.body, outbound=line or None))

    # -- what mustn't get out ------------------------------------------------

    def keep(self, text: Any, *, theirs: bool = False) -> None:
        """Something of a private turn. In memory only."""
        runs = self._theirs if theirs else self._hers
        runs.update(dict.fromkeys(_runs(str(text or "")[:MAX_TEXT])))
        for old in list(runs)[:max(0, len(runs) - MAX_RUNS)]:
            del runs[old]

    def was(self, person: str, *, unnoted: bool = False) -> None:
        """This person has a private turn now, or she has just been told of one."""
        self._was[person] = time.time()
        if unnoted:
            self._unnoted[person] = time.time()

    def same_call(self, person: str) -> bool:
        """Was the call that this person is on, or has just ended, private at some time?"""
        was = self._was.get(person)
        if was is None:
            return False
        began = [t for t in (_began(p, person) for p in self._calls._folder.glob("talk-*.json")) if t is not None]
        return was >= (max(began) if began else time.time() - LATER_S)

    def went_quiet(self, person: Optional[str], channel: tuple[str, str]) -> bool:
        """This conversation has gone quiet: has the person had a turn since the last time it did of which
        nothing is noted?"""
        before, self._quiet[channel] = self._quiet.get(channel, 0.0), time.time()
        return self._unnoted.get(person or "", 0.0) > before

    async def words(self, **what: Any) -> Optional[dict[str, Any]]:
        """What was said in private: of the message from ``at``, or on ``calls``. The console has it.
        ``None``: it doesn't answer. Without the words: it has none, or none any more."""
        for wait in TRY_S[:WORDS_TRIES]:
            await asyncio.sleep(wait)
            if got := await self._calls._ask(op="words", **what):
                return got
        return None

    def hide(self, person: str, at: str, row_id: str, text: str) -> None:
        """Something of hers for which the chat shows the marker: the console keeps the words."""
        self._calls._soon(self._hide(person=person, at=at, id=row_id, text=text))

    async def _hide(self, **what: str) -> None:
        for wait in TRY_S:
            await asyncio.sleep(wait)
            if await self._calls._ask(op="keep", **what):
                return
        log.warning("calls: the console doesn't answer, so something in the chat stays a marker for good")

    def keep_real(self, real: dict[str, Any]) -> None:
        """…and the words the console has told her."""
        self.keep(real.get("text"), theirs=True)
        for x in real.get("before") or ():
            self.keep(x, theirs=True)
        self.keep(real.get("said"))
        self.keep(real.get("heard"))
        for line in real.get("lines") or ():
            self.keep(line.get("text"), theirs=line.get("by") == "them")

    def runs(self) -> set[str]:
        """What a careful turn may not repeat."""
        return {*self._hers, *self._theirs}

    def clean(self, text: str) -> str:
        return without_private(text, self.runs())

    def refuse(self, tool: str, given: Any, **where: Any) -> str:
        """Why this tool call may not go ahead in a turn that knows something private, or "". ``where``:
        ``cwd`` and ``mind``."""
        copied = set(_runs(shown_text(tool, given, **where)))
        return _REFUSED if (self._hers.keys() - self._theirs.keys()) & copied else ""

    def refuse_copy(self, tool: str, given: Any, *, notes: bool = False, **where: Any) -> str:
        """…in a turn about something else that has the record of a private call in its prompt. There, what
        they said themselves isn't copied either. ``notes``: not into a note as well."""
        text = noted_text(tool, given) if notes else shown_text(tool, given, **where)
        return _REFUSED if self.runs() & set(_runs(text)) else ""


def _began(path: Any, person: str) -> Optional[float]:
    try:
        doc = json.loads(path.read_text())
        return float(doc["began"]) if doc.get("person") == person else None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def noted_text(tool: str, given: Any) -> str:
    """What this tool call would write into a note, a file or the console; "" if it doesn't."""
    if not isinstance(given, dict):
        return ""
    name = tool.rsplit("__", 1)[-1]
    if name in _NOTES:
        return " ".join(str(v) for v in _texts(given))
    return str(given["command"]) if name == "Bash" and _WRITES.search(str(given.get("command"))) else ""


def shown_text(tool: str, given: Any, *, cwd: Optional[str] = None, mind: Any = "") -> str:
    """…and where others may see it: the console, a soul page, any file but those of her memory."""
    name = tool.rsplit("__", 1)[-1]
    if not isinstance(given, dict) or name in ("append_note", "write_directive"):
        return ""
    if name == "Bash":
        return str(given["command"]) if _SHOWS.search(str(given.get("command"))) else ""
    raw = given.get(private_notes.FILES.get(name, ""))
    return "" if raw and private_notes.place(str(raw), cwd, mind) else noted_text(tool, given)


def _texts(given: Any) -> Iterable[str]:
    if isinstance(given, dict):
        for v in given.values():
            yield from _texts(v)
    elif isinstance(given, (list, tuple)):
        for v in given:
            yield from _texts(v)
    elif isinstance(given, str):
        yield given


def real_words(real: dict[str, Any]) -> str:
    """What stands as :data:`SAID` in the message, for her prompt: the call since she last
    heard of it, and what became of the new words already."""
    from status_site import call_quick

    from .call_minutes import _by

    out = call_quick.transcript(real, _by)
    if "heard" in real:
        out += (f'(All that was heard of your last answer: "{str(real["heard"])[-600:]}")\n' if str(real["heard"] or "").strip()
                else "(They spoke before anything of your last answer was heard.)\n")
    if real.get("before"):
        out += "(They said this just before, and you haven't answered it yet:)\n" + "".join(f"{str(x)[:8000]}\n" for x in real["before"])
    if real.get("audio"):
        out += "".join(f"{x}\n" for x in call_quick.audio_note(real["audio"]))
    if real.get("text"):
        out += f'The new message: "{real["text"]}"\n'
    if real.get("answered"):
        out += call_quick.answered(real)
    return out.strip()


def secret_note(ctx: Any, real: dict[str, Any], thread: Optional[str]) -> str:
    """For her, if the console has cut a password or key out of what they said in private. The
    status site says it with every other message, and of this one it has only the marker."""
    if not any(secret_net.MARK in str(x) for x in (real.get("text"), *(real.get("before") or ()))):
        return ""
    owner = goes_by(getattr(ctx, "_personae", None) or placeholder())
    if not thread:
        return secret_net.note(owner)
    who = ctx.address_book.lookup_by_id(thread)
    return secret_net.note(who.display_name if who is not None else thread, owner=owner)


def is_on_the_phone(folder: Any, person: str, longest_s: float) -> bool:
    """Is that person on the line right now (the console's ``talk-<id>.json``)?"""
    for path in folder.glob("talk-*.json"):
        try:
            doc = json.loads(path.read_text())
            if doc.get("person") == person and "ended" not in doc and time.time() - doc["began"] < longest_s:
                return True
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    return False
