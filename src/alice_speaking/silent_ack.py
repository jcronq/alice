"""Thumbs up for Signal messages Alice has nothing to say back to.

Jason, 2026-12-23: "When someone talks to you on signal, and you don't have
a response, you should acknowledge with a thumbs up."

Pure logic, no I/O. Three questions are answered here:

* :func:`asks` — does a message plainly ask for something? Then ending the
  turn without a reply or a reaction is a missed reply, not a choice: a
  backend that writes its answer as plain text and forgets ``send_message``
  looks exactly like that, and a thumbs up would read as "got it".
* :func:`reply_was_attempted` — did a turn that sent nothing at least try?
  If so the silence is a fault (the missed-reply guardrail's business), not
  a choice.
* :func:`is_follow_up` — is a group message that didn't count as addressed
  plainly a response to what Alice just posted? Cautious on purpose: a
  missing thumbs up costs nothing, a wrong one is noise or a false "got it".
"""

from __future__ import annotations

import re
from typing import Iterable, Optional

from .missed_reply_recovery import has_oob_curl_send
from .signal_group import HistoryEntry

THUMBS_UP = "👍"

#: How long after Alice's post a message still belongs to that exchange.
EXCHANGE_S = 300.0
#: Same, when her post called the person by name ("Casey, hold off until…").
#: People answer those late; the message that prompted this came after 17 min.
NAMED_EXCHANGE_S = 3600.0
#: Longer messages usually want more than a thumbs up.
MAX_CHARS = 200

# A thumbs up is wrong for a question or request (it reads as "will do") and
# for bad news. No model runs here, so anything that might be either is left
# alone.
_ASKS = re.compile(
    r"\?"
    r"|\b(?:please|pls|plz)\b"
    r"|\b(?:can|could|would|will) (?:you|u|ya)\b"
    r"|\b(?:let|tell|send|show|give|help|remind) (?:me|us)\b"
    r"|\bi (?:need|want) you\b",
    re.IGNORECASE,
)
_MAYBE_BAD_NEWS = re.compile(
    r"\b(?:sad|sadly|sorry|unfortunately|bad news|awful|terrible|worst|upset"
    r"|angry|die|dies|died|dead|death|dying|passed away|funeral|cancer"
    r"|hospital|surgery|emergency|accident|sick|hurt|injured|pain|crash"
    r"|crashed|lost|fired|laid off|divorce|broke|broken|hate|stop|wrong)\b"
    r"|[😢😭😞😔😟🙁☹💔😡😠🤬👎]",
    re.IGNORECASE,
)
# "watch?v=…" is not a question. A "?" that ends the link is kept.
_URL = re.compile(r"https?://\S*[^\s?]", re.IGNORECASE)


def asks(text: Optional[str]) -> bool:
    """True when the message has a question mark or a clear request in it."""
    return _ASKS.search(_URL.sub(" ", text or "")) is not None


def reply_was_attempted(tool_calls: Iterable[dict], recipient: str) -> bool:
    """True when the turn called ``send_message`` (it must have failed: the
    caller only asks when nothing was sent) or curled signal-cli directly."""
    calls = list(tool_calls or ())
    if any(str(c.get("name") or "").split("__")[-1] == "send_message" for c in calls):
        return True
    address = recipient.removeprefix("group:")
    return has_oob_curl_send(calls, recipient=address) is not None


def _call_names(display_name: str) -> list[str]:
    """What a person is called in chat: full display name, first name."""
    full = " ".join((display_name or "").split())
    if not any(c.isalpha() for c in full):
        return []  # a bare phone number / uuid
    first = full.split()[0]
    return [n for n in dict.fromkeys((full, first)) if len(n) > 1]


def _names(text: str, display_name: str, *, flags: int = 0) -> bool:
    return any(
        re.search(rf"(?<!\w){re.escape(n)}(?!\w)", text, flags)
        for n in _call_names(display_name)
    )


def _speaks_to(text: str, display_name: str) -> bool:
    """``text`` addresses the person ("Casey, …" / "@Casey"), as opposed to
    merely mentioning them ("Casey is out")."""
    return any(
        re.search(rf"@{re.escape(n)}(?!\w)|(?<!\w){re.escape(n)}\s*[,:!]", text)
        for n in _call_names(display_name)
    )


def meant_for_someone_else(text: str, display_name: str, others: Iterable[str]) -> bool:
    """``text`` is addressed to one of ``others`` ("Casey, …") and doesn't
    name ``display_name`` at all."""
    return not _names(text, display_name) and any(
        _speaks_to(text, o) for o in others if o != display_name
    )


def is_follow_up(
    *,
    body: str,
    source: str,
    sender_name: str,
    at: float,
    now: float,
    history: list[HistoryEntry],
    member_names: dict[str, str],
    mentions: Iterable[str] = (),
    quote_author: Optional[str] = None,
) -> bool:
    """True when this group message plainly responds to Alice's last post.

    ``history`` is the group's recent messages, oldest first, without this
    one. ``member_names`` maps number/uuid -> display name.

    All of these must hold:

    * Alice posted last. So it is also this person's first message since,
      and they can't collect a second thumbs up for the same post.
    * Her post was for them: it called them by name (then an hour counts),
      or it answered them, mentioned them, or was for the whole room (five
      minutes). A post that names or answers only somebody else doesn't.
    * It isn't aimed at another person: no quote, @mention or member's name.
    * It is a short text with words in it that isn't a question, a request
      or possible bad news.
    """
    text = (body or "").strip()
    if not any(c.isalnum() for c in text) or len(text) > MAX_CHARS:
        return False
    if quote_author or any(mentions):
        return False
    if _ASKS.search(text) or _MAYBE_BAD_NEWS.search(text):
        return False
    others = [
        name
        for addr, name in member_names.items()
        if addr != source and name and name != sender_name
    ]
    if any(_names(text, name, flags=re.IGNORECASE) for name in others):
        return False

    if not history or not history[-1].from_alice:
        return False
    post = history[-1]
    age = at - post.at
    # ``now`` guards against a backlog replayed after a restart.
    if age < 0 or now - post.at > NAMED_EXCHANGE_S:
        return False
    if _speaks_to(post.body, sender_name):
        return age <= NAMED_EXCHANGE_S
    if age > EXCHANGE_S:
        return False
    if _names(post.body, sender_name):
        return True
    if any(_names(post.body, name) for name in others):
        return False
    # Nobody is named: she was answering whoever wrote just before her
    # post, or, if that was a while ago, talking to the room.
    before = next((e for e in reversed(history[:-1]) if not e.from_alice), None)
    answered = before is not None and post.at - before.at <= EXCHANGE_S
    return not answered or before.source == source


__all__ = ["THUMBS_UP", "EXCHANGE_S", "asks", "is_follow_up", "reply_was_attempted"]
