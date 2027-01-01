"""Per-task effort level (issue #642): low / medium / high / max.

Older words for the four levels in :mod:`core.effort` (Spike, Prototype,
Solid, Autonomous), whose names work here too.

Precedence: latest ``[SM] effort=<level>`` comment verb > ``effort:<level>``
label > default (``medium``).
"""

from __future__ import annotations

import re
from dataclasses import replace
from typing import Any

from core import effort

LEVELS = tuple(level.old_name for level in effort.LEVELS)
DEFAULT_EFFORT = "medium"

_WORDS = "|".join(word for level in effort.LEVELS for word in (level.old_name, level.key))
_VERB_RE = re.compile(rf"^\s*\[SM\]\s+effort=({_WORDS})\b", re.I | re.M)

#: What differs in this lane. It opens and merges pull requests by itself, a
#: reviewer of its own looks at them, and ``medium``, the default, has always
#: meant work that is ready to merge.
_LANE: dict[str, dict[str, str]] = {
    "low": {
        "goal": "Ship the smallest slice that works.",
        "tests": "the main path of that slice.",
        "reviews": "none of your own; a reviewer looks at the pull request.",
        "fix_rounds": "only what keeps the slice from working.",
        "goes_to": (
            "a pull request with the smallest slice that works (ready at once "
            "if obvious); fix forward in the next one."
        ),
    },
    "medium": {
        "goal": "Build it to spec and verify it.",
        "tests": "what the spec's test plan asks for, and the targeted suite.",
        "reviews": "none of your own; a reviewer looks at the pull request.",
        "fix_rounds": "until the checks are green.",
        "goes_to": "a pull request; check the CI delta before you merge it yourself.",
        "report": "normal: what was done, test counts, what isn't proven.",
    },
    "high": {
        "tests": (
            "written first, edge cases the spec doesn't name among them; at the "
            "end a full run."
        ),
        "goes_to": "a pull request; merge it only when everything is green.",
    },
    "max": {
        "fix_rounds": (
            "until it is stable, every open question is resolved and no "
            "TODO/FIXME is left in what you touched."
        ),
        "goes_to": "a pull request; merge it only when everything is green.",
    },
}
_LEVELS = {level.old_name: replace(level, **_LANE[level.old_name]) for level in effort.LEVELS}


def effort_rules(issue: dict[str, Any], *, goes_to: str = "", builds: bool = True) -> str:
    """The rules for the worker on ``issue``. ``goes_to``: where its work goes, if it
    merges nothing. One that only writes a note (not ``builds``) hears how deep to dig."""
    level = _LEVELS[read_effort(issue)]
    if not builds:
        return (
            f"Effort: {level.name}, of Spike, Prototype, Solid and Autonomous: how deep you dig and "
            f"how much you check before you write your note.\n\n{effort.ALWAYS}"
        )
    return f"{(replace(level, goes_to=goes_to) if goes_to else level).rules()}\n\n{effort.ALWAYS}"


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
