"""What a turn looks up in the vault: the person's own words.

The lookup used to run on the whole assembled prompt (transport rules,
reply instructions, recent chat), which swamped the message and returned
the same few notes on almost every turn. Now the code that builds a turn
says explicitly what to look up, and ``None`` means "don't look anything
up". Nothing here parses a rendered prompt.

Who gets a lookup
-----------------

The packet can contain private notes, so it is only built when everyone
who will read the reply may see them:

* the owner's own console thread, WebSocket and viewer chat;
* principals whose id (or whose ``acts_on_behalf_of``) is listed in
  ``speaking.cue_runner.private_principals``. Ids only: display names can
  come from the sender.

Group chats, other people, peer agents, and console voice with more than
one person talking and phone calls get no lookup.

The ``search_notes`` tool follows the same decision, turn by turn: no
``CueQuery``, no search. It also refuses a voice nobody enrolled
(``CueQuery.stranger``), because a guest could tell it what to look for.

Of what is found, a note that says whose it is goes only to those who may know it: :mod:`.readers`.
"""

from __future__ import annotations

import datetime
import logging
import pathlib
import time
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional

from ..call_answer import SAID
from .readers import Sight

log = logging.getLogger(__name__)

#: Transports only the owner can reach (their own socket or token), so
#: there is no address-book entry to check.
OWNER_ONLY_TRANSPORTS = frozenset({"ws", "viewer-chat"})
#: Voice modes in which one person talks with Alice alone. In every other one
#: others may be talking or listening. A Signal call (``call``) comes from the
#: person's own phone, but it may be on speaker, and recognising a voice there
#: doesn't tell who else is listening.
ALONE_VOICE_MODES = frozenset({"conversation"})
#: A chat row is written just before its surface, so it is near the end.
_CHAT_TAIL_ROWS = 200
#: Alice's previous reply still explains the new message for this long.
_REPLY_MAX_AGE_S = 3600


@dataclass(frozen=True)
class CueQuery:
    """What to look up for one turn."""

    #: The person's message, or a finished job's subject.
    text: str
    #: Alice's previous reply in the same conversation, if recent. Messages
    #: often only make sense next to it ("yes, restart that one too").
    last_reply: str = ""
    #: The voice matched nobody enrolled, so it may be a guest at the owner's
    #: console. The turn, and any job it starts, can't search the notes.
    stranger: bool = False
    #: Which of the notes may be shown to whoever reads the reply. The daemon puts it in when the turn begins.
    sight: Optional[Sight] = field(default=None, compare=False)


def _tail(path: pathlib.Path) -> list[dict]:
    from status_site.jsonl_tail import tail_rows

    return [r for r in tail_rows(path, _CHAT_TAIL_ROWS) if isinstance(r, dict)]


def _last_direct_reply(ctx: Any, native_id: str) -> str:
    """Alice's latest reply to ``native_id`` from the turn log."""
    try:
        for row in reversed(_tail(ctx.turns.path)):
            if time.time() - float(row.get("ts") or 0) > _REPLY_MAX_AGE_S:
                break
            if row.get("sender_number") == native_id and row.get("outbound"):
                return str(row["outbound"])
    except Exception:  # noqa: BLE001 — the message alone is still a query
        log.debug("cue query: turn log read failed", exc_info=True)
    return ""


def _last_chat_reply(rows: Iterable[dict], message_at: str) -> str:
    """Alice's latest chat reply before ``message_at``."""
    reply: Optional[dict] = None
    for row in rows:
        if row.get("at") == message_at:
            break
        if row.get("from") == "alice" and row.get("kind") != "status":
            reply = row
    if reply is None:
        return ""
    try:
        sent, asked = (
            datetime.datetime.strptime(at, "%Y-%m-%dT%H:%M:%S%z")
            for at in (str(reply.get("at")), message_at)
        )
    except ValueError:
        return ""
    recent = (asked - sent).total_seconds() <= _REPLY_MAX_AGE_S
    text = str(reply.get("text") or "")
    return text if recent and text != SAID else ""


def is_stranger(speaker: Any) -> bool:
    """True for a voice the console couldn't match to anyone enrolled."""
    name = str(speaker or "").strip().lower()
    return name == "unknown" or name.startswith("unconfirmed:")


def owners_only(ctx: Any, transport: str, native_id: str) -> bool:
    """True for the older gateways: one key, so whoever writes there counts as the owner."""
    old = transport in OWNER_ONLY_TRANSPORTS
    people = getattr(ctx.address_book, "people", None)
    if not old or people is None:
        return old
    return people.settle(transport, old, lambda: people.person_of(transport, native_id).is_owner, False)


def may_see_private_notes(ctx: Any, record: Any, way: str = "", address: str = "") -> bool:
    """True when ``record`` (a ``PrincipalRecord``) may be shown the vault. ``way``, ``address``: how they came in."""
    old = _is_listed(ctx, record)
    people = getattr(getattr(ctx, "address_book", None), "people", None)
    if people is None:
        return old

    def new() -> bool:
        who = people.person_of(way, address) if way else people.by_id(getattr(record, "id", ""))
        return people.would(who, "notes.look")

    return people.settle("the notes", old, new, False)


def _is_listed(ctx: Any, record: Any) -> bool:
    if record is None:
        return False
    speaking = getattr(getattr(ctx, "cfg", None), "speaking", None) or {}
    listed = (speaking.get("cue_runner") or {}).get("private_principals")
    if not isinstance(listed, (list, tuple)):
        return False  # a bare string would match parts of names
    allowed = {p for p in listed if isinstance(p, str) and p}
    return record.id in allowed or record.acts_on_behalf_of in allowed


def is_private(ctx: Any, transport: str, native_id: str) -> bool:
    """True when a direct reply to ``native_id`` is read only by people who
    may be shown the vault."""
    return owners_only(ctx, transport, native_id) or may_see_private_notes(
        ctx, ctx.address_book.lookup_by_native(transport, native_id), transport, native_id
    )


def for_message(
    ctx: Any,
    *,
    transport: str,
    native_id: str,
    text: str,
    voice_mode: Optional[str] = None,
) -> Optional[CueQuery]:
    """The lookup query for a direct message, or ``None`` for no lookup.

    ``voice_mode``: a console open-mic turn sent over the CLI socket. Its
    text already has notes about the speakers mixed in, and others may be
    talking, so it gets no lookup.
    """
    text = (text or "").strip()
    if not text or voice_mode:
        return None
    try:
        if not is_private(ctx, transport, native_id):
            return None
    except Exception:  # noqa: BLE001 — a lookup must never break a turn
        log.debug("cue query: principal check failed", exc_info=True)
        return None
    return CueQuery(text, _last_direct_reply(ctx, native_id))


def for_job(
    description: str, *, may_look_up: bool, may_search: bool
) -> Optional[CueQuery]:
    """The lookup query for a finished background job: its short subject,
    not its report. Both permissions come from the turn that started it."""
    text = (description or "").strip()
    if not text or not may_look_up:
        return None
    return CueQuery(text, stranger=not may_search)


def chat_messages(
    status_dir: pathlib.Path, thread: Optional[str], message_at: str
) -> tuple[list[dict], list[dict]]:
    """The end of a console thread's chat log, and what was said to Alice in
    it at ``message_at``."""
    rows = _tail(status_dir / (f".chat-{thread}.jsonl" if thread else ".chat.jsonl"))
    return rows, [
        row
        for row in rows
        if row.get("at") == message_at and row.get("from") != "alice"
    ]


def is_shared_mode(voice_mode: Optional[str]) -> bool:
    """True when others may be there in this voice mode. A mode this version
    doesn't know (a message from another version, or an old record) counts too."""
    return bool(voice_mode) and voice_mode not in ALONE_VOICE_MODES


def others_in_room(messages: Iterable[dict], voice_mode: Optional[str]) -> bool:
    """True when a console message was spoken with other people there."""
    return is_shared_mode(voice_mode) or any(
        row.get("speaker") == "multiple" for row in messages
    )


def may_see_chat(ctx: Any, thread: Optional[str]) -> bool:
    """True when the person whose console thread this is may be shown the
    vault. ``None`` is the owner's own."""
    return thread is None or may_see_private_notes(
        ctx, ctx.address_book.lookup_by_way("console", thread), "console", thread
    )


def for_chat_surface(
    ctx: Any,
    *,
    status_dir: Optional[pathlib.Path],
    message_at: str,
    thread: Optional[str],
    voice_mode: Optional[str] = None,
    said: str = "",
) -> Optional[CueQuery]:
    """The lookup query for a console Chat-tab message. ``said``: its real words, if the chat
    shows only that it was said in private (:mod:`alice_speaking.call_private`).

    Reads the message from the chat-log row it came from (``message_at``),
    not from the rendered surface document. ``message_at`` has one-second
    resolution, so two quick messages are looked up together.
    """
    if status_dir is None or not message_at:
        return None
    try:
        if not may_see_chat(ctx, thread):
            return None
        rows, messages = chat_messages(status_dir, thread, message_at)
        if others_in_room(messages, voice_mode):
            return None
        text = said.strip() or "\n".join(str(row.get("text") or "") for row in messages).strip()
        if not text or text == SAID:
            return None
        return CueQuery(
            text,
            _last_chat_reply(rows, message_at),
            stranger=any(is_stranger(row.get("speaker")) for row in messages),
        )
    except Exception:  # noqa: BLE001
        log.debug("cue query: chat log read failed", exc_info=True)
        return None
