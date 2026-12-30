"""Whose a note is, and where it was heard: the fields ``of``, ``heard`` and ``group``.

* ``of``: the principal id of the person (a list when there were several), :data:`SYSTEM` when
  nobody was behind it, :data:`UNKNOWN` for somebody she couldn't tell.
* ``heard``: one of :data:`HEARD` (in the vault a list, when notes came together).
* ``group``: which group, when it was one.

They only record. Nothing here hides or refuses anything. A note without them is an old one, or was
written past the code that sets them: nobody guesses whose it is (``docs/components/note_owner.md``).
"""

from __future__ import annotations

import json
import pathlib
import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

SYSTEM = "system"
UNKNOWN = "unknown"
#: From the least company to the most.
HEARD = ("system", "alone", "game", "voice", "call", "group")
KEYS = ("of", "heard", "group")

_PLAIN = re.compile(r"[A-Za-z_][\w.-]*")
_NOT_A_STRING = frozenset({"true", "false", "null", "yes", "no", "on", "off", "y", "n"})
_FIELD = re.compile(r"^(of|heard|group)\s*:")


def _scalar(value: str) -> str:
    if _PLAIN.fullmatch(value) and value.lower() not in _NOT_A_STRING:
        return value
    return json.dumps(re.sub(r"[\"\\\x00-\x1f]", "", value), ensure_ascii=False)


def _values(raw: Any) -> tuple[str, ...]:
    """``raw`` as the frontmatter parsers give it: a scalar, a list, or a list still in its text."""
    if raw is None or raw == "" or isinstance(raw, Mapping):
        return ()
    if isinstance(raw, str) and raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1].split(",")
    items: Iterable[Any] = raw if isinstance(raw, (list, tuple)) else (raw,)
    return tuple(dict.fromkeys(s for x in items if (s := str(x).strip().strip("\"'"))))


def _together(a: tuple[str, ...], b: tuple[str, ...]) -> tuple[str, ...]:
    both = tuple(dict.fromkeys((*a, *b)))
    return tuple(x for x in both if x != SYSTEM) or both


@dataclass(frozen=True)
class NoteFields:
    of: tuple[str, ...] = ()
    heard: tuple[str, ...] = ()
    group: tuple[str, ...] = ()

    def __bool__(self) -> bool:
        return bool(self.of or self.heard)

    def plus(self, other: "NoteFields") -> "NoteFields":
        """Both in one note: everybody is listed."""
        return NoteFields(*(_together(getattr(self, k), getattr(other, k)) for k in KEYS))

    def as_dict(self) -> dict[str, Any]:
        """For a frontmatter mapping or a JSON note."""
        found = {k: getattr(self, k) for k in KEYS if getattr(self, k)}
        return {k: v[0] if len(v) == 1 else list(v) for k, v in found.items()}

    def lines(self) -> str:
        """Frontmatter lines, each with its newline; "" without fields."""
        out = ""
        for k in KEYS:
            values = [_scalar(v) for v in getattr(self, k)]
            if values:
                out += f"{k}: {values[0] if len(values) == 1 else '[' + ', '.join(values) + ']'}\n"
        return out

    @property
    def person(self) -> str:
        """The one person it is of. :data:`UNKNOWN` for several, nobody, or an old note."""
        return self.of[0] if len(self.of) == 1 and self.of[0] != SYSTEM else UNKNOWN


#: What a program writes when there is nobody behind it.
BY_SYSTEM = NoteFields(of=(SYSTEM,), heard=(SYSTEM,))
NOBODY_KNOWS = NoteFields(of=(UNKNOWN,), heard=(SYSTEM,))


def read(frontmatter: Mapping[str, Any]) -> NoteFields:
    return NoteFields(*(_values(frontmatter.get(k)) for k in KEYS))


def added_to(page: NoteFields, note: NoteFields) -> NoteFields:
    """What ``page`` carries once ``note`` is part of it. An old page stays without an owner: with
    only the new name on it, it would look as if it were all that person's."""
    return page.plus(note if note.of else NoteFields(of=(UNKNOWN,), heard=note.heard)) if page.of else page


def made_from(notes: Iterable[NoteFields]) -> NoteFields:
    """What a new note made from ``notes`` carries: everybody, and :data:`UNKNOWN` for those without
    an owner. Nothing if none has one."""
    notes = sorted(notes, key=lambda n: not n.of)
    out = notes[0] if notes else NoteFields()
    for n in notes[1:]:
        out = added_to(out, n)
    return out


def _frontmatter(text: str) -> tuple[list[str], list[str]]:
    """The lines between the fences, and all from the closing fence on. ``([], [])`` without."""
    lines = text.split("\n")
    if lines[0].strip() != "---":
        return [], []
    end = next((i for i, line in enumerate(lines) if i and line.strip() == "---"), None)
    return ([], []) if end is None else (lines[1:end], lines[end:])


def _without(lines: list[str]) -> list[str]:
    out: list[str] = []
    dropping = False
    for line in lines:
        if _FIELD.match(line):
            dropping = True
        elif not (dropping and (not line.strip() or line.startswith((" ", "\t", "- ")))):
            dropping = False
            out.append(line)
    return out


def stamped(text: str, fields: NoteFields) -> str:
    """``text`` with these fields and no others, whatever it said itself."""
    front, rest = _frontmatter(text)
    if not rest:
        return f"---\n{fields.lines()}---\n\n{text}"
    return "\n".join(["---", *_without(front), *fields.lines().splitlines(), *rest])


def owner_names(mind: pathlib.Path) -> frozenset[str]:
    """How the owner may stand in ``of``: principal id and name, in lower case. Empty if it can't be
    told; the owner is then named like everybody else."""
    import yaml

    from core.config import personae

    try:
        name = personae.load(mind).user.name.strip().lower()
    except (OSError, ValueError):
        return frozenset()
    names = {name}
    try:
        people = (yaml.safe_load((mind / "config" / "principals.yaml").read_text()) or {}).get("principals") or {}
        names |= {str(pid).lower() for pid, who in people.items()
                  if name in (str(pid).lower(), str((who or {}).get("display_name") or "").strip().lower())}
    except (OSError, yaml.YAMLError, AttributeError):
        pass
    return frozenset(names)


def named(fields: NoteFields, owner: frozenset[str]) -> str:
    """What goes behind a line in a daily or an existing note: `` (pat)``. "" if it is the owner's,
    nobody's, or from an old note."""
    people = [p for p in fields.of if p != SYSTEM]
    if not people or all(p.lower() in owner for p in people):
        return ""
    return f" ({', '.join('somebody unknown' if p == UNKNOWN else p for p in people)})"
