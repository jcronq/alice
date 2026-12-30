"""Whose the notes of a turn are (:mod:`core.note_fields`), told by the turn and never by the model.

Each handler says before its turn who is there (:func:`expect`). ``append_note`` asks
:func:`now`. A job keeps what its turn had and hands it to the turn that brings its result.

A turn nobody said anything about counts as somebody unknown, never as the owner.
"""

from __future__ import annotations

import logging
import pathlib
from dataclasses import replace
from typing import Any, Callable, Iterable, Optional

from core.note_fields import BY_SYSTEM as BY_SYSTEM
from core.note_fields import HEARD, NOBODY_KNOWS, UNKNOWN, NoteFields, chosen, stamped, widens

from .internal.activity import _COZYHEM_MESSAGE, _front
from .retrieval.cue_query import OWNER_ONLY_TRANSPORTS
from .signal_group import owner_principal_id

log = logging.getLogger(__name__)

#: The channel a conversation is on, as the idle watcher knows it.
Channel = tuple[str, str]
#: Voice ID couldn't tell whose voice it was.
_NO_NAME = ("unknown", "short", "multiple")
_WRITES = {"Write": "file_path", "mcp__alice__write_file": "path"}
_EDITS = {"Edit": "file_path", "mcp__alice__edit_file": "path"}


class NoteOwners:
    def __init__(self) -> None:
        self._expected: Optional[tuple[str, NoteFields, Optional[Channel], bool]] = None
        self._now: Optional[NoteFields] = None
        self._channel: Optional[Channel] = None
        #: The turn is told of something private, so it may note nothing (:mod:`.private_notes`).
        self.private = False
        #: Who has spoken on a channel since its last flush.
        self._spoke: dict[Channel, NoteFields] = {}

    def beside(self) -> NoteOwners:
        """For a copy of her session: turns of its own, on the same channels."""
        other = NoteOwners()
        other._spoke = self._spoke
        return other

    def expect(self, turn_id: str, fields: NoteFields, channel: Optional[Channel] = None, private: bool = False) -> None:
        self._expected = (turn_id, fields, channel, private)

    def begin(self, turn_id: str) -> None:
        expected, self._expected = self._expected, None
        if expected is None or expected[0] != turn_id:
            self._now, self._channel, self.private = NOBODY_KNOWS, None, False
            return
        _, self._now, self._channel, self.private = expected
        self._remember(self._now)

    def end(self) -> None:
        self._now = self._channel = None
        self.private = False

    def now(self) -> NoteFields:
        return self._now or NOBODY_KNOWS

    def joins(self, fields: NoteFields) -> None:
        """Somebody's message has come into the running turn."""
        if self._now is not None:
            self._now = together(self._now, fields)
            self._remember(fields)

    def _remember(self, fields: NoteFields) -> None:
        if self._channel is not None:
            self._spoke[self._channel] = self._spoke.get(self._channel, NoteFields()).plus(fields)

    def flushed(self, channel: Channel) -> NoteFields:
        return self._spoke.pop(channel, NOBODY_KNOWS)


# -- who it is ------------------------------------------------------------------


def _owner_id(ctx: Any) -> str:
    user = getattr(getattr(ctx, "_personae", None), "user", None)
    return owner_principal_id(ctx.address_book, getattr(user, "name", "")) or UNKNOWN


def together(a: NoteFields, b: NoteFields) -> NoteFields:
    """In one turn. That is heard in one way: the one with the most company."""
    both = a.plus(b)
    return replace(both, heard=(max(both.heard, key=HEARD.index),))


def of_person(person: str, heard: str, group: str = "") -> NoteFields:
    return NoteFields((person,), (heard,), (group,) if group else ())


def of_message(ctx: Any, transport: str, native_id: str, *, heard: str = "alone", group: str = "") -> NoteFields:
    """Somebody wrote to her."""
    if transport in OWNER_ONLY_TRANSPORTS:
        person = _owner_id(ctx)
    else:
        book = ctx.address_book
        record = book.lookup_by_native(transport, native_id)
        if record is None and transport == "a2a":       # there the native id is the principal's
            record = book.lookup_by_id(native_id)
        person = record.id if record is not None else UNKNOWN
        if record is not None and record.acts_on_behalf_of and transport == "cli":
            # On this machine an agent types for the owner. Anywhere else it is somebody's agent.
            meant = book.lookup_by_id(record.acts_on_behalf_of)
            person = meant.id if meant is not None else UNKNOWN
    return of_person(person, "group" if group else heard, group)


def of_cli(ctx: Any, msg: Any) -> NoteFields:
    """The socket. What was spoken there comes without a sure name (it stands in the text)."""
    if msg.metadata.get("voice_mode") or "(Speaker" in msg.text:
        return of_person(UNKNOWN, "voice")
    return of_message(ctx, "cli", msg.principal.native_id)


def of_chat(ctx: Any, body: str, thread: Optional[str], *, alone: bool = False) -> NoteFields:
    """A message from the console: typed, spoken there, or on a call. ``alone``: the console says
    that nobody else is on the phone."""
    front = body.split("\n---", 1)[0]
    record = ctx.address_book.lookup_by_id(thread) if thread else None
    person = (record.id if record is not None else UNKNOWN) if thread else _owner_id(ctx)
    mode, voice = _front(front, "voice_mode"), _front(front, "speaker")
    if not mode and _front(front, "input") != "voice":
        # Anyone at home can type in CozyHem.
        said = body.partition("new message:")[2].partition("\nAttachments")[0]
        return of_person(UNKNOWN if _COZYHEM_MESSAGE.search(said) else person, "alone")
    if voice and not (alone and voice == "short"):
        name = voice.removeprefix("probably:")
        speaker = None if name in _NO_NAME or ":" in name else ctx.address_book.lookup_by_id(name)
        person = speaker.id if speaker is not None else UNKNOWN
    return of_person(person, "call" if mode == "call" else "voice")


def of_flush(ctx: Any, event: Any) -> NoteFields:
    """A conversation has gone quiet: everybody who spoke in it."""
    return ctx.noted.flushed((event.transport, event.address))


def _of_joined(ctx: Any, event: Any, alone: bool) -> NoteFields:
    from .internal.chat_inject import ChatInject
    from .internal.surfaces import SurfaceEvent

    if isinstance(event, SurfaceEvent):                 # said on a call that is going on
        front = (body := event.path.read_text()).split("\n---", 1)[0]
        return of_chat(ctx, body, _front(front, "chat_thread") or None, alone=alone)
    if isinstance(event, ChatInject):
        return of_chat(ctx, event.surface.read_text(), None)
    envelope = getattr(event, "envelope", None)
    if envelope is not None:
        return of_message(ctx, "signal", envelope.source, group=getattr(envelope, "group_id", None) or "")
    msg = event.message
    if msg.principal.transport == "cli":
        return of_cli(ctx, msg)
    return of_message(ctx, msg.principal.transport, msg.principal.native_id)


# -- telling, and asking ----------------------------------------------------------


def _safely(make: Callable[..., NoteFields], *args: Any, **kw: Any) -> NoteFields:
    try:
        return make(*args, **kw)
    except Exception:  # noqa: BLE001 — a note without a name is better than no turn
        log.exception("couldn't tell whose notes these are")
        return NOBODY_KNOWS


def expect(ctx: Any, turn_id: str, who: Any, *args: Any, channel: Optional[Channel] = None, private: bool = False,
           **kw: Any) -> None:
    """Whose the notes of the coming turn are: the fields, or a function above and its arguments.
    ``private``: it is told of something private."""
    owners = getattr(ctx, "noted", None)
    if owners is not None:
        owners.expect(turn_id, who if isinstance(who, NoteFields) else _safely(who, ctx, *args, **kw), channel, private)


def now(ctx: Any) -> NoteFields:
    owners = getattr(ctx, "noted", None)
    return owners.now() if owners is not None else NOBODY_KNOWS


def joined(ctx: Any, events: Iterable[Any], *, alone: bool = False) -> None:
    """These messages have reached the model in the middle of a turn. ``alone``: as in :func:`of_chat`."""
    from .internal.chat_inject import ChatInject, is_private

    owners = getattr(ctx, "noted", None)
    if owners is not None:
        for event in events:
            owners.joins(_safely(_of_joined, ctx, event, alone))
            if isinstance(event, ChatInject) and is_private(event.surface):
                owners.private = True


def refuse_widening(ctx: Any, tool: str, given: Any, cwd: Optional[str] = None) -> str:
    """Why this file edit may not go ahead: it would move a note further out (:func:`widens`). "" if
    it may. It catches a slip; a shell command gets past it."""
    key = {**_WRITES, **_EDITS}.get(tool)
    raw = given.get(key) if key and isinstance(given, dict) else None
    if not raw or not str(raw).endswith(".md"):
        return ""
    try:
        path = pathlib.Path(cwd or "", str(raw)).expanduser().resolve()
        mind = pathlib.Path(ctx.cfg.mind_dir).resolve()
        if not any(path.is_relative_to(mind / d) for d in ("cortex-memory", "inner/notes")) or not path.is_file():
            return ""
        before = path.read_text(encoding="utf-8")
        if tool in _WRITES:
            after = str(given.get("content") or "")
        else:
            after = before.replace(str(given.get("old_string") or ""), str(given.get("new_string") or ""),
                                   -1 if given.get("replace_all") else 1)
        why = widens(before, after)
    except (OSError, ValueError):
        return ""
    return f"Blocked: {why}. Only whoever told it may do that. Keep the lines `of`, `ring` and `between_us` as they are." if why else ""


def stamp_written(ctx: Any, hook_input: dict[str, Any], fields: Optional[NoteFields] = None) -> None:
    """She, or a job of hers, has written a note as a file: it gets the fields too. What it says itself
    counts only for the ring. ``fields``: the job's."""
    key = _WRITES.get(hook_input.get("tool_name") or "")
    raw = (hook_input.get("tool_input") or {}).get(key) if key else None
    if not raw:
        return
    try:
        path = pathlib.Path(hook_input.get("cwd") or "", str(raw)).expanduser().resolve()
        inbox = (pathlib.Path(ctx.cfg.mind_dir) / "inner" / "notes").resolve()
        if path.parent == inbox and path.suffix == ".md" and path.is_file():
            text = path.read_text(encoding="utf-8")
            path.write_text(stamped(text, (fields or now(ctx)).told(*chosen(text))), encoding="utf-8")
    except (OSError, ValueError):
        log.warning("a note written as a file stays without a name", exc_info=True)
