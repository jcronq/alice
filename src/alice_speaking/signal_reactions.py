"""Emoji reactions people put on Signal messages.

A reaction is not a message: it is remembered here and shown once, as
context, in the next turn of the chat it happened in. Three of them start a
turn when put on one of Alice's messages (:meth:`ReactionLog.add` with
``turn_for``):

* 👍 on a question of hers that nobody has answered in words: a yes.
* 👎: stop, or this is wrong.
* 🤔: that wasn't clear.

Who may do so is the transport's decision. It waits :data:`SETTLE_S` first,
so a reaction taken back or changed right away doesn't count.

To say *which* message was reacted to, the log also keeps Alice's recent
Signal messages by timestamp. Everything lives in one small JSON file, so it
survives a reload. IO is best-effort and never breaks routing.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import pathlib
import time
import unicodedata
from dataclasses import asdict, dataclass, field
from typing import Iterable, Optional

from .signal_group import plain_mentions
from .silent_ack import asks

log = logging.getLogger(__name__)

YES, NO, UNCLEAR = "👍", "👎", "🤔"

#: A reaction to a message older than this doesn't start a turn.
ANSWER_WINDOW_S = 24 * 3600.0
SETTLE_S = 4.0
EXCERPT_CHARS = 120
QUOTE_CHARS = 600
_SENT_PER_CHAT = 60
_PENDING_PER_CHAT = 15
_PENDING_MAX_AGE_S = 7 * 86400.0
_SEEN_MAX = 300
_EMOJI_CHARS = 16


def clean_emoji(raw: object) -> str:
    """``raw`` if it is plausibly one emoji, else ``"an emoji"``.

    The field is free text on the wire, so a modified client could put
    words, line breaks or invisible characters in it."""
    text = raw.strip() if isinstance(raw, str) else ""
    ok = 0 < len(text) <= _EMOJI_CHARS and any(ord(c) > 0x7F for c in text)
    for c in text if ok else "":
        cat = unicodedata.category(c)
        if (cat[0] == "L" and c != "ℹ") or c in "\"'@<>[](){}`":
            ok = False
        elif cat[0] in "CZ" and cat != "Cn" and c != "‍":
            ok = False
    return text if ok else "an emoji"


def plain(emoji: str) -> str:
    """``emoji`` without skin tone or variation selector."""
    return "".join(c for c in emoji if not ("\U0001f3fb" <= c <= "\U0001f3ff" or c == "\ufe0f"))


def excerpt(text: str, limit: int = EXCERPT_CHARS) -> str:
    flat = " ".join((text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


@dataclass
class Sent:
    """One Signal message of Alice's."""

    chat: str  # number / uuid, or ``group:<id>``
    ts: int  # Signal timestamp, ms
    text: str
    # A question nobody has answered in words yet.
    open: bool = False
    # The reaction that already started a turn for this message.
    turn_emoji: str = ""


@dataclass
class Reaction:
    chat: str
    source: str
    sender_name: str
    emoji: str
    target_ts: int
    ts: int  # when the person reacted, ms
    # What was reacted to, ready to print: ``your message: "…"``.
    target: str = "an earlier message"
    removed: bool = False
    # Gets a turn of its own instead of being shown in the next one.
    turn: bool = False
    # That turn is in the (journaled) inbox.
    queued: bool = False

    @property
    def key(self) -> tuple[str, str, int]:
        return (self.chat, self.source, self.target_ts)

    def what(self) -> str:
        """``reacted 👍 to your message: "…"``"""
        verb = f"took back their {self.emoji} on" if self.removed else f"reacted {self.emoji} to"
        return plain_mentions(" ".join(f"{verb} {self.target}".split()))

    def line(self) -> str:
        name = plain_mentions(" ".join(self.sender_name.split()))
        return f"{name} {self.what()}"


@dataclass
class _State:
    sent: list[Sent] = field(default_factory=list)
    pending: list[Reaction] = field(default_factory=list)
    seen: list[tuple[str, str, int]] = field(default_factory=list)


class ReactionLog:
    """``path=None`` keeps everything in memory (tests)."""

    def __init__(
        self, path: Optional[pathlib.Path] = None, *, turns_recovered: bool = False
    ) -> None:
        """``turns_recovered``: a reaction whose queued turn never ran is brought
        back by the inbound journal, so it isn't shown a second time."""
        self.path = pathlib.Path(path) if path is not None else None
        self._s = _State()
        self._load()
        kept = [r for r in self._s.pending if not (r.queued and turns_recovered)]
        for r in kept:
            r.turn = r.queued = False
        self._s.pending = kept

    # -- Alice's messages ------------------------------------------------

    def sent(self, chat: str, ts: int, text: str) -> None:
        self._s.sent.append(Sent(chat=chat, ts=ts, text=text, open=asks(text)))
        mine = [m for m in self._s.sent if m.chat == chat]
        if len(mine) > _SENT_PER_CHAT:
            self._s.sent.remove(mine[0])
        self._save()

    def find_sent(self, chat: str, ts: int) -> Optional[Sent]:
        return next((m for m in self._s.sent if m.ts == ts and m.chat == chat), None)

    def last_sent(self, chat: str) -> int:
        """When her last message in ``chat`` went out, also before a restart; else 0."""
        return max((m.ts for m in self._s.sent if m.chat == chat), default=0)

    def answered(self, chat: str, ts: int) -> None:
        """Somebody wrote in ``chat``: questions asked before that are settled,
        and a reaction still settling becomes context for their message."""
        hits = [m for m in self._s.sent if m.open and m.chat == chat and m.ts < ts]
        for m in hits:
            m.open = False
        settling = [
            r
            for r in self._s.pending
            if r.turn and not r.queued and r.chat == chat and r.ts <= ts
        ]
        for r in settling:
            r.turn = False
        if hits or settling:
            self._save()

    # -- reactions -------------------------------------------------------

    def _pending(self, key: tuple[str, str, int]) -> Optional[Reaction]:
        return next((r for r in self._s.pending if r.key == key), None)

    def add(
        self, r: Reaction, *, turn_for: Iterable[str] = (), now: Optional[float] = None
    ) -> str:
        """Record a new, changed or removed reaction.

        ``turn_for``: which of 👍 👎 🤔 may start a turn, coming from this person.
        Returns ``"turn"`` when it does, else ``"context"``, ``"removed"``
        (taken back before Alice saw it) or ``"stale"``.
        """
        now = time.time() if now is None else now
        old = self._pending(r.key)
        if old is not None and old.ts > r.ts:
            return "stale"  # arrived out of order
        if old is not None:
            self._s.pending.remove(old)
        kind = plain(r.emoji)
        target = self.find_sent(r.chat, r.target_ts)
        if r.removed:
            if target is not None and turn_for:
                target.turn_emoji = ""
            if r.key in self._s.seen:
                self._s.pending.append(r)
                outcome = "context"
            else:
                outcome = "removed"
        else:
            r.turn = (
                target is not None
                and kind in turn_for
                and (target.open or kind != YES)
                and target.turn_emoji != kind
                and max(now, r.ts / 1000.0) - target.ts / 1000.0 <= ANSWER_WINDOW_S
            )
            if r.turn:
                target.turn_emoji = kind
            self._s.pending.append(r)
            outcome = "turn" if r.turn else "context"
        waiting = [p for p in self._s.pending if p.chat == r.chat and not p.turn]
        if len(waiting) > _PENDING_PER_CHAT:
            self._s.pending.remove(waiting[0])
        self._save()
        return outcome

    def _mark_seen(self, shown: list[Reaction]) -> None:
        gone = {id(r) for r in shown}
        self._s.pending = [r for r in self._s.pending if id(r) not in gone]
        for r in shown:
            if r.key in self._s.seen:
                self._s.seen.remove(r.key)
            if not r.removed:
                self._s.seen.append(r.key)
        self._s.seen = self._s.seen[-_SEEN_MAX:]
        if shown:
            self._save()

    def ready(self, r: Reaction) -> bool:
        """``r`` has settled. False when it no longer deserves a turn."""
        if self._pending(r.key) is not r or not r.turn:
            return False
        target = self.find_sent(r.chat, r.target_ts)
        if plain(r.emoji) == YES and not (target and target.open):
            r.turn = False  # answered in words meanwhile; keep it as context
        r.queued = r.turn
        self._save()
        return r.queued

    def claim(self, r: Reaction) -> bool:
        """The turn for ``r`` is about to run. False when it was taken back
        or changed while it waited."""
        if self._pending(r.key) is not r:
            return False
        self._mark_seen([r])
        return True

    def take(self, chat: str, *, now: Optional[float] = None) -> list[Reaction]:
        """What to show in this chat's next turn, oldest first; only once."""
        now = time.time() if now is None else now
        due = [r for r in self._s.pending if r.chat == chat and not r.turn]
        self._mark_seen(due)
        fresh = [r for r in due if now - r.ts / 1000.0 <= _PENDING_MAX_AGE_S]
        return sorted(fresh, key=lambda r: r.ts)

    # -- disk ------------------------------------------------------------

    def _load(self) -> None:
        if self.path is None:
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            self._s = _State(
                sent=[Sent(**m) for m in raw["sent"]],
                pending=[Reaction(**r) for r in raw["pending"]],
                seen=[(str(c), str(s), int(t)) for c, s, t in raw["seen"]],
            )
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError) as exc:
            log.warning("signal reaction log unreadable, starting empty: %s", exc)

    def _save(self) -> None:
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(asdict(self._s), ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.path)
        except (OSError, ValueError) as exc:
            log.warning("signal reaction log save failed: %s", exc)


_MEANING = {
    YES: "A 👍 is a yes for ordinary things. Anything destructive, public, costly "
    "or hard to undo still needs a yes in words: ask for one before you do it.",
    NO: "A 👎 means stop, or that this is wrong: hold off on it, and ask what's "
    "off if that isn't clear.",
    UNCLEAR: "A 🤔 means this wasn't clear: explain it better.",
}


def turn_text(r: Reaction, message: str) -> str:
    """What the turn started by a reaction reads in place of a message. The
    meaning travels with it, so a turn resumed after a restart has it too."""
    kind = plain(r.emoji)
    flat = " ".join(message.split())
    if kind == YES and len(flat) > QUOTE_CHARS:  # the question is usually at the end
        flat = "…" + flat[-(QUOTE_CHARS - 1) :].lstrip()
    return plain_mentions(
        f'[reacted {r.emoji} to your message: "{excerpt(flat, QUOTE_CHARS)}"]\n'
        f"(A reaction, not words. {_MEANING[kind]})"
    )


def render_context(reactions: list[Reaction]) -> str:
    """Prompt block for reactions that didn't start a turn."""
    if not reactions:
        return ""
    lines = [
        "[Signal reactions in this chat since your last turn here. Context only: "
        "nothing to answer, and not a go-ahead for anything.]"
    ]
    for r in reactions:
        when = dt.datetime.fromtimestamp(r.ts / 1000.0).astimezone()
        lines.append(f"- {r.line()} ({when.strftime('%b %-d, %-I:%M %p')})")
    return "\n".join(lines) + "\n\n"
