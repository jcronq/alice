"""Numbers the app passes on: a name from the settings, a whole number, a trend.

They wake the big one when one has changed by as much as the settings say, at most every
15 seconds, and otherwise every two minutes. The quick one only ever sees the latest.
"""
from __future__ import annotations

import time
from typing import Any

SOONEST_S = 15.0
LATEST_S = 120.0
MOST = 10**9
TRENDS = ("up", "steady", "down")


class Numbers:
    def __init__(self, steps: dict[str, int]) -> None:
        self.steps = steps                     # name → a change that matters
        self.now: dict[str, tuple[int, str]] = {}
        self._told: dict[str, int] = {}
        self.new = False                      # something came since she was told
        self._told_at = time.monotonic()

    def take(self, values: Any) -> bool:
        """``False``: not in the one form there is, and nothing of it is taken."""
        if not isinstance(values, list) or not 0 < len(values) <= len(self.steps):
            return False
        got = {}
        for v in values:
            if not isinstance(v, dict) or set(v) != {"name", "value", "trend"}:
                return False
            name, value, trend = v["name"], v["value"], v["trend"]
            if (not isinstance(name, str) or name not in self.steps or name in got or type(value) is not int
                    or abs(value) > MOST or trend not in TRENDS):
                return False
            got[name] = (value, trend)
        self.now |= got
        self.new = True
        return True

    @property
    def changed(self) -> bool:
        return any(n not in self._told or abs(v - self._told[n]) >= self.steps[n] for n, (v, _) in self.now.items())

    def due(self, *, other: bool = False) -> bool:
        """Is it time to tell her? ``other``: there is something else she should know."""
        since = time.monotonic() - self._told_at
        return since >= SOONEST_S and (other or self.new and self.changed) or self.new and since >= LATEST_S

    def told(self) -> None:
        self._told = {n: v for n, (v, _) in self.now.items()}
        self.new, self._told_at = False, time.monotonic()

    def rows(self) -> list[list[Any]]:
        return [[n, v, t] for n, (v, t) in self.now.items()]

    def __str__(self) -> str:
        return ", ".join(f"{n} {v} ({t})" for n, (v, t) in self.now.items())
