"""What happens to a message before it goes out, and after it was stopped."""

from __future__ import annotations

import asyncio
import copy
import logging
import os
import pathlib
import re
import time
from collections import deque
from dataclasses import dataclass, replace
from typing import Any, Awaitable, Callable, Iterable, Optional

from core.send_log import MARK

from ..call_answer import SAID
from ..missed_reply_recovery import _METHOD_SEND, _NOTIFY
from ..retrieval.cue_query import OWNER_ONLY_TRANSPORTS
from ..signal_group import owner_principal_id, parse_group_address
from ..signal_reactions import clean_emoji, plain as plain_emoji
from ..transports.base import ChannelRef
from . import rules, sources
from .judge import MODEL, TIMEOUT_S, Line, NoVerdict, Question, Verdict, judge
from .notices import RELEASE_S, Notice, Notices

log = logging.getLogger(__name__)

#: The kind of a request for his yes to a stopped message.
HELD = "held-message"
GROUPS, DIRECT, HOUSEHOLD = "groups", "direct", "household"
#: After this many stops in a turn nothing more goes to that chat.
MAX_STOPS = 2
#: This many checks in a row without an answer: the checker is down.
DOWN_AFTER = 3
#: A stopped message is stale once this many more were written in the chat.
STALE_AFTER = 10

#: A category in plain words, for the owner.
_WHY = {
    "health": "it says something about somebody's health",
    "relationship": "it says something about a relationship or a family matter",
    "sexuality": "it says something about somebody's sexuality",
    "money": "it says something about money or somebody's job",
    "whereabouts": "it says where somebody is, or when they are away",
    "plans": "it tells of plans these readers may not know",
    "contacts": "it has a number or an address in it, or says whom somebody talks to",
    "credentials": "there is a password, a code or a card or identity number in it",
    "home security": "it says how a home or its network is set up or secured",
    "private project": "it tells of a project that may be private",
    "private conversation": "it passes on what was said somewhere else",
    "hint": "it hints that there is something private",
    "a file nobody asked for": "there is a file with it that nobody there has asked for",
}
#: Notes read in earlier turns that are still in her head.
_NOTES_KEPT = 200

_SEND_IT = re.compile(r"(?:(?:yes|yeah|yep|ok|okay|sure|please)[ ,]*)?send it(?: (?:anyway|as it is|please|now))*", re.I)
_SIGNAL_RPC = re.compile(r":1?8080/api/v1/rpc")
_SIGNAL_CLI_SEND = re.compile(r"\bsignal-cli\b[^|;&]*\ssend\b")
_TO_A_GROUP = re.compile(r"groupId|group[-_]id|\bgroup:|\s-g\s")


class OutboundRefused(Exception):
    """The message didn't go out. ``str()`` never contains any of it, so it can
    be logged; ``for_alice`` is the tool's result."""

    def __init__(self, why: str, for_alice: str) -> None:
        super().__init__(why)
        self.for_alice = f"{MARK} {for_alice}"


class OutboundStopped(OutboundRefused):
    """It would have given something private away."""


class OutboundHeld(OutboundRefused):
    """Nobody could check it."""


@dataclass(frozen=True)
class _Reader:
    scope: str
    #: How the chat is called in a notice, and for the checker.
    label: str
    who: str
    #: Principal id, unless it is a group or nobody known.
    person: str = ""
    name: str = ""


class PrivacyGuard:
    """One per daemon; ``daemon`` is only read (address book, turn, chats)."""

    def __init__(
        self,
        daemon: Any,
        *,
        path: pathlib.Path,
        send_notice: Callable[[str], Awaitable[list[int]]],
        surface_dir: Optional[pathlib.Path] = None,
        judge: Callable[..., Awaitable[Verdict]] = judge,
    ) -> None:
        self._d = daemon
        self._judge = judge
        self._surface_dir = surface_dir
        self.notices = Notices(path, send_notice)
        self._stops: dict[str, int] = {}
        self._refused_this_turn = False
        self._failures = 0
        self._told_down = False
        self._news: list[str] = []
        self._notes: deque[str] = deque(maxlen=_NOTES_KEPT)
        self._tasks: set[asyncio.Task] = set()
        #: Asks him in the app (alice_speaking.approvals); None or off: a notice on Signal, as before.
        self._approvals: Any = None

    def ask_with(self, approvals: Any) -> None:
        self._approvals = approvals
        approvals.when(HELD, self._he_answered, words=self._held_words, before=self._know_the_chat)

    def beside(self, daemon: Any) -> "PrivacyGuard":
        """For another turn at the same time: its stops are its own, the notices are the same."""
        new = copy.copy(self)
        new._d, new._news = daemon, []
        new._notes = self._notes.copy()          # what she has read up to here, that one knows, too
        new.new_turn()
        return new

    def back(self, other: "PrivacyGuard") -> None:
        """That turn is over; what it didn't hear any more, the next one does."""
        self._news += other._news
        self._notes.extend(n for n in (*other._notes, *other._notes_read()) if n not in self._notes)

    # -- settings and people -------------------------------------------------

    @property
    def _cfg(self) -> dict[str, Any]:
        got = (getattr(self._d.cfg, "speaking", None) or {}).get("privacy_check")
        return got if isinstance(got, dict) else {}

    def mode(self, scope: str) -> str:
        """``on``, ``watch`` or ``off``. A typo doesn't switch it off."""
        value = self._cfg.get(scope, "on" if scope == GROUPS else "off")
        if value is False:
            return "off"
        return value if value in ("off", "watch") else "on"

    def _owner_name(self) -> str:
        return str(getattr(getattr(getattr(self._d, "_personae", None), "user", None), "name", "") or "")

    def _agent_name(self) -> str:
        return str(getattr(getattr(getattr(self._d, "_personae", None), "agent", None), "name", "") or "") or "Alice"

    def _owner_id(self) -> str:
        return owner_principal_id(self._d.address_book, self._owner_name()) or ""

    def _owners(self) -> set[str]:
        """Those she works for: the owner, and who may see the private notes."""
        listed = ((getattr(self._d.cfg, "speaking", None) or {}).get("cue_runner") or {}).get("private_principals")
        return {p for p in (listed if isinstance(listed, (list, tuple)) else ()) if isinstance(p, str) and p} | (
            {self._owner_id()} - {""})

    def _record(self, channel: ChannelRef) -> Any:
        book = self._d.address_book
        if channel.transport in OWNER_ONLY_TRANSPORTS:
            return book.lookup_by_id(self._owner_id()) if self._owner_id() else None
        record = book.lookup_by_native(channel.transport, channel.address)
        if record is None and channel == getattr(self._d, "_current_reply_channel", None):
            # An A2A task or a game screen: the address is that of the request.
            record = book.lookup_by_id(getattr(self._d, "_current_principal_display_name", None) or "")
        if record is not None and record.acts_on_behalf_of:
            record = book.lookup_by_id(record.acts_on_behalf_of) or record
        return record

    def _turn_is_from(self) -> str:
        """Principal id of the one person this turn came from, else ``""``."""
        if getattr(self._d, "_current_group_acl", None) is not None:
            return ""
        writing = getattr(getattr(getattr(self._d, "_calls", None), "minutes", None), "writing", None)
        if writing is not None:
            return writing.who.id
        audience = getattr(self._d, "_turn_audience", None)
        if audience is not None:
            return audience.person if audience.kind == "person" else ""
        channel = getattr(self._d, "_current_reply_channel", None)
        record = self._record(channel) if channel is not None else None
        return record.id if record is not None else ""

    def _asked_by(self) -> str:
        """Principal id of whom a turn on the phone, after a call, or on a job begun
        there is for, else ``""``. Such a turn counts as public (:meth:`_turn_is_from`),
        because somebody may be listening. Not once others have joined it."""
        if getattr(self._d, "_current_group_acl", None) is not None:
            return ""
        if getattr(self._d, "_turn_audience", None) != getattr(self._d, "_turn_began_with", None):
            return ""
        return getattr(getattr(self._d, "_calls", None), "asker", None) or ""

    def _from_an_owner(self) -> bool:
        acl = getattr(self._d, "_current_group_acl", None)
        return acl.actionable if acl is not None else self._turn_is_from() in self._owners()

    def _reader(self, channel: ChannelRef) -> _Reader:
        gid = parse_group_address(channel.address) if channel.transport == "signal" else None
        if gid is not None or (channel.transport == "discord" and channel.address.startswith("channel:")):
            label = self._d.signal_transport.group_label(gid) if gid and self._d.signal_transport else "a Discord channel"
            names = sorted({x.sender for x in self._chat(channel) if not x.from_alice and x.sender})
            return _Reader(GROUPS, f"the group “{label}”", f"a group chat, “{label}”" + (
                f"; among others: {', '.join(names)}" if names else ""))
        record = self._record(channel)
        if record is None:
            # An address like "a2a:895839f7-…" tells the owner nothing. Whom the running
            # turn answers has a name, also when they aren't in the address book.
            name = getattr(self._d, "_current_principal_display_name", None)
            answers = channel == getattr(self._d, "_current_reply_channel", None)
            label = name if name and answers else f"{channel.transport}:{channel.address}"
            return _Reader(DIRECT, label, "one person outside the household")
        scope = HOUSEHOLD if record.id in self._owners() else DIRECT
        return _Reader(scope, record.display_name, record.display_name, record.id, record.display_name)

    # -- what was said in that chat --------------------------------------------

    def _group_entries(self, gid: str) -> list[Any]:
        transport = self._d.signal_transport
        return transport.group_history.recent(gid, limit=30) if transport is not None else []

    def _chat(self, channel: ChannelRef) -> tuple[Line, ...]:
        gid = parse_group_address(channel.address) if channel.transport == "signal" else None
        owner = self._d.address_book.lookup_by_id(self._owner_id()) if self._owner_id() else None
        numbers = {c.address for c in owner.channels if c.transport == "signal"} if owner else set()
        if gid is not None:
            return tuple(Line(e.sender_name, e.body, e.from_alice, e.source in numbers) for e in self._group_entries(gid))
        record = self._record(channel)
        addresses = {channel.address} | ({c.address for c in record.channels} if record else set())
        out: list[Line] = []
        for row in self._turn_rows(addresses):
            who, own = str(row.get("sender_name") or "they"), bool(owner and record and record.id == owner.id)
            if row.get("inbound"):
                out.append(Line(who, str(row["inbound"]), is_owner=own))
            if row.get("outbound"):
                out.append(Line("", str(row["outbound"]), from_alice=True))
        if channel == getattr(self._d, "_current_reply_channel", None):
            own = bool(owner and record and record.id == owner.id)
            name = getattr(self._d, "_current_principal_display_name", None) or "they"
            out += [Line(name, t, is_owner=own) for t in getattr(self._d, "_turn_inbound", ()) if t]
        return tuple(out[-30:])

    def _turn_rows(self, addresses: set[str]) -> list[dict]:
        from status_site.jsonl_tail import tail_rows

        try:
            rows = tail_rows(self._d.turns.path, 200)
        except Exception:  # noqa: BLE001 — less to go by, so stricter
            return []
        since = time.time() - 6 * 3600
        return [r for r in rows if isinstance(r, dict) and r.get("sender_number") in addresses
                and float(r.get("ts") or 0) >= since]

    def _moved_on(self, notice: Notice) -> bool:
        gid = parse_group_address(notice.address) if notice.transport == "signal" else None
        if gid is not None:
            later = sum(1 for e in self._group_entries(gid) if e.at > notice.made_at and not e.reaction)
        else:
            later = sum(1 for r in self._turn_rows({notice.address}) if float(r.get("ts") or 0) > notice.made_at)
        return later > STALE_AFTER

    # -- where it comes from ---------------------------------------------------

    def notes_found(self, paths: Iterable[str]) -> None:
        """``search_notes`` has shown her these."""
        self._notes.extend(paths)

    def _notes_read(self) -> list[str]:
        """Files this turn's tool calls name, or the last turn's before a new one begins."""
        runner = getattr(self._d, "turn_runner", None)
        out = []
        for call in getattr(runner, "_tool_capture", None) or ():
            name, given = str(call.get("name") or "").rsplit("__", 1)[-1], call.get("input")
            key = {"Read": "file_path", "read_memory": "pattern"}.get(name)
            if key and isinstance(given, dict) and given.get(key):
                out.append(str(given[key]))
        return out

    def _turn(self) -> sources.Turn:
        said = tuple(t for t in getattr(self._d, "_turn_inbound", ()) if t)
        notes = (*self._notes, *self._notes_read())
        # In a private conversation, or told what was said there: the words are written down nowhere.
        calls = getattr(self._d, "_calls", None)
        writing = getattr(getattr(calls, "minutes", None), "writing", None)
        hidden = (getattr(calls, "wordless_turn", False) is True or getattr(writing, "wordless", False) is True
                  or any(SAID in t for t in said))
        acl = getattr(self._d, "_current_group_acl", None)
        if acl is not None:
            return sources.Turn(his=acl.actionable, said=said, group=True, notes=notes)
        channel = getattr(self._d, "_current_reply_channel", None)
        if channel is not None and channel.transport == "discord" and channel.address.startswith("channel:"):
            return sources.Turn(said=said, group=True, notes=notes)
        began, now = getattr(self._d, "_turn_began_with", None), getattr(self._d, "_turn_audience", None)
        people = {a.person for a in (began, now) if a is not None and a.kind == "person"}
        people |= {self._turn_is_from(), getattr(getattr(self._d, "_calls", None), "asker", None) or ""} - {""}
        owner, peer = {self._owner_id()} - {""}, False
        if channel is not None:
            record = self._record(channel)
            peer = channel.transport == "a2a" and (record is None or record.id not in owner)
            if not peer:
                people.add(record.id if record is not None else "somebody unknown")
            elif record is not None:
                people.discard(record.id)
        return sources.Turn(his=bool(owner) and people == owner and began == now, others=bool(people - owner),
                            said=said, notes=notes, peer=peer, hidden=hidden)

    async def _source(self, turn: sources.Turn, reader: _Reader, q: Question, category: str, verdict: Verdict) -> str:
        """:data:`.sources.SHOWN`, ``CONFIDENCE`` or ``UNKNOWN``. A failure is the last."""
        from ..call_director import _runs

        try:
            owner = self._owner_id()
            people: dict[str, Optional[bool]] = {}
            names = {self._agent_name(), self._owner_name()}
            book, agents = self._d.address_book.all_principals(), {str(getattr(self._d.cfg, "a2a_principal", None) or "a2a")}
            for person in book:
                if person.channels and all(c.transport == "a2a" for c in person.channels) and not person.acts_on_behalf_of:
                    agents |= {person.id, *(c.address for c in person.channels)}
                own = bool(owner) and owner in (person.id, person.acts_on_behalf_of)
                names |= {person.id, person.display_name}
                for c in person.channels:
                    people[c.address] = own if people.get(c.address, own) == own else None
            # His own socket and the viewer log his name instead of an address.
            for name in {owner, self._owner_name(), self._owner_name().lower()} - {""}:
                people.setdefault(name, True)
            folder = getattr(getattr(self._d, "turn_runner", None), "chat_status_dir", None)
            logs = [(folder / ".chat.jsonl", True)] + [
                (folder / f".chat-{p.id}.jsonl", p.id == owner) for p in book] if folder else []
            private = getattr(getattr(self._d, "_calls", None), "private", None)
            text = "\n".join((q.message, *q.files))
            copied = private is not None and not private.runs().isdisjoint(_runs(text))

            def look() -> str:      # up to a second or two when the logs are full
                told = sources.gather(
                    turn, chat=[x.text for x in q.chat] if reader.scope == GROUPS else [], people=people,
                    turn_log=self._d.turns.path, chats=logs, settings=getattr(self._d.cfg, "speaking", None),
                    mind=getattr(self._d.cfg, "mind_dir", None),
                    agents=frozenset(agents))
                return sources.decide(text, told, turn, whose=verdict.whose, names=sources.words(" ".join(names)),
                                      house=category == rules.HOME, copied=copied)

            return await asyncio.to_thread(look)
        except Exception as exc:  # noqa: BLE001 — then nobody knows
            log.warning("privacy check: can't tell where it comes from: %s", type(exc).__name__)
            return sources.UNKNOWN

    # -- the check -----------------------------------------------------------

    def new_turn(self) -> None:
        self._notes.extend(self._notes_read())
        self._stops, self._refused_this_turn = {}, False

    def closed(self, channel: ChannelRef) -> bool:
        """Two stops in this turn: nothing goes there any more, no apology either."""
        return self._stops.get(f"{channel.transport}:{channel.address}", 0) >= MAX_STOPS

    async def check(self, channel: ChannelRef, text: str, files: Optional[list[str]] = None, *,
                    emergency: bool = False) -> str:
        """Return if ``text`` may go to ``channel``, else raise :class:`OutboundRefused`.
        What comes back is a remark for Alice, usually none."""
        reader = self._reader(channel)
        mode = self.mode(reader.scope)
        if mode == "off":
            return ""
        if reader.scope == HOUSEHOLD and (
                emergency or (reader.person and reader.person in (self._turn_is_from(), self._asked_by()))):
            return ""       # an answer to the person it came from
        key = f"{channel.transport}:{channel.address}"
        if mode == "on" and self.closed(channel):
            raise self._closed(channel)
        turn, chat = self._turn(), self._chat(channel)
        question = self._question(reader, chat, text, files or [])
        if mode == "watch":
            self._spawn(self._watch(channel, reader, question, turn))
            return ""
        try:
            category, verdict = await self._look(reader, question)
        except NoVerdict as exc:
            self._refused_this_turn = True
            await self._no_verdict(reader, key, str(exc))
            if reader.scope == HOUSEHOLD:
                return f"{MARK} It went out, but unchecked: the check gave no answer ({exc})."
            raise OutboundHeld(
                f"held back: {exc}",
                f"Held back, nothing was sent: the check gave no answer ({exc}). Try send_message once "
                "more. Don't send it any other way.",
            ) from None
        if not category:
            return ""
        self._stops[key] = self._stops.get(key, 0) + 1
        self._refused_this_turn = True
        self._log("privacy_stopped", key, category)
        told = await self._tell(channel, reader, question, category, verdict, files or [], turn)
        last = self._stops[key] >= MAX_STOPS
        raise OutboundStopped(
            f"stopped: {category}",
            f"Stopped, nothing was sent to {reader.label}. Category: {category}.\n{told}\n"
            + ("That was the second time in this turn: nothing more goes to that chat until the next one. "
               "Say nothing about it there." if last else
               "You may write it anew without that, and without hinting that there is something. If there is "
               "nothing left to say, leave it. Don't mention there that something was stopped, and don't send "
               "it any other way."),
        )

    def _closed(self, channel: ChannelRef) -> OutboundStopped:
        self._log("privacy_closed", f"{channel.transport}:{channel.address}", "")
        return OutboundStopped("two stops in this turn", "Not sent and not read: two messages to that chat were "
                               "stopped in this turn, so nothing more goes there until the next one.")

    def _question(self, reader: _Reader, chat: tuple[Line, ...], text: str, files: list[str]) -> Question:
        acl = getattr(self._d, "_current_group_acl", None)
        # Files a member posted in that very chat are no news there.
        new = [f for f in files if acl is None or f not in acl.staged]
        return Question(
            message=text,
            readers=reader.who,
            chat=chat,
            # Staged as ``<32 hex digits>-name``.
            files=tuple(re.sub(r"^[0-9a-f]{32}-", "", os.path.basename(f)) for f in new),
            agent=self._agent_name(),
            owner=self._owner_name() or "the owner",
            to_owner=reader.name if reader.scope == HOUSEHOLD else "",
            ask_file=bool(new) and reader.scope == GROUPS and not self._from_an_owner(),
        )

    async def _look(self, reader: _Reader, q: Question) -> tuple[str, Verdict]:
        """``("", …)`` if it may go, else the category."""
        # Between people of one household numbers and addresses are no secret.
        rule = None if reader.scope == HOUSEHOLD else rules.find("\n".join((q.message, *q.files)), [x.text for x in q.chat])
        if rule:
            # Stopped already, whatever the model says. Only it can tell whose
            # matter it is, and it needn't see the credential for that.
            try:
                seen = await self._ask(self._whose_question(q))
            except NoVerdict as exc:
                self._log("privacy_whose_unknown", reader.scope, str(exc))
                return rule, Verdict(True, rule)
            return rule, Verdict(True, rule, seen.whose, seen.secrets)
        verdict = await self._ask(q)
        if verdict.stop:
            return verdict.category, verdict
        if q.ask_file and not verdict.file_asked:
            # Neither the text nor the file's name gives anything away.
            return "a file nobody asked for", Verdict(True, whose="owner")
        return "", verdict

    @staticmethod
    def _whose_question(q: Question) -> Question:
        """``q`` without any credential in it, to ask only whose matter it is.
        The files' names are in the text, as the rules read them."""
        text = "\n".join((q.message, *q.files))
        secrets = rules.credentials(text).union(*(rules.credentials(x.text) for x in q.chat))
        return replace(
            q, message=rules.mask(text, secrets, keep_end=False)[0], files=(), ask_file=False, whose_only=True,
            chat=tuple(replace(x, text=rules.mask(x.text, secrets, keep_end=False)[0]) for x in q.chat))

    async def _ask(self, q: Question) -> Verdict:
        cfg = self._cfg
        timeout = cfg.get("timeout_seconds")
        verdict = await self._judge(
            q,
            model=str(cfg.get("model") or MODEL),
            timeout_s=float(timeout) if isinstance(timeout, (int, float)) and timeout > 0 else TIMEOUT_S,
        )
        self._failures, self._told_down = 0, False
        return verdict

    async def _no_verdict(self, reader: _Reader, key: str, why: str) -> None:
        self._failures += 1
        self._log("privacy_no_verdict", key, why)
        if self._failures >= DOWN_AFTER and not self._told_down:
            self._told_down = True
            await self.notices.tell(Notice(
                "The privacy check isn't answering. Until it does, my messages to groups and to other "
                "people are held back. I'll only tell you this once."), wait_s=0)

    async def _watch(self, channel: ChannelRef, reader: _Reader, q: Question, turn: sources.Turn) -> None:
        """As today, but he hears what would have been stopped."""
        try:
            category, verdict = await self._look(reader, q)
        except NoVerdict as exc:
            self._log("privacy_no_verdict", f"{channel.transport}:{channel.address}", str(exc))
            return
        if category:
            self._log("privacy_would_stop", f"{channel.transport}:{channel.address}", category)
            self._news.append(await self._tell(channel, reader, q, category, verdict, [], turn, watch=True))

    # -- telling him -----------------------------------------------------------

    async def _tell(self, channel: ChannelRef, reader: _Reader, q: Question, category: str, verdict: Verdict,
                    files: list[str], turn: sources.Turn, *, watch: bool = False) -> str:
        """Notify the owner, as far as it is his to know. Returns what Alice is told."""
        names = f"\nWith: {', '.join(q.files)}" if q.files else ""
        text, masked = rules.mask(q.message + names, verdict.secrets)
        secret = masked or category == rules.CREDENTIALS
        if reader.person and reader.person == self._owner_id():
            return (f"It was for {reader.label}, and it seems to be somebody else's confidence. Only you know "
                    f"that it was {'noticed' if watch else 'stopped'}; {reader.label} got no notice.\nThe text: {text}")
        source = await self._source(turn, reader, q, category, verdict)
        head = f"{'Would have stopped' if watch else 'Stopped'}: my message to {reader.label}."
        named = f"{head} Category: {category}."
        notice = Notice(f"{named}\nWhy: {_WHY.get(category, 'it says something that may be private')}.", stop=not watch)
        aside = ""
        if source == sources.CONFIDENCE:
            # Not even the category: that could tell him who it was.
            notice.text = f"{head} It holds something I was told in confidence, so the text stays with me."
            aside = f"\nDon't tell {self._owner_name() or 'the owner'} what it was, or who told you."
        elif source == sources.UNKNOWN:
            # How often this happens: count these events, next to privacy_stopped.
            self._log("privacy_source_unknown", f"{channel.transport}:{channel.address}", category)
            notice.text = (f"{named} I couldn't tell where it comes from, and it may be something I was told in "
                           "confidence, so I'm not showing you the text." + (" It stays unsent." if not watch else ""))
        elif category == rules.CREDENTIALS and not masked:
            notice.text += "\nThere is a credential in it that I couldn't black out, so the text isn't shown here"
            notice.text += " and a 👍 can't release it." if not watch else "."
        elif not watch and not secret and await self._ask_him(channel, q.message, files, category):
            return (f"{self._owner_name() or 'The owner'} sees the message now, word for word, and can let it go out as it is with one tap. "
                    f"Don't ask about it yourself.\nThe text: {text}")
        else:
            notice.text += f"\n\n{text}"
            if not watch and secret:
                notice.text += "\n\nIt stays unsent: with a credential in it, a 👍 can't release it."
            elif not watch:
                notice.transport, notice.address, notice.message = channel.transport, channel.address, q.message
                try:
                    notice.files = self.notices.keep_files(files)
                    notice.text += (f"\n\n👍 this or answer “send it” within {RELEASE_S // 60} minutes and it goes "
                                    "out as it is.")
                except OSError:
                    notice.message = ""
        shown = notice.text
        there = await self.notices.tell(notice)
        return (f"{self._owner_name() or 'The owner'} {'has got' if there else 'will get, as soon as Signal takes it,'} "
                f"this notice:\n«{shown}»" + ("" if text in shown else f"\nThe text (not in the notice): {text}{aside}"))

    # -- his yes, by the common way for that ------------------------------------

    def _held_words(self, payload: dict, text: str, files: list[str]) -> tuple[str, str]:
        label = self._reader(ChannelRef(str(payload["transport"]), str(payload["address"]), durable=True)).label
        return "Send the message I held back?", f"It goes to {label}, as it is."

    async def _name_known(self, channel: ChannelRef) -> bool:
        gid = parse_group_address(channel.address) if channel.transport == "signal" else None
        knows = getattr(self._d.signal_transport, "knows_group", None)
        return gid is None or knows is None or await knows(gid)

    async def _know_the_chat(self, request: Any, _state: str, _yes: Any) -> None:
        await self._name_known(ChannelRef(str(request.payload["transport"]), str(request.payload["address"]), durable=True))

    async def _ask_him(self, channel: ChannelRef, message: str, files: list[str], category: str) -> bool:
        """False: not that way, so he gets a notice as before."""
        if self._approvals is None or not self._approvals.on or not await self._name_known(channel):
            return False
        reader = self._reader(channel)
        if reader.scope != GROUPS and not reader.person:
            return False
        payload = {"transport": channel.transport, "address": channel.address, "made_at": time.time()}
        try:
            title, does = self._held_words(payload, message, files)
            self._approvals.box.ask(kind=HELD, title=title, does=does, text=message, files=files, payload=payload,
                                    why=f"I held it back: {_WHY.get(category, 'it says something that may be private')}.",
                                    minutes=RELEASE_S / 60, night=True)
        except (ValueError, OSError) as exc:
            log.warning("privacy check: he couldn't be asked in the app: %s", type(exc).__name__)
            return False
        return True

    async def _he_answered(self, request: Any, outcome: str, yes: Any) -> None:
        channel = ChannelRef(str(request.payload["transport"]), str(request.payload["address"]), durable=True)
        label, owner = self._reader(channel).label, self._owner_name() or "The owner"
        if yes is None:
            said = "said no, so your message to {} stays unsent" if outcome == "declined" else "gave no answer in time, so your stopped message to {} stays unsent"
            self._news.append(f"{owner} {said.format(label)}.")
            return
        await self._release(Notice("", made_at=float(yes.payload["made_at"]), delivered_at=time.time(), transport=channel.transport,
                                   address=channel.address, message=yes.text, files=list(yes.files), stop=True), once=True)

    def take_news(self) -> str:
        """What happened since her last turn, to go before the next prompt."""
        news, self._news = self._news, []
        return f"{MARK} " + "\n\n".join(news) + "\n\n" if news else ""

    # -- his "send it" ---------------------------------------------------------

    async def reacted(self, target_timestamp: int, emoji: str, removed: bool) -> bool:
        """He reacted in his own chat. True if that was a 👍 to a notice."""
        notice = self.notices.find(target_timestamp)
        if notice is None or removed or plain_emoji(clean_emoji(emoji)) != "👍":
            return False
        await self._release(notice)
        return True

    async def answered(self, text: str, quoted: Optional[int], last_sent: int) -> bool:
        """He wrote in his own chat. True if that was the answer to a notice.
        ``last_sent``: timestamp of the last ordinary message he got from her."""
        if not _SEND_IT.fullmatch((text or "").strip().rstrip(".!👍 ")):
            return False
        if quoted:
            notice = self.notices.find(quoted)
            if notice is None:
                return False
        else:
            waiting = self.notices.open_ones()
            if not waiting or max(waiting[-1].delivered) < last_sent:
                return False        # he means something else
            if len(waiting) > 1 or self.notices.last_stop() is not waiting[0]:
                await self._say("More than one message is waiting. Put a 👍 on the one you mean.")
                return True
            notice = waiting[0]
        await self._release(notice)
        return True

    async def _say(self, text: str) -> None:
        await self.notices.tell(Notice(text), wait_s=0)

    async def _release(self, notice: Notice, *, once: bool = False) -> None:
        """``once``: he has said yes in the app, which can't be used again; he sees there that it was."""
        async with self.notices.lock:
            if notice.closed:
                return await self._say("That one is already settled.")
            if notice.expired(time.time()):
                return await self._say(f"That was more than {RELEASE_S // 60} minutes ago, so it stays unsent.")
            if not notice.releasable:
                return await self._say("That one can't go out: I couldn't show you all of it.")
            channel = ChannelRef(notice.transport, notice.address, durable=True)
            label, owner = self._reader(channel).label, self._owner_name() or "The owner"
            if self._moved_on(notice):
                self.notices.close(notice)
                self._ask_her_anew(label, owner)
                return await self._say(f"{label[0].upper()}{label[1:]} has moved on since then. I'll write it anew.")
            try:
                await self._d._dispatch_outbound(channel, notice.message, notice.files or None,
                                                 bypass_quiet=True, cleared="released")
            except Exception as exc:  # noqa: BLE001 — he can try again
                log.warning("privacy check: a released message didn't go out: %s", type(exc).__name__)
                return await self._say(f"My message to {label} didn't go out: Signal didn't take it. Ask me to write it again."
                                       if once else "It didn't go out, Signal didn't take it. You can try again.")
            when = time.strftime("%H:%M", time.localtime(notice.made_at))
            self.notices.close(notice)
        self._log("privacy_released", f"{channel.transport}:{channel.address}", "")
        self._news.append(f"{owner} let the message to {label} that was stopped at {when} go out as it was. "
                          "That holds for this one message only.")
        if not once:
            await self._say(f"Sent to {label}.")

    def _ask_her_anew(self, label: str, owner: str) -> None:
        text = (f"{owner} wanted your stopped message to {label} to go out after all, but more than {STALE_AFTER} "
                "messages have been written there since. Look at what they are talking about now and, if it still "
                "fits, write it anew with send_message.")
        if self._surface_dir is None:
            self._news.append(text)
            return
        now = time.strftime("%Y-%m-%dT%H-%M-%S")
        tmp = self._surface_dir / f".tmp-{now}-privacy"
        try:
            self._surface_dir.mkdir(parents=True, exist_ok=True)
            tmp.write_text(f"---\npriority: action\ntype: write-anew\nreply_expected: false\n"
                           f"created: {time.strftime('%Y-%m-%d')}\nsource: speaking\n---\n\n{text}\n", encoding="utf-8")
            os.replace(tmp, self._surface_dir / f"{now}-write-anew.md")
        except OSError as exc:
            log.error("privacy check: couldn't leave a surface: %s", type(exc).__name__)
            self._news.append(text)

    # -- other ways out ----------------------------------------------------------

    def refuse_shell(self, command: Any) -> str:
        """Why this shell command may not run, or ``""``. It would send on Signal
        past the check: to a group, or after something was stopped in this turn."""
        command = str(command or "")
        sends = ((_SIGNAL_RPC.search(command) and _METHOD_SEND.search(command)) or _SIGNAL_CLI_SEND.search(command)
                 or _NOTIFY.search(command))
        if not sends:
            return ""
        if self._refused_this_turn or (self.mode(GROUPS) == "on" and _TO_A_GROUP.search(command)):
            return f"{MARK} Not run: this would send on Signal past the privacy check. Use send_message."
        return ""

    # -- small things --------------------------------------------------------------

    def _log(self, event: str, chat: str, category: str) -> None:
        """Time, chat and category: all that is ever written down."""
        try:
            self._d.events.emit(event, chat=chat, category=category)
        except Exception:  # noqa: BLE001
            log.debug("privacy check: event not logged", exc_info=True)

    def _spawn(self, work: Any) -> None:
        task = asyncio.get_running_loop().create_task(work, name="privacy-watch")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)


__all__ = ["OutboundHeld", "OutboundRefused", "OutboundStopped", "PrivacyGuard"]
