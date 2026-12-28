"""Ends a turn that goes round in circles, in both arms and by what the model sees.

After :data:`STUCK` calls in a row that told it nothing new (the same call with
the same result as before in this turn, also when two or three take turns), or
after :data:`MAX_CALLS` calls, there are no more tools: every call gets
:data:`CLOSED`. Only a message to the person still goes through, so that the
model can answer. If it goes on calling, the turn is over; the record's outcome
is then ``loop``.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

#: In the shadow's good turns there was never more than one such call in a row,
#: and in 215 of Speaking's own turns only one with more than two equal calls in
#: a row. Waiting for something (its result changes) doesn't count.
STUCK = 5
#: Speaking's longest of those 215 turns had 156 calls, the shadow's longest good one 35.
MAX_CALLS = 300
#: So many replies with calls, after there are no more tools, before it is over.
LAST_REPLIES = 3
CLOSED = "No tools now. Answer from the conversation."
OUTCOME = "loop"


class LoopGuard:
    def __init__(self) -> None:
        self.calls = 0
        #: Why there are no more tools: "same call" or "too many calls".
        self.why = ""
        #: The model didn't stop then either.
        self.over = False
        self._seen: set[str] = set()
        self._old = 0  # calls in a row that told it nothing new
        self._last_replies = 0
        self._name = ""

    @property
    def closed(self) -> bool:
        return bool(self.why)

    def result(self, name: str, args: Any, result: str) -> None:
        """A call is done and the model has, or will have, this for it."""
        if self.closed:
            return
        self.calls += 1
        what = json.dumps([name, args, result], sort_keys=True, default=str)
        key = hashlib.sha256(what.encode("utf-8", "replace")).hexdigest()
        self._old = self._old + 1 if key in self._seen else 0
        self._seen.add(key)
        if self._old >= STUCK or self.calls >= MAX_CALLS:
            self.why = "same call" if self._old >= STUCK else "too many calls"
            self._name = name

    def reply(self, calls: int) -> None:
        """The model has written a reply with so many calls."""
        if self.closed and calls:
            self._last_replies += 1
            self.over = self._last_replies >= LAST_REPLIES

    def row(self) -> dict[str, Any]:
        """For the record. Empty when all went well."""
        if not self.closed:
            return {}
        return {"why": self.why, "tool": self._name, "calls": self.calls, "ended": self.over}
