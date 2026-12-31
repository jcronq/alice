"""Why a turn with the AI model failed: one word for the code, plain words for people.

Read from error codes and from the texts of the harness's own error messages. Nothing of a conversation is
kept or passed on; what can't be told is :data:`OTHER`.
"""

from __future__ import annotations

import re
from typing import Any, Optional

SAFETY, LIMIT, LOGIN, TIMEOUT, RESTARTING, UNREACHABLE, TOO_LONG, REFUSED, NOT_SENT, NO_ANSWER, OTHER = (
    "safety", "limit", "login", "timeout", "restarting", "unreachable", "too_long", "refused", "not_sent",
    "no_answer", "other",
)

#: As the second half of a sentence: "I couldn't answer: …".
WORDS = {
    SAFETY: "a safety filter of the AI model stopped my answer",
    LIMIT: "the usage limit of the AI model is reached",
    LOGIN: "my sign-in for the AI model isn't accepted any more",
    TIMEOUT: "it took too long and was stopped",
    RESTARTING: "I was restarting",
    UNREACHABLE: "the AI model can't be reached right now",
    TOO_LONG: "our conversation has become too long for the AI model",
    REFUSED: "the AI model didn't accept the request",
    NOT_SENT: "Signal didn't take my message",
    NO_ANSWER: "I came to the end without an answer",
    OTHER: "something went wrong on my side",
}

#: The model was never asked, or couldn't be: what stood in the prompt has nothing to do with it.
OUTAGES = frozenset({LIMIT, LOGIN, UNREACHABLE, RESTARTING})

# The first that fits counts.
_SIGNS = tuple((reason, re.compile(pattern, re.I)) for reason, pattern in (
    (SAFETY, r"safeguards? flagged|safety (classifier|filter)|usage policy|\brefusal\b|content[_ ]filter|content policy"),
    (RESTARTING, r"stream closed|mcp bridge"),
    (LIMIT, r"rate[_ ]limit|usage[_ ]limit|limit reached|hit your limit|billing_error|credit balance|usage_not_included|\b429\b"),
    (LOGIN, r"authentication_(failed|error)|not logged in|oauth|invalid_grant|unauthorized|api key|token_(expired|revoked|invalidated)|\b401\b"),
    (TOO_LONG, r"prompt is too long|context (length|window)|too many tokens"),
    (TIMEOUT, r"\btimeout\b|timed? ?out|\bstalled\b"),
    (UNREACHABLE, r"server_error|overloaded|can't reach|connection (error|refused|reset)|ECONN|EAI_AGAIN|\b5(00|02|03|04|29)\b"),
    (REFUSED, r"invalid_request|model_not_found|\b400\b"),
))


def classify(text: Any) -> str:
    text = str(text or "")
    return next((reason for reason, sign in _SIGNS if sign.search(text)), OTHER)


class ModelError(RuntimeError):
    """The harness says that the model gave no answer. ``reason``: one of the words above."""

    def __init__(self, message: str, reason: Optional[str] = None) -> None:
        super().__init__(message)
        self.reason = reason or classify(message)


def reason_of(error: Any) -> str:
    """Of an exception, or of the error text a turn ended with."""
    reason = getattr(error, "reason", None)
    if reason in WORDS:
        return reason
    if isinstance(error, TimeoutError):
        return TIMEOUT
    return classify(error)


def words(reason: Optional[str]) -> str:
    return WORDS.get(reason or OTHER, WORDS[OTHER])


_WHAT_NOW = {
    SAFETY: "That happens with harmless messages, too.",
    LIMIT: "I can answer again when there is something left of it.",
    LOGIN: "Until it is renewed I can't answer.",
    UNREACHABLE: "Please try again in a few minutes.",
    TOO_LONG: "",
    REFUSED: "",
}


def to_sender(reason: Optional[str], *, began: bool = False) -> str:
    """What whoever wrote gets to read instead of an answer. ``began``: they had something of it already."""
    first = "I couldn't finish" if began else "Your message arrived, but I couldn't answer"
    return f"{first}: {words(reason)}. {_WHAT_NOW.get(reason or OTHER, 'Please send it again.')}".strip()


__all__ = ["ModelError", "NO_ANSWER", "NOT_SENT", "OUTAGES", "WORDS", "classify", "reason_of", "to_sender", "words"]
