"""Soul pages: who the agent is, and how she is with whoever she talks to.

Three kinds of page in the mind, all optional::

    soul/core.md                    the same everywhere
    soul/people/<principal id>.md   alone with that person
    soul/public.md                  in company, and with everyone else

Off unless ``speaking.soul_pages`` is ``true``. Read on every turn, so an
edit counts from the next one.

Where they go
-------------

Speaking has one long session for all channels. The system prompt comes
before the whole conversation in the prompt cache, so changing it when the
audience changes would write the whole context again. Therefore:

* ``core.md`` is part of the system prompt, which stays the same;
* the audience's page goes into the turn's prompt, only when it isn't the
  one already in force (:class:`SoulPrompter`). It says that it replaces the
  one before. When no page applies, one line puts the last one away.

An earlier page therefore stays readable further up in the conversation.
This decides how she behaves, it doesn't keep anything secret: nothing
private belongs in a page.

Who writes them
---------------

She does, as she notices how things land. The system prompt says how
(``prompts/templates/speaking/soul_pages.md.j2``), and each turn's block names
the audience and its file, also when that file doesn't exist yet. Keeping what
she learned from one person off everybody else's pages is up to her; code can't
tell where a sentence came from. :func:`refuse_edit` only stops file edits to
pages that aren't the audience's own, except when she is alone with the owner
or nobody is there.

Who is listening
----------------

The chat comes first: a group, a server channel or a room with several voices
is :data:`PUBLIC`, whoever wrote the message and however much everyone there
is trusted. Only a chat with one person goes by who that is, and anyone with a
page gets it there. Someone without a page gets core only if they are trusted
(they may see private notes, :mod:`.retrieval.cue_query`), else the public
page. When in doubt it is :data:`PUBLIC`.
"""

from __future__ import annotations

import hashlib
import logging
import os
import pathlib
import re
from dataclasses import dataclass
from typing import Any, Iterable, Optional

from prompts import load as load_prompt

from .retrieval import cue_query
from .signal_group import owner_principal_id, parse_group_address

log = logging.getLogger(__name__)

SOUL_DIR = "soul"
#: One page. Longer ones are cut at a paragraph.
MAX_PAGE_BYTES = 2500

_SAFE_ID = re.compile(r"[^\W_][\w.-]*")
#: The tools that write one file, and where they take its path from.
_FILE_EDITS = {
    "Write": "file_path",
    "Edit": "file_path",
    "mcp__alice__write_file": "path",
    "mcp__alice__edit_file": "path",
}
#: A 👍/👎/🤔 on the Chat tab (``status_site.server._reaction_key``): tapped by
#: the owner, with no row of its own in the chat log.
_REACTION_AT = re.compile(r"\S+#reacted-\S+")


# ---------------------------------------------------------------------------
# Audience


@dataclass(frozen=True)
class Audience:
    """Who will read or hear a turn's reply."""

    kind: str
    #: Principal id, for ``kind == "person"``: alone with them.
    person: str = ""
    #: Core only, not the public page, while that person has no page.
    trusted: bool = False


#: Several people, somebody who isn't trusted, or nobody knows who.
PUBLIC = Audience("public")
#: The turn has no reader yet (her own thoughts, a flush).
NOBODY = Audience("nobody")


def enabled(cfg: Any) -> bool:
    speaking = getattr(cfg, "speaking", None) or {}
    return speaking.get("soul_pages") is True


def _owner(ctx: Any) -> Any:
    user = getattr(getattr(ctx, "_personae", None), "user", None)
    book = ctx.address_book
    owner_id = owner_principal_id(book, getattr(user, "name", ""))
    return book.lookup_by_id(owner_id) if owner_id else None


def for_message(
    ctx: Any, *, transport: str, native_id: str, voice_mode: Optional[str] = None
) -> Audience:
    """The audience of the reply to a direct message."""
    try:
        if voice_mode:
            return PUBLIC  # others may be talking
        trusted = cue_query.is_private(ctx, transport, native_id)
        if transport in cue_query.OWNER_ONLY_TRANSPORTS:
            person = _owner(ctx)
        else:
            person = ctx.address_book.lookup_by_native(transport, native_id)
            if person is not None and person.acts_on_behalf_of:
                # On this machine an agent types for the owner. Anywhere else
                # it is somebody's agent, not that person.
                if transport != "cli":
                    return PUBLIC
                person = ctx.address_book.lookup_by_id(person.acts_on_behalf_of)
        return Audience("person", person.id, trusted) if person is not None else PUBLIC
    except Exception:  # noqa: BLE001 — unsure means others may be there
        log.debug("soul: audience check failed", exc_info=True)
        return PUBLIC


def for_chat_surface(
    ctx: Any,
    *,
    status_dir: Optional[pathlib.Path],
    message_at: str,
    thread: Optional[str],
    voice_mode: Optional[str] = None,
) -> Audience:
    """The audience of the reply to a console Chat-tab message."""
    try:
        person = ctx.address_book.lookup_by_id(thread) if thread else _owner(ctx)
        if person is None:
            return PUBLIC
        messages: list[dict] = []
        if not _REACTION_AT.fullmatch(message_at or ""):
            if status_dir is None:
                return PUBLIC
            _rows, messages = cue_query.chat_messages(status_dir, thread, message_at)
            if not messages:
                return PUBLIC
        if cue_query.others_in_room(messages, voice_mode):
            return PUBLIC
        if not all(_may_be(person, row.get("speaker")) for row in messages):
            return PUBLIC
        return Audience("person", person.id, cue_query.may_see_chat(ctx, thread))
    except Exception:  # noqa: BLE001
        log.debug("soul: chat audience check failed", exc_info=True)
        return PUBLIC


def for_owner(ctx: Any) -> Audience:
    """The audience of something only the owner reads, such as an answer on a page."""
    try:
        person = _owner(ctx)
        return Audience("person", person.id, cue_query.may_see_chat(ctx, None)) if person is not None else PUBLIC
    except Exception:  # noqa: BLE001
        log.debug("soul: couldn't tell who reads the page", exc_info=True)
        return PUBLIC


def _may_be(person: Any, speaker: Any) -> bool:
    """False when voice ID heard someone other than ``person``. Typed text, a
    clip too short to tell and "probably them" count as the console's owner."""
    name = str(speaker or "").strip().lower().removeprefix("probably:")
    return name in ("", "short", person.id.lower(), person.display_name.lower())


def for_job(event: Any) -> Audience:
    """The audience of a finished background job: that of the turn that
    started it, which is where the answer goes."""
    channel = event.channel
    if channel is None:
        return event.audience or NOBODY
    if channel.transport == "signal" and parse_group_address(channel.address):
        return PUBLIC
    return event.audience or PUBLIC


def for_joined(ctx: Any, event: Any) -> Audience:
    """The audience of a message that joins a running turn."""
    from .internal import chat_inject

    try:
        if isinstance(event, chat_inject.ChatInject):
            if chat_inject.others_may_hear(event):
                return PUBLIC
            return for_chat_surface(
                ctx,
                status_dir=ctx.turn_runner.chat_status_dir,
                message_at=event.message_at,
                thread=None,
            )
        envelope = getattr(event, "envelope", None)
        if envelope is not None:
            if getattr(envelope, "group_id", None) is not None:
                return PUBLIC
            return for_message(ctx, transport="signal", native_id=envelope.source)
        message = event.message
        return for_message(
            ctx,
            transport=message.principal.transport,
            native_id=message.principal.native_id,
            voice_mode=message.metadata.get("voice_mode"),
        )
    except Exception:  # noqa: BLE001
        log.debug("soul: joined message check failed", exc_info=True)
        return PUBLIC


# ---------------------------------------------------------------------------
# Pages


@dataclass(frozen=True)
class Page:
    #: Who is there, and which file is theirs.
    label: str
    #: "" when there is nothing to follow on top of ``core``.
    text: str

    @property
    def key(self) -> str:
        return hashlib.sha256(f"{self.label}\n{self.text}".encode()).hexdigest()


def _own_file(audience: Audience) -> str:
    """The audience's own page, relative to :data:`SOUL_DIR`. "" for none."""
    if audience.kind == "public":
        return "public.md"
    if audience.kind == "person" and _SAFE_ID.fullmatch(audience.person):
        return f"people/{audience.person}.md"
    return ""


def _cut(text: str) -> str:
    """``text`` cut to :data:`MAX_PAGE_BYTES` after a whole paragraph; a first
    paragraph that is too long by itself is cut after a word."""
    head = text.encode()[:MAX_PAGE_BYTES].decode(errors="ignore")
    for gap in (r"\n[ \t]*\n", r"\s"):
        ends = [m.start() for m in re.finditer(gap, head)]
        if ends:
            return head[: ends[-1]].rstrip()
    return head


class SoulPages:
    """Reads the pages. A missing or unreadable one is no page."""

    def __init__(self, mind_dir: pathlib.Path) -> None:
        self._dir = pathlib.Path(mind_dir) / SOUL_DIR
        self._warned: dict[pathlib.Path, str] = {}

    @property
    def folder(self) -> pathlib.Path:
        return self._dir

    def exist(self) -> bool:
        return self._dir.is_dir()

    def _read(self, path: pathlib.Path) -> str:
        try:
            text = path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return ""
        except (OSError, UnicodeDecodeError) as exc:
            self._warn(path, type(exc).__name__, "unreadable, left out")
            return ""
        size = len(text.encode())
        if size <= MAX_PAGE_BYTES:
            self._warned.pop(path, None)
            return text
        self._warn(
            path, text, f"{size} bytes, over the limit of {MAX_PAGE_BYTES}; cut short"
        )
        return _cut(text)

    def _warn(self, path: pathlib.Path, state: str, what: str) -> None:
        """Once per version of the file, not on every turn."""
        if self._warned.get(path) != state:
            self._warned[path] = state
            log.warning("soul page %s: %s", path, what)

    def core(self) -> str:
        return self._read(self._dir / "core.md")

    def page_for(self, audience: Audience) -> Optional[Page]:
        """What goes on top of ``core``, or ``None`` when nobody is there.

        Someone without a page still gets a label, so that she knows whose
        page to start.
        """
        if audience.kind not in ("person", "public"):
            return None
        alone = audience.kind == "person"
        who = f"alone with {audience.person}" if alone else "in company"
        own = _own_file(audience)
        text = self._read(self._dir / own) if own else ""
        if text:
            return Page(f"{who}, {own}", text)
        if alone and not audience.trusted:
            text = self._read(self._dir / "public.md")
        return Page(f"{who}, {own} not written yet" if own else who, text)


def page_block(page: Page) -> str:
    if not page.text:
        return f"[SOUL PAGE: {page.label}] {_NO_PAGE}"
    return (
        f"[SOUL PAGE: {page.label}]\n"
        "How you are with whoever reads or hears you now. It replaces every "
        "earlier soul page in this conversation: stop following those, and "
        "don't mention them.\n\n"
        f"{page.text}\n"
        "[END SOUL PAGE]"
    )


_NO_PAGE = (
    "No soul page applies now. Stop following any earlier "
    "one in this conversation, and don't mention it."
)
PUT_AWAY = f"[SOUL PAGE: none] {_NO_PAGE}"


class SoulPrompter:
    """What each turn's prompts need, given what the session already has."""

    def __init__(self, cfg: Any, mind_dir: pathlib.Path) -> None:
        self._cfg = cfg
        self._pages = SoulPages(mind_dir)
        #: ``(session id, page key)`` in force; the key is "" for no page.
        #: ``None``: not known, e.g. after a restart or a failed turn.
        self._in_force: Optional[tuple[Optional[str], str]] = None
        self._next_key: Optional[str] = None

    @property
    def enabled(self) -> bool:
        return enabled(self._cfg)

    def system_prompt(self, persona: Optional[str]) -> Optional[str]:
        """The persona fragment, then ``core.md``, then how she keeps up the
        pages. Constant until ``core.md`` changes: the whole conversation is
        cached behind it."""
        if not self.enabled:
            return persona
        core = self._pages.core()
        upkeep = load_prompt(
            "speaking.soul_pages",
            folder=str(self._pages.folder),
            has_core=bool(core),
            max_bytes=MAX_PAGE_BYTES,
        )
        parts = ((persona or "").rstrip(), core, upkeep.strip())
        return "\n\n".join(part for part in parts if part)

    def begin(
        self, audience: Optional[Audience], *, session_id: Optional[str], silent: bool
    ) -> str:
        """The block to put before this turn's prompt, or "".

        ``audience=None``: whoever built the turn didn't say. A silent turn
        (compaction) then stays as it is; any other counts as public.
        """
        self._next_key = None
        if not self.enabled:
            self._in_force = None
            return ""
        if audience is None:
            if silent:
                return ""
            audience = PUBLIC
        page = self._pages.page_for(audience)
        key = page.key if page else ""
        in_force: Optional[str] = None
        if session_id is None:
            in_force = ""  # a new session, or just compacted: nothing in it
        elif self._in_force is not None and self._in_force[0] == session_id:
            in_force = self._in_force[1]
        self._next_key = key
        if key == in_force:
            return ""
        self._in_force = None  # until the turn is known to have gone through
        if page is not None:
            return page_block(page)
        # Not known, and there are no pages here: nothing to put away.
        return PUT_AWAY if in_force or self._pages.exist() else ""

    def done(self, *, session_id: Optional[str], ok: bool) -> None:
        """The turn is over. ``ok``: its prompt is in the session now."""
        if self._next_key is not None and ok:
            self._in_force = (session_id, self._next_key)
        self._next_key = None

    def copy(self) -> "SoulPrompter":
        """For a copy of the session, made at the end of its last turn."""
        new = SoulPrompter(self._cfg, self._pages.folder.parent)
        new._in_force = self._in_force
        return new

    def forget(self) -> None:
        """The running turn changed what is in force (someone joined it, or
        the harness compacted the session): say it again next turn."""
        self._in_force = self._next_key = None

    def others_joined(self) -> str:
        """The block that goes before a message which brings other people
        into a turn that began alone with one person."""
        if not self.enabled:
            return ""
        self.forget()
        page = self._pages.page_for(PUBLIC)
        return page_block(page) if page else ""


def kwargs(ctx: Any, audience_of: Any, *args: Any, **kw: Any) -> dict:
    """``{"audience": ...}`` for ``ctx._run_turn`` when soul pages are on,
    else ``{}`` (unchanged call). ``audience_of``: one of the functions above,
    called with ``args``, or an :class:`Audience`."""
    if not enabled(getattr(ctx, "cfg", None)):
        return {}
    if isinstance(audience_of, Audience):
        return {"audience": audience_of}
    return {"audience": audience_of(*args, **kw)}


def brings_others(ctx: Any, began: Optional[Audience], events: Iterable[Any]) -> bool:
    """True when one of ``events``, joining a turn that began alone with one
    person, isn't from that person alone."""
    if began is None or began.kind != "person":
        return False
    return any(for_joined(ctx, event) != began for event in events)


def refuse_edit(
    ctx: Any, tool_name: str, tool_input: Any, cwd: Optional[str] = None
) -> str:
    """Why this file edit may not go ahead, or "".

    Whoever is there can only have an effect on their own page. Alone with the
    owner, or with nobody there, she may edit any. This catches a slip or a
    stranger's request, not intent: a shell command gets past it.
    """
    audience = getattr(ctx, "_turn_audience", None)
    key = _FILE_EDITS.get(tool_name)
    if key is None or audience is None or audience.kind == "nobody":
        return ""
    raw = tool_input.get(key) if isinstance(tool_input, dict) else None
    if not isinstance(raw, str) or not raw or not enabled(ctx.cfg):
        return ""
    folder = os.path.realpath(ctx.cfg.mind_dir / SOUL_DIR)
    path = os.path.realpath(os.path.join(cwd or "", os.path.expanduser(raw)))
    if not path.startswith(folder + os.sep):
        return ""
    calls = getattr(ctx, "_calls", None)
    if calls is not None and calls.wordless_turn is True:
        return "Blocked: no soul page can be changed in a private conversation."
    own = _own_file(audience)
    if own and path == os.path.realpath(os.path.join(folder, own)):
        return ""
    if audience.kind == "person":
        owner = _owner(ctx)
        if owner is not None and owner.id == audience.person:
            return ""
    name = getattr(getattr(getattr(ctx, "_personae", None), "user", None), "name", "")
    mine = f"only {own} can be changed" if own else "no soul page can be changed"
    return (
        f"Blocked: in this turn {mine}. Other soul pages can be changed when "
        f"you are alone with {name or 'the person you work for'}, or in a turn of your own. Only put "
        "it on this page instead if it belongs there."
    )
