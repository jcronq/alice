"""Whose a note is, where it was heard, and how far out it may go.

* ``of``: the principal id of the person (a list when there were several), :data:`SYSTEM` when
  nobody was behind it, :data:`UNKNOWN` for somebody she couldn't tell.
* ``heard``: one of :data:`HEARD` (in the vault a list, when notes came together).
* ``group``: which group, when it was one.
* ``ring``: how far out it may go, one name of the ordered list in ``note_rings.yaml``. The model
  chooses it, and it is checked. None, or none of these: the innermost, only the person in ``of``.
* ``between_us``: they said so. Always the innermost ring, and ``confidential: true`` beside it, by
  which :mod:`alice_speaking.outbound_privacy` knows a confidence.

A ring only ever moves inwards: in a merge the innermost wins, and an edit that would move it out is
refused (:func:`widens`). Outwards goes only by those in ``of`` (:func:`moved_out`).

Her lookups go by them (:mod:`alice_speaking.retrieval.readers`). A note without them is an old one, or was
written past the code that sets them: nobody guesses whose it is (``docs/components/note_owner.md``).
"""

from __future__ import annotations

import functools
import json
import logging
import pathlib
import re
from dataclasses import dataclass, replace
from typing import Any, Iterable, Mapping

SYSTEM = "system"
UNKNOWN = "unknown"
#: From the least company to the most.
HEARD = ("system", "alone", "game", "voice", "call", "group")
_LISTS = ("of", "heard", "group")
KEYS = (*_LISTS, "ring", "between_us", "confidential")
RINGS_FILE = pathlib.Path(__file__).with_name("note_rings.yaml")

log = logging.getLogger(__name__)

_PLAIN = re.compile(r"[A-Za-z_][\w.-]*")
_NOT_A_STRING = frozenset({"true", "false", "null", "yes", "no", "on", "off", "y", "n"})
_FIELD = re.compile(rf"^({'|'.join(KEYS)})\s*:")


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


@dataclass(frozen=True)
class Ring:
    name: str
    who: str = ""
    examples: tuple[str, ...] = ()
    also: tuple[str, ...] = ()


@functools.cache
def _rings_file() -> tuple[tuple[Ring, ...], str]:
    import yaml

    try:
        doc = yaml.safe_load(RINGS_FILE.read_text(encoding="utf-8"))
        rings = tuple(Ring(str(r["name"]), str(r["who"]), tuple(map(str, r["examples"])), tuple(map(str, r.get("also", ()))))
                      for r in doc["rings"])
        names = [r.name for r in rings]
        if rings and doc["nobody_told"] in names and len(set(names)) == len(names):
            return rings, doc["nobody_told"]
        log.error("%s doesn't hold together: every note counts as personal", RINGS_FILE)
    except (OSError, yaml.YAMLError, KeyError, TypeError):
        log.exception("%s can't be used: every note counts as personal", RINGS_FILE)
    return (Ring("personal"),), "personal"


def rings() -> tuple[Ring, ...]:
    """Innermost first."""
    return _rings_file()[0]


def _names() -> list[str]:
    return [r.name for r in rings()]


def checked_ring(raw: Any) -> str:
    """``raw`` if it is a ring, else "" (the default then holds: :attr:`NoteFields.effective_ring`)."""
    name = raw.strip().lower() if isinstance(raw, str) else ""
    return next((r.name for r in rings() if name == r.name or name in r.also), "")


def innermost(*names: str) -> str:
    return min(names, key=_names().index)


def yes(raw: Any) -> bool:
    """A mark is set, however it is written. In doubt it is."""
    return bool(raw) and str(raw).strip().lower() not in ("", "false", "no", "0", "none", "null")


def _together(a: tuple[str, ...], b: tuple[str, ...]) -> tuple[str, ...]:
    both = tuple(dict.fromkeys((*a, *b)))
    return tuple(x for x in both if x != SYSTEM) or both


@dataclass(frozen=True)
class NoteFields:
    of: tuple[str, ...] = ()
    heard: tuple[str, ...] = ()
    group: tuple[str, ...] = ()
    #: As it was given; "" if it wasn't, or isn't a ring.
    ring: str = ""
    between_us: bool = False

    def __bool__(self) -> bool:
        return self != NoteFields()

    @property
    def people(self) -> tuple[str, ...]:
        return tuple(p for p in self.of if p not in (SYSTEM, UNKNOWN))

    @property
    def effective_ring(self) -> str:
        if self.between_us:
            return rings()[0].name
        return self.ring or (rings()[0].name if self.people else _rings_file()[1])

    @property
    def personal(self) -> bool:
        return self.effective_ring == rings()[0].name

    def told(self, ring: Any = None, between_us: Any = False) -> "NoteFields":
        """With what the model says about it."""
        return replace(self, ring=checked_ring(ring), between_us=yes(between_us))

    def plus(self, other: "NoteFields") -> "NoteFields":
        """Both in one note: everybody is listed, and the innermost ring wins."""
        ring = innermost(self.effective_ring, other.effective_ring) if self.ring or other.ring else ""
        return NoteFields(*(_together(getattr(self, k), getattr(other, k)) for k in _LISTS), ring=ring,
                          between_us=self.between_us or other.between_us)

    def known_to(self, person: str, ring: str) -> bool:
        """May this person, who is in ``ring``, know it? They told it, or their ring reaches the note's."""
        if person in self.people:
            return True
        return not self.personal and innermost(ring, self.effective_ring) == ring

    def may_join(self, other: "NoteFields") -> bool:
        """May the two become one note? Not what is personal, with anything of somebody else's."""
        return bool(self.of) and set(self.of) == set(other.of) or not (self.personal or other.personal)

    def may_go_on(self, page: "NoteFields") -> bool:
        """May it, or its name, stand on ``page``? Not if it is meant for fewer people than the page is."""
        return page.may_join(self) and innermost(page.effective_ring, self.effective_ring) == page.effective_ring

    def same_ring(self, other: "NoteFields") -> bool:
        """May one of the two be made part of the other? An old note isn't in a ring yet."""
        return self.may_join(other) and bool(self) == bool(other) and self.effective_ring == other.effective_ring

    def as_dict(self) -> dict[str, Any]:
        """For a frontmatter mapping or a JSON note."""
        found = {k: getattr(self, k) for k in _LISTS if getattr(self, k)}
        out: dict[str, Any] = {k: v[0] if len(v) == 1 else list(v) for k, v in found.items()}
        if self.of or self.ring or self.between_us:
            out["ring"] = self.effective_ring
        if self.between_us:
            out.update(between_us=True, confidential=True)
        return out

    def lines(self) -> str:
        """Frontmatter lines, each with its newline; "" without fields."""
        out = ""
        for k, v in self.as_dict().items():
            if isinstance(v, list):
                v = "[" + ", ".join(map(_scalar, v)) + "]"
            out += f"{k}: {'true' if v is True else v if v[:1] == '[' else _scalar(v)}\n"
        return out

    @property
    def person(self) -> str:
        """The one person it is of. :data:`UNKNOWN` for several, nobody, or an old note."""
        return self.of[0] if len(self.of) == 1 and self.of[0] != SYSTEM else UNKNOWN


#: What a program writes when there is nobody behind it.
BY_SYSTEM = NoteFields(of=(SYSTEM,), heard=(SYSTEM,))
NOBODY_KNOWS = NoteFields(of=(UNKNOWN,), heard=(SYSTEM,))


def read(frontmatter: Mapping[str, Any]) -> NoteFields:
    marked = yes(frontmatter.get("between_us")) or yes(frontmatter.get("confidential"))
    return NoteFields(*(_values(frontmatter.get(k)) for k in _LISTS), ring=checked_ring(frontmatter.get("ring")), between_us=marked)


def whose(frontmatter: Mapping[str, Any]) -> NoteFields | None:
    """The fields of a note that says whose it is or how far out it may go. ``None`` for one that doesn't: an old one
    (also if it is only marked ``confidential``)."""
    return read(frontmatter) if any(frontmatter.get(k) for k in ("of", "ring", "between_us")) else None


def added_to(page: NoteFields, note: NoteFields) -> NoteFields:
    """What ``page`` carries once ``note`` is part of it. An old page stays without an owner: with
    only the new name on it, it would look as if it were all that person's. If it says only its ring, that
    moves inwards."""
    if not page.of and page:
        return replace(page, ring=innermost(page.effective_ring, note.effective_ring), between_us=page.between_us or note.between_us)
    return page.plus(note if note.of else replace(note, of=(UNKNOWN,))) if page.of else page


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


def _head(text: str) -> NoteFields:
    front, _rest = _frontmatter(text)
    return read(_parsed(front))


def chosen(text: str) -> tuple[str, bool]:
    """The ring and the mark a note written as a file has given itself."""
    said = _head(text)
    return said.ring, said.between_us


def _parsed(front: list[str]) -> dict[str, Any]:
    """The fields of these frontmatter lines, also as a list over several lines."""
    out: dict[str, Any] = {}
    key = ""
    for line in front:
        if m := _FIELD.match(line):
            key = m[1]
            out[key] = line[m.end():].split(" #")[0].strip().strip("\"'") if "[" not in line else line[m.end():].strip()
        elif key and line.strip().startswith("- "):
            out[key] = [*(out[key] or ()), line.strip()[2:]]
        elif line[:1].strip():
            key = ""
    return out


def widens(before: str, after: str) -> str:
    """Why the note may not be changed from ``before`` to ``after`` by anybody but those who told it,
    or "". An old note counts as :func:`_rings_file`'s ``nobody_told``."""
    old, new = _head(before), _head(after)
    if innermost(old.effective_ring, new.effective_ring) != old.effective_ring:
        return ""                                     # inwards
    if old.effective_ring != new.effective_ring:
        return f"it would move the note out from {old.effective_ring} to {new.effective_ring}"
    if old.between_us and not new.between_us:
        return "it would take off that this was said between the two of you"
    if old.personal and set(old.of) != set(new.of):
        return "it is personal, and it would become somebody else's"
    return ""


def moved_in(text: str, ring: str = "", *, between_us: bool = False) -> str:
    """The note in a ring further in. Anybody may."""
    old = _head(text)
    new = replace(old, ring=checked_ring(ring) or old.effective_ring, between_us=old.between_us or between_us)
    if innermost(old.effective_ring, new.effective_ring) != new.effective_ring:
        raise PermissionError(f"{ring} is further out than {old.effective_ring}")
    return stamped(text, new)


def who_decides(fields: NoteFields, owner: str = "") -> frozenset[str]:
    """Everybody who has to ask before it goes further out: whoever told it, and ``owner`` for what nobody in
    particular did. Empty: it can't be told who that is, so nobody can."""
    if not fields.of or UNKNOWN in fields.of or SYSTEM in fields.of and not owner:
        return frozenset()
    return frozenset((*fields.people, *((owner,) if SYSTEM in fields.of else ())))


def moved_out(text: str, ring: str, asked_by: Iterable[str], owner: str = "") -> str:
    """The note in a ring further out, no longer between us, because the person who told it asks. If
    several did, all of them (:func:`who_decides`). ``asked_by``: principal ids, from a sign-in or a turn, never from a model.
    Called by :mod:`alice_speaking.moving_out`."""
    old = _head(text)
    if not checked_ring(ring):
        raise ValueError(f"no such ring: {ring}")
    if not (needed := who_decides(old, owner)) or not needed <= set(asked_by):
        raise PermissionError("only those who told it can move it out")
    return stamped(text, replace(old, ring=checked_ring(ring), between_us=False))


def explained() -> str:
    """The rings, for a prompt or a tool's description."""
    return "\n".join(f"- {r.name}: {r.who}. For example: " + "; ".join(f'"{x}"' for x in r.examples) for r in rings())


def owner_names(mind: pathlib.Path) -> frozenset[str]:
    """How the owner may stand in ``of``: principal id and name, in lower case. Empty if it can't be
    told; the owner is then named like everybody else."""
    import yaml

    from core import people as people_file
    from core.config import personae

    try:
        name = personae.load(mind).user.name.strip().lower()
    except (OSError, ValueError):
        return frozenset()
    names = {name}
    record = people_file.at(mind)
    try:
        people = (yaml.safe_load((mind / "config" / "principals.yaml").read_text()) or {}).get("principals") or {}
        names |= {str(pid).lower() for pid, who in people.items()
                  if name in (str(pid).lower(), str((who or {}).get("display_name") or "").strip().lower())}
    except (OSError, yaml.YAMLError, AttributeError):
        pass
    owner = record.record.people.get(record.record.owner)
    return record.settle("who isn't named in notes", frozenset(names), lambda: frozenset({owner.id, owner.name.lower()}), frozenset())


_SOMEBODY = "somebody unknown"
_BETWEEN_US = "between us"
_MARK = re.compile(r" \(([^()]+)\)\s*$")


def named(fields: NoteFields, owner: frozenset[str]) -> str:
    """What goes behind a line in a daily or an existing note: `` (pat, home)``. The owner isn't named. The ring always
    is, so that the line can be told from an old one (:func:`line_fields`). "" for an old note."""
    if not fields.of and not fields.ring and not fields.between_us:
        return ""
    people = [p for p in fields.of if p != SYSTEM]
    if all(p.lower() in owner for p in people):
        people = []
    marks = [_SOMEBODY if p == UNKNOWN else p for p in people]
    return f" ({', '.join([*marks, _BETWEEN_US if fields.between_us else fields.effective_ring])})"


def line_fields(line: str, owner: str, people: frozenset[str]) -> NoteFields | None:
    """:func:`named`, read back. ``None`` for a line without such a mark. ``people``: the ids there are, for a line from
    before the ring was always named, where a name alone meant personal."""
    found = _MARK.search(line)
    if found is None:
        return None
    *names, last = found[1].split(", ")
    if last != _BETWEEN_US and not checked_ring(last):
        names, last = [*names, last], ""
        if not all(n in people or n == _SOMEBODY for n in names):
            return None                                   # brackets like any others
    of = tuple(UNKNOWN if n == _SOMEBODY else n for n in names) or (owner,)
    return NoteFields(of=of, ring=checked_ring(last), between_us=last == _BETWEEN_US)
