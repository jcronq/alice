"""Messages that reach Alice in the middle of a turn, and whether she answered them.

She often sends "on it" first and works after that, so a follow-up can be read
after the turn's last message. That message can't have answered it. Everything
here is about that: a follow-up counts as answered by the first message or
reaction *after* she read it.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional, Sequence

from . import silent_ack
from .domain.turn_log import new_turn
from .internal.inbound_journal import describe_event

__all__ = [
    "FollowUp",
    "answered",
    "answers_in_console",
    "log_turns",
    "open_ones",
    "outbounds",
    "read",
    "sender_of",
]


@dataclass(eq=False)
class FollowUp:
    #: The transport's event, for a turn of its own if it comes to that.
    event: Any
    text: str
    #: The turn's last message when she read this; ``None``: nothing sent yet.
    before: Optional[str] = None
    #: How many tools the turn had used by then.
    calls_before: int = 0
    read_at: float = field(default_factory=time.time)
    answered: bool = False

    @property
    def asks(self) -> bool:
        return silent_ack.asks(self.text)


def sender_of(event: Any) -> Optional[tuple[str, str]]:
    """``(transport, native id)`` of who wrote it to her alone. ``None`` for a
    group message and for anything that isn't a person's message."""
    envelope = getattr(event, "envelope", None)
    if envelope is not None:
        if getattr(envelope, "group_id", None) is not None:
            return None
        return ("signal", envelope.source)
    principal = getattr(getattr(event, "message", None), "principal", None)
    return (principal.transport, principal.native_id) if principal is not None else None


def read(daemon: Any, event: Any) -> None:
    """The model has it now."""
    said = describe_event(event)
    if said is None:
        return
    # A new list: the one before may belong to a turn that is being written up.
    daemon._turn_follow_ups = [
        *getattr(daemon, "_turn_follow_ups", ()),
        FollowUp(event, said["text"], getattr(daemon, "_turn_last_outbound", None),
                 len(getattr(getattr(daemon, "turn_runner", None), "_tool_capture", ()))),
    ]


def answered(follow_ups: Iterable[FollowUp]) -> None:
    for f in follow_ups:
        f.answered = True


def open_ones(follow_ups: Iterable[FollowUp]) -> list[FollowUp]:
    """Questions and requests nothing was sent after."""
    return [f for f in follow_ups if f.asks and not f.answered]


def answers_in_console(tool: str, given: Any) -> bool:
    """Was that tool call an answer on the Chat tab?"""
    return tool == "Bash" and isinstance(given, dict) and "status-chat" in str(given.get("command"))


def outbounds(follow_ups: Sequence[FollowUp], last: Optional[str]) -> list[Optional[str]]:
    """What the turn log gets as the answer: first to what began the turn, then
    to each follow-up. The last message before she read the next one, and
    ``None`` when there was none in between: a later one answered them together."""
    marks = [None, *(f.before for f in follow_ups), last]
    return [now if now is not then else None for then, now in zip(marks, marks[1:])]


def log_turns(ctx: Any, done: Iterable[tuple[FollowUp, Optional[str]]], *,
              error: Optional[str] = None, channel: Optional[str] = None) -> None:
    """An entry in the turn log for each follow-up and its answer (from
    :func:`outbounds`), after that of what began the turn."""
    for f, answer in done:
        said = describe_event(f.event) or {}
        ctx.turns.append(new_turn(
            sender_number=said.get("sender_number", ""), sender_name=said.get("sender_name", ""), inbound=f.text,
            outbound=answer, error=error, channel=channel))
