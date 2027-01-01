"""The four levels at which background work runs: Spike, Prototype, Solid, Autonomous.

The one definition of them. Who uses it:

* ``alice_speaking.worker_report`` puts a level's rules into the prompt of a worker that Speaking starts,
  and holds the worker's report against them;
* ``alice_forge.dispatcher.effort`` maps its older words low / medium / high / max onto them;
* ``status_site`` offers them in its picker. The texts in ``static/index.html`` are copies; a test compares them.

After section 1a of https://github.com/jcronq/self-directed-agents, in our own words.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Optional


@dataclass(frozen=True)
class Level:
    name: str
    #: The dispatcher's older word for it.
    old_name: str
    goal: str
    design: str
    tests: str
    reviews: str
    fix_rounds: str
    live_try: str
    goes_to: str
    report: str

    @property
    def key(self) -> str:
        """As it is stored and sent: ``solid``."""
        return self.name.lower()

    @property
    def number(self) -> int:
        """1 (least) to 4 (most)."""
        return LEVELS.index(self) + 1

    def rules(self) -> str:
        """What a worker is told."""
        return "\n".join((
            f"Effort: {self.name}. {self.goal}",
            f"- Design: {self.design}",
            f"- Tests: {self.tests}",
            f"- Review: {self.reviews}",
            f"- Rounds of fixes: {self.fix_rounds}",
            f"- Trying it out: {self.live_try}",
            f"- Where it goes: {self.goes_to}",
            f"- Report: {self.report}",
        ))


SPIKE = Level(
    name="Spike",
    old_name="low",
    goal="Find out whether the idea works.",
    design="none.",
    tests="one quick check that it runs.",
    reviews="none.",
    fix_rounds="only what keeps it from showing the answer.",
    live_try="optional.",
    goes_to="a branch of its own, never the main branch.",
    report="a line or two: does it work, and how you could tell.",
)
PROTOTYPE = Level(
    name="Prototype",
    old_name="medium",
    goal="A draft people can use.",
    design="a plan of a few lines.",
    tests="the main path, and the existing tests your change touches.",
    reviews="one quick look by a fresh agent, for blocking problems only.",
    fix_rounds="one, for blocking problems only.",
    live_try="one normal case, the way people will use it.",
    goes_to="a branch or a draft pull request. Don't merge it.",
    report="short: what works, and what is missing.",
)
SOLID = Level(
    name="Solid",
    old_name="high",
    goal="Finished work, ready to merge.",
    design="a design before you build, looked over once.",
    tests="written first; at the end the related ones and one full run.",
    reviews="one by a fresh agent, before you report.",
    fix_rounds="up to three; small things too if they are cheap.",
    live_try="the cases that matter, each held against what was asked.",
    goes_to="a pull request, ready to merge. Merge it yourself only if the brief or the repo's rules let you.",
    report="normal: what was done, test counts, what the review found, what isn't proven.",
)
AUTONOMOUS = Level(
    name="Autonomous",
    old_name="max",
    goal="Built properly from start to end, without further questions.",
    design="a reviewed design, interfaces first.",
    tests="written first; at the end a full run and a test in real use.",
    reviews="several, each with its own question, then a last one of the whole.",
    fix_rounds="up to four; list what is left over.",
    live_try="everything that was asked for, with the evidence kept.",
    goes_to="merged once all is green, if the brief or the repo's rules let you, with docs and lessons.",
    report="full, with the evidence.",
)

LEVELS = (SPIKE, PROTOTYPE, SOLID, AUTONOMOUS)
#: What building runs at when nobody named a level. Looking something up needs none.
DEFAULT = PROTOTYPE

#: What holds at every level, and when none is named.
ALWAYS = """\
At every level:
- What the brief says on one of these points goes before the level's rule, but never before these four.
- Nothing that is running for real is changed without isolation: work in a copy of your own. Restart, deploy or
  reconfigure something live only if the brief asks for exactly that.
- Deleting what you didn't make, publishing, sending, spending, and whatever else is hard to undo or leaves this
  machine needs a yes: from the brief, or ask for it in your report. A branch or pull request of your own is fine.
- Honest evidence: say what you ran and saw in this run, with numbers, and what you didn't check. A lower level
  claims less; it doesn't claim more than it has. If you can't start a fresh agent, say that the review is missing.
- Never raise the level yourself. If the task is larger than its level, do what fits, say so, and recommend one."""

_UNNAMED = f"""\
The brief names no level. If you build or change something, work at {DEFAULT.name}; if you only look something up
or answer a question, no level applies. Say in your report which one you assumed."""

_NAMES = "|".join(level.key for level in LEVELS)
#: At the start of a line or a sentence: "Effort: Solid", "**Effort level:** Solid", "1. effort=solid (mergeable)";
#: or as a heading with the level below it. Not "Effort: Prototype wasn't enough", nor a list of several.
_LINE = re.compile(
    rf"(?:^[ \t]*(?:(?:[-*#]+|\d+[.)])[ \t]+)?|(?<=[.!?;])[ \t]+)[*_]*effort(?:[ \t]+level)?"
    rf"(?:[ \t]+(?:of|for)[ \t]+this[ \t]+(?:task|job|work))?"
    rf"(?:[*_]*[ \t]*[:=]|(?<=level)[*_]*[ \t]*\n)[\s*_`\"']*({_NAMES})\b"
    rf"(?![ \t]*(?:,|/|\||or\b)[ \t]*(?:or[ \t]+)?(?:{_NAMES})\b)"
    r"(?![ \t]*(?:[-–—>→]+[ \t]*)?(?:was|were|is|isn|wasn|or|then|to|spike|prototype|solid|autonomous)\b)",
    re.IGNORECASE | re.MULTILINE,
)
_STARTS_WITH = re.compile(rf"\W*({_NAMES}|{'|'.join(level.old_name for level in LEVELS)})\b", re.IGNORECASE)


def by_name(word: Any) -> Optional[Level]:
    """``Solid``, ``solid`` or the dispatcher's ``high``; ``None`` for anything else."""
    if not isinstance(word, str):
        return None
    word = word.strip().lower()
    return next((level for level in LEVELS if word in (level.key, level.old_name)), None)


def in_report(value: Any) -> Optional[Level]:
    """The level a report names: also "Prototype (assumed)"."""
    found = _STARTS_WITH.match(value) if isinstance(value, str) else None
    return by_name(found.group(1)) if found else None


def named_in(brief: str) -> Optional[Level]:
    """The level a brief names (the first time it does)."""
    found = _LINE.search(brief or "")
    return by_name(found.group(1)) if found else None


def rules_for(level: Optional[Level]) -> str:
    """The section on effort in a worker's prompt. ``None``: the brief names no level."""
    if level is None:
        return f"## Effort level\n\n{_UNNAMED}\n\n{DEFAULT.rules()}\n\n{ALWAYS}"
    return f"## Effort level\n\n{level.rules()}\n\n{ALWAYS}"
