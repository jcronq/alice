"""What the event log and the live traces may show of ``send_message``.

A message the privacy check stops (:mod:`alice_speaking.outbound_privacy`) must
not stay behind in a log. The kernels log a tool call before anybody has judged
it, so the text of a ``send_message`` call is left out always; what was really
sent is in the turn log. Results of the check quote the stopped text to Alice and
begin with :data:`MARK`.
"""

from __future__ import annotations

from typing import Any

MARK = "[privacy check]"


def tool_input(name: str, value: Any) -> Any:
    """``value`` as it may be logged."""
    if str(name or "").rsplit("__", 1)[-1] != "send_message" or not isinstance(value, dict):
        return value
    out = {k: v for k, v in value.items() if k == "recipient"}
    out["message"] = f"({len(str(value.get('message') or ''))} characters)"
    if value.get("attachments"):
        files = value["attachments"]
        out["attachments"] = f"({len(files) if isinstance(files, list) else 1})"
    return out


def tool_result(content: Any) -> Any:
    """``content`` as it may be logged. Also takes a whole user message."""
    return f"{MARK} (not logged)" if MARK in str(content) else content
