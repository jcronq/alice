"""Whose turn it is, and so whether it runs in a box. By code, from the way they came in and the record of people; nothing here looks
at what a message says.

The owner's turns and those of nobody (her own thoughts, the house) have none: they are :data:`FREE`. Everybody else's have one. Who isn't
known gets one in which nothing is permitted (:data:`NOBODY_KNOWN`), and so does a turn that nobody has said anything about.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field, replace
from typing import Any, Iterable, Optional

from core import people as people_file

from ..other_people import _attached
from ..retrieval import cue_query
from ..signal_group import posted_paths

log = logging.getLogger(__name__)

SETTING = "home_admin_box"
OFF, COMPARE, ON = "off", "compare", "on"


@dataclass(frozen=True)
class Whose:
    """Goes along with everything a turn starts: jobs, reminders, copies of the session. Holds no rights: those are looked up each time."""

    #: Id in the record of people. "" with ``free`` False: nobody knows who.
    person: str = ""
    #: How they came in: ``console``, ``signal``, ``voice``…
    way: str = ""
    #: Id of the agent that speaks for them.
    agent: str = ""
    free: bool = False
    #: Their console thread, if they wrote there.
    thread: str = ""
    #: Only words: no tool at all (a summary of the conversation).
    words_only: bool = False
    #: Files that came with the message, for this turn only: copies go into the box.
    files: tuple[str, ...] = field(default=(), compare=False)

    def same(self, other: Optional["Whose"]) -> bool:
        """May the two be in one turn? The way they came in may differ, and then the less sure one counts."""
        return other is not None and (self.free, self.person, self.agent, self.words_only) == (other.free, other.person, other.agent, other.words_only)


FREE = Whose(free=True)
NOBODY_KNOWN = Whose()
WORDS_ONLY = Whose(words_only=True)


def mode_of(speaking: Any) -> str:
    """What stands there and isn't one of the three counts as ``on``: a typo doesn't open the box."""
    raw = (speaking or {}).get(SETTING)
    if raw is None or raw is False or raw == OFF:
        return OFF
    return COMPARE if raw == COMPARE else ON


def mode(ctx: Any) -> str:
    return mode_of(getattr(getattr(ctx, "cfg", None), "speaking", None))


def kwargs(ctx: Any, make: Any, *args: Any, **kw: Any) -> dict[str, Whose]:
    """For ``ctx._run_turn``: whose the turn is, by one of the functions below. Nothing at all while the box is off."""
    if mode(ctx) == OFF:
        return {}
    if isinstance(make, Whose):
        return {"whose": make}
    try:
        return {"whose": make(ctx, *args, **kw)}
    except Exception:  # noqa: BLE001 — unsure means a box with nothing in it
        log.exception("home box: it couldn't be told whose turn that is")
        return {"whose": NOBODY_KNOWN}


def _who(ctx: Any, who: people_file.Who, thread: str = "") -> Whose:
    if who.is_owner and not who.blocked:
        return FREE
    if not who.known or who.blocked:
        return NOBODY_KNOWN
    return Whose(who.id, who.way, who.agent, thread=thread)


def _record(ctx: Any) -> Optional[people_file.People]:
    """Only when it counts. Else only the owner is known, by the old address book."""
    people = getattr(ctx.address_book, "people", None)
    ok = people is not None and not people.record.broken and (people.mode == people_file.ON or people.mode == people_file.COMPARE and mode(ctx) == COMPARE)
    return people if ok else None


def _owner_by_book(ctx: Any, way: str, address: str) -> bool:
    return ctx.wall.router._is_owner_by_book(way, address)


def for_message(ctx: Any, *, transport: str, native_id: str, voice: bool = False, attachments: Iterable[Any] = ()) -> Whose:
    """Somebody wrote to her. ``voice``: by an open microphone, so it is only likely that it was them."""
    if cue_query.owners_only(ctx, transport, native_id):
        return FREE
    people = _record(ctx)
    if people is None:
        return FREE if _owner_by_book(ctx, transport, native_id) else NOBODY_KNOWN
    got = _who(ctx, people.person_of(transport, native_id))
    if got.free:
        return got
    return replace(got, way="voice" if voice else got.way, files=tuple(sorted(posted_paths(attachments))))


def for_chat(ctx: Any, *, body: str, thread: Optional[str], status_dir: Any = None) -> Whose:
    """A message from the console: whose account it is, and if it was spoken, whose voice. The owner's account and the voice of somebody
    else who is known: theirs. A voice nobody knows, at the owner's own console, counts as the owner's, as everywhere."""
    from ..internal.activity import _front

    front = body.split("\n---", 1)[0]
    mode_, name = _front(front, "voice_mode"), (_front(front, "speaker") or "").removeprefix("probably:")
    spoken = bool(mode_) or _front(front, "input") == "voice"
    people = _record(ctx)
    if people is None:
        return FREE if not thread or _owner_by_book(ctx, "console", thread) else NOBODY_KNOWN
    account = people.person_of("console", thread) if thread else None
    if account is not None and not account.is_owner:
        got = replace(_who(ctx, account, thread or ""), files=_files_of_chat(thread, status_dir))
        return replace(got, way="calls" if mode_ == "call" else "voice") if spoken and got.person else got
    speaker = people.person_of("voice", name) if spoken and name else None
    if speaker is not None and speaker.known and not speaker.is_owner:
        return _who(ctx, speaker)
    return FREE


def _files_of_chat(thread: Optional[str], status_dir: Any) -> tuple[str, ...]:
    """From the log, which the server writes: the message itself could name any file."""
    if not thread or status_dir is None:
        return ()
    return tuple(dict.fromkeys(_attached(cue_query.chat_messages(status_dir, thread, "")[0])))


def for_surface(ctx: Any, body: str) -> Whose:
    """A thought of hers is nobody's. One that brings back what somebody asked an agent for has their words in it, so it is theirs."""
    from ..internal.activity import _front

    asked_by = _front(body.split("\n---", 1)[0], "asked_by") if body.startswith("---\n") else ""
    return for_person(ctx, asked_by, "voice") if asked_by else FREE


def for_person(ctx: Any, person: str, way: str) -> Whose:
    """Somebody code knows by their id: whose conversation, whose reminder."""
    people = _record(ctx)
    if people is None:
        owner = getattr(getattr(ctx, "_calls", None), "owner_id", None)
        return FREE if owner and person == owner else NOBODY_KNOWN
    who = people.again(person, way)
    return _who(ctx, people.by_id(person, way) if not who.known else who)


def for_job(ctx: Any, event: Any) -> Whose:
    """The turn with a job's result: whose the job was. One from before this was switched on says only for whom it was."""
    told = getattr(event, "whose", None)
    if isinstance(told, Whose):
        return told
    asked_by = getattr(event, "asked_by", None)
    if asked_by is None:
        return NOBODY_KNOWN
    return for_person(ctx, asked_by, "voice") if asked_by else FREE


def for_flush(ctx: Any, event: Any) -> Whose:
    """A conversation has gone quiet. The address may be a group's or a thread's, so it goes by who has spoken in it."""
    spoke = ctx.noted.spoke((event.transport, event.address))
    if not spoke:
        return for_message(ctx, transport=event.transport, native_id=event.address)
    return together(for_person(ctx, p, event.transport) for p in spoke)


def for_event(ctx: Any, event: Any) -> Whose:
    """Whose message this is that wants to join a running turn."""
    try:
        if (request := getattr(event, "request", None)) is not None:          # from a group, over the wall
            return for_person(ctx, request.asked_by, request.way)
        envelope = getattr(event, "envelope", None)
        if envelope is not None:
            return for_message(ctx, transport="signal", native_id=envelope.source, attachments=getattr(envelope, "attachments", None) or ())
        principal = getattr(getattr(event, "message", None), "principal", None)
        if principal is None:
            return NOBODY_KNOWN
        return for_message(ctx, transport=principal.transport, native_id=principal.native_id,
                           voice=bool(event.message.metadata.get("voice_mode")))
    except Exception:  # noqa: BLE001
        log.exception("home box: it couldn't be told whose message that is")
        return NOBODY_KNOWN


def together(whose: Iterable[Whose]) -> Whose:
    """One turn about several things: theirs if all are of one person, else nobody's in a box. Never the widest of them."""
    all_ = list(whose)
    return all_[0] if all_ and all(all_[0].same(w) for w in all_) else NOBODY_KNOWN


def to_json(whose: Optional[Whose]) -> Optional[dict[str, Any]]:
    return {k: v for k, v in asdict(whose).items() if k != "files"} if whose is not None else None


def from_json(doc: Any) -> Optional[Whose]:
    return Whose(**doc) if isinstance(doc, dict) else None


__all__ = ["COMPARE", "FREE", "NOBODY_KNOWN", "OFF", "ON", "WORDS_ONLY", "Whose", "for_chat", "for_event", "for_flush", "for_job", "for_message", "for_person",
           "for_surface", "from_json", "kwargs", "mode", "mode_of", "to_json", "together"]
