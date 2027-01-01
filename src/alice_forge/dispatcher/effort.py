"""Per-task effort level (issue #642): low / medium / high / max.

Older words for the four levels in :mod:`core.effort` (Spike, Prototype,
Solid, Autonomous), whose names work here too.

Precedence: latest ``[SM] effort=<level>`` comment verb > ``effort:<level>``
label > default (``medium``).
"""

from __future__ import annotations

import re
from typing import Any

from core import effort

LEVELS = tuple(level.old_name for level in effort.LEVELS)
DEFAULT_EFFORT = "medium"

_WORDS = "|".join(word for level in effort.LEVELS for word in (level.old_name, level.key))
_VERB_RE = re.compile(rf"^\s*\[SM\]\s+effort=({_WORDS})\b", re.I | re.M)

#: Where the work goes in this lane, which opens and merges pull requests by itself.
_GOES_TO = {
    "low": (
        "a pull request with the smallest slice that works (ready at once if "
        "obvious); fix forward in the next one."
    ),
    "medium": (
        "a pull request, built to spec, with the tests the spec's test plan asks "
        "for; check the CI delta before you merge it yourself."
    ),
    "high": (
        "a pull request with tests for edge cases the spec doesn't name; merge "
        "only when everything is green."
    ),
    "max": (
        "a pull request, merged when everything is green, with no open question "
        "and no TODO/FIXME left in what you touched."
    ),
}

EFFORT_RULES: dict[str, str] = {
    level.old_name: f"{level.rules(goes_to=_GOES_TO[level.old_name])}\n\n{effort.ALWAYS}"
    for level in effort.LEVELS
}


def read_effort(issue: dict[str, Any]) -> str:
    """Resolve the effort level for an issue dict (comment verb > label > default)."""
    comments = issue.get("comments")
    if isinstance(comments, list):
        for c in reversed(comments):
            body = c.get("body") if isinstance(c, dict) else None
            if isinstance(body, str):
                matches = _VERB_RE.findall(body)
                if matches:
                    return effort.by_name(matches[-1]).old_name
    for label in issue.get("labels") or []:
        name = label.get("name") if isinstance(label, dict) else label
        if isinstance(name, str) and name.lower().startswith("effort:"):
            level = effort.by_name(name.split(":", 1)[1])
            if level is not None:
                return level.old_name
    return DEFAULT_EFFORT
