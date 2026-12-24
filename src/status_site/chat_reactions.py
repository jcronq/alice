"""Per-message emoji reactions for the Chat tab (issue #668).

Reactions live in an append-only sidecar, ``.chat-reactions.jsonl``, keyed
by the target message's ``at``. ``.chat.jsonl`` is never rewritten. One
line per event::

    {"at": "<msg-at>", "emoji": "👍", "from": "jason",
     "at_reacted": "<iso>", "action": "add"}

``action`` defaults to ``"add"`` when absent; ``"remove"`` is a tombstone
for an earlier add by the same ``from``. :func:`merge_reactions` folds the
events into each message as ``reactions: {emoji: [{from, at}]}``.

A person has one reaction per message; another emoji replaces it. On Alice's
messages 👎, 🤔 and a 👍 that answers a question start a turn
(:func:`starts_turn`). She reads the others in the recent chat of the person's
next message (:func:`context_lines`).
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path

MAX_EMOJI_CHARS = 16

QUOTE_CHARS = 80
MAX_CONTEXT_LINES = 10

# Reactions that start a turn, and what she is told about them.
TURN_MEANING = {
    "👎": "He means stop, or that this is wrong. Hold off on what you proposed or were about to do "
          "in that message. If it isn't clear what's off, ask him.",
    "🤔": "That message wasn't clear to him. Explain it better, in other and plainer words.",
    "👍": "You asked him something in that message and he hasn't answered since, so this counts as a "
          "yes: go ahead. It does not cover anything destructive, public, costly or hard to undo; for "
          "that, ask him for a yes in words. If your question can't be answered with yes, ask which "
          "he means.",
}
_NOT_PROSE = re.compile(r"```.*?(?:```|\Z)|`[^`\n]*`|https?://\S+|^>.*$", re.S | re.M)


def asks_question(text: object) -> bool:
    """A question mark ending a word, outside code, links and quoted lines."""
    return bool(re.search(r"\?(?=[\s\"'”’)*_]|$)", _NOT_PROSE.sub(" ", str(text or ""))))


def valid_emoji(value: object) -> bool:
    """A short, non-blank string with no whitespace or control characters."""
    if not isinstance(value, str) or not value or len(value) > MAX_EMOJI_CHARS:
        return False
    return not any(c.isspace() or not c.isprintable() for c in value)


def read_events(path: Path) -> list[dict]:
    """Well-formed events in file order; malformed lines are skipped."""
    try:
        text = path.read_text(errors="replace")
    except OSError:
        return []
    out: list[dict] = []
    for line in text.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        if not isinstance(ev.get("at"), str) or not ev["at"]:
            continue
        if not valid_emoji(ev.get("emoji")):
            continue
        if not isinstance(ev.get("from"), str) or not ev["from"]:
            continue
        if ev.get("action", "add") not in ("add", "remove"):
            continue
        out.append(ev)
    return out


def fold(events: list[dict]) -> dict[str, dict[str, dict[str, str]]]:
    """``{msg_at: {emoji: {from: at_reacted}}}`` after replaying ``events``."""
    state: dict[str, dict[str, dict[str, str]]] = {}
    for ev in events:
        by_emoji = state.setdefault(ev["at"], {})
        users = by_emoji.setdefault(ev["emoji"], {})
        if ev.get("action", "add") == "remove":
            users.pop(ev["from"], None)
        else:
            users.setdefault(ev["from"], str(ev.get("at_reacted") or ""))
    return state


def reactions_for(
    state: dict[str, dict[str, dict[str, str]]], msg_at: str
) -> dict[str, list[dict]]:
    """Message-shaped reactions (``{emoji: [{from, at}]}``), empties dropped."""
    out: dict[str, list[dict]] = {}
    for emoji, users in (state.get(msg_at) or {}).items():
        if users:
            out[emoji] = [{"from": u, "at": at} for u, at in users.items()]
    return out


def merge_reactions(messages: list[dict], path: Path) -> list[dict]:
    """Attach ``reactions`` to each message that has any (mutates + returns).

    A missing sidecar, malformed lines, and events whose ``at`` matches no
    message are all tolerated.
    """
    state = fold(read_events(path))
    if not state:
        return messages
    for m in messages:
        at = m.get("at")
        if not isinstance(at, str):
            continue
        r = reactions_for(state, at)
        if r:
            m["reactions"] = r
    return messages


def record(path: Path, *, at: str, emoji: str, who: str, action: str, now: str) -> dict[str, list[dict]]:
    """Set ``who``'s reaction on the message ``at`` to ``emoji`` (``add``) or
    take it off (``remove``); returns the message's reactions. Writes nothing
    when it is already that way."""
    had = {e for e, users in fold(read_events(path)).get(at, {}).items() if who in users}
    want = {emoji} if action == "add" else had - {emoji}
    _append(path, [
        {"at": at, "emoji": e, "from": who, "at_reacted": now, "action": act}
        for act, emojis in (("remove", had - want), ("add", want - had)) for e in emojis
    ])
    return reactions_for(fold(read_events(path)), at)


def _append(path: Path, events: list[dict]) -> None:
    if events:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a") as f:
            f.write("".join(json.dumps(ev) + "\n" for ev in events))


def reaction_of(message: dict, who: str) -> tuple[str, str] | None:
    """``(emoji, when)`` of ``who``'s reaction on a merged message."""
    for emoji, users in (message.get("reactions") or {}).items():
        for u in users:
            if u["from"] == who:
                return emoji, u["at"]
    return None


def turns_started(path: Path) -> set[tuple[str, str]]:
    """``(message at, reacted at)`` of the reactions that had their turn."""
    try:
        lines = path.read_text(errors="replace").splitlines()
    except OSError:
        return set()
    out = set()
    for line in lines:
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if isinstance(ev, dict) and ev.get("action") == "turn":
            out.add((str(ev.get("at")), str(ev.get("at_reacted"))))
    return out


def mark_turn(path: Path, *, at: str, emoji: str, who: str, reacted_at: str) -> None:
    # Not an add / remove: read_events (older versions too) passes over it.
    _append(path, [{"at": at, "emoji": emoji, "from": who, "at_reacted": reacted_at, "action": "turn"}])


def starts_turn(messages: list[dict], index: int, who: str) -> str | None:
    """The emoji, if ``who``'s reaction on ``messages[index]`` should start a
    turn now. Not when they have written since they reacted: that message
    carries the reaction (:func:`context_lines`)."""
    m = messages[index]
    got = reaction_of(m, who) if m.get("from") == "alice" else None
    if got is None or got[0] not in TURN_MEANING:
        return None
    later = [x for x in messages[index + 1:] if x.get("from") == who]
    if any(_ts(x.get("at")) > _ts(got[1]) for x in later):
        return None
    if got[0] == "👍" and (later or not asks_question(m.get("text"))):
        return None
    return got[0]


def quote(text: object) -> str:
    """How a reaction names the message it is on. ``context_rewind`` looks
    for the same words when a message is edited or deleted."""
    s = " ".join(str(text or "").split())
    if not s:
        return "your message with an attachment"
    return f'your message "{s[:QUOTE_CHARS - 1].rstrip() + "…" if len(s) > QUOTE_CHARS else s}"'


def _ts(value: object) -> float:
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except ValueError:
        return 0.0


def context_lines(
    messages: list[dict], who: str, tail: int, had_turn: set[tuple[str, str]] = frozenset()
) -> list[str]:
    """``who``'s reactions to Alice's messages, for the turn their next
    message starts: those on the ``tail`` quoted messages, plus older ones
    made since their previous message. Not those that ``had_turn``."""
    since = next((_ts(m.get("at")) for m in reversed(messages) if m.get("from") == who), 0.0)
    out = []
    for i, m in enumerate(messages):
        got = reaction_of(m, who) if m.get("from") == "alice" else None
        if got is None or (m.get("at"), got[1]) in had_turn:
            continue
        if i >= len(messages) - tail or _ts(got[1]) >= since:
            out.append(f"  {who.capitalize()} reacted {got[0]} to {quote(m.get('text'))}")
    return out[-MAX_CONTEXT_LINES:]
