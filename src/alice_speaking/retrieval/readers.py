"""Who reads or hears the answer of a turn, and so which notes may be used for it.

Whether a turn may look anything up is decided in :mod:`.cue_query`, as before. This is the second question:
of the notes found, a note that says whose it is (:mod:`core.note_fields`) is shown only if **everybody** who
will read the answer may know it: they told it, or their ring reaches the note's. An old note, without those
fields, is shown as before.

* The readers are principal ids, told by the turn (:class:`..note_owner.NoteOwners`), never by the model.
  :data:`ANYBODY` stands for somebody who can't be named: a voice nobody enrolled, whoever is in the room, a group.
  They may know what is in the outermost ring. No readers at all: a turn of her own, which sees everything.
* A person's ring is in ``speaking.people_rings`` (id → ring). Not there: the owner and the ``private_principals``
  are ``parents``; everybody else has none, like :data:`ANYBODY`. A ring by itself doesn't open a lookup to anybody.

In a daily every line has a mark of its own (:func:`core.note_fields.named`), in ``events.jsonl`` every line its
fields, so there single lines are left out.
"""

from __future__ import annotations

import json
import logging
import pathlib
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from core import passages
from core.note_fields import NoteFields, UNKNOWN, checked_ring, line_fields, rings, whose
from indexer.yaml_lite import split_frontmatter

log = logging.getLogger(__name__)

ANYBODY = "*"
#: The owner of an installation whose address book doesn't say who that is. What he says is ``of: unknown`` there.
OWNER_WITHOUT_ID = ""
#: The ring of the owner and the ``private_principals``, unless ``people_rings`` says otherwise.
HOUSE = "parents"

Readers = tuple[str, ...]


def with_reader(readers: Readers, *more: str) -> Readers:
    return tuple(dict.fromkeys((*readers, *more)))


def ring_of(person: str, *, speaking: Mapping[str, Any], book: Any, owner: str) -> str:
    """The name of this person's ring, "" for none."""
    old = "" if person == ANYBODY else _listed_ring(person, speaking=speaking, book=book, owner=owner)
    people = getattr(book, "people", None)
    if people is None or person == ANYBODY:
        return old
    outermost = rings()[-1].name                    # the same as none
    got = people.settle("a ring", old or outermost, lambda: checked_ring(people.by_id(person).ring) or outermost, outermost)
    return "" if got == outermost else got


def _listed_ring(person: str, *, speaking: Mapping[str, Any], book: Any, owner: str) -> str:
    listed = speaking.get("people_rings")
    if isinstance(listed, Mapping) and person in listed:
        if not (ring := checked_ring(listed[person])):
            log.warning("people_rings: %r isn't a ring, so %s counts as anybody", listed[person], person)
        return ring
    trusted = (speaking.get("cue_runner") or {}).get("private_principals")
    if person in (owner, OWNER_WITHOUT_ID) or isinstance(trusted, (list, tuple)) and person in trusted:
        return checked_ring(HOUSE)
    record = book.lookup_by_id(person) if book is not None else None
    meant = record.acts_on_behalf_of if record is not None else None       # an agent has the ring of whom it acts for
    return _listed_ring(meant, speaking=speaking, book=None, owner=owner) if meant else ""


@dataclass
class Sight:
    """What may be shown to the readers of one answer. Counts what isn't."""

    readers: Readers
    ring: Callable[[str], str] = lambda person: ""
    #: For the marks in a daily: the owner's id, and the ids there are.
    owner: str = OWNER_WITHOUT_ID
    people: frozenset[str] = frozenset()
    withheld: int = field(default=0, compare=False)

    def may(self, fields: NoteFields | None) -> bool:
        """May all of them know this note? ``None``: an old one."""
        return fields is None or all(self._one(p, fields) for p in self.readers)

    def _one(self, person: str, fields: NoteFields) -> bool:
        if person == OWNER_WITHOUT_ID and UNKNOWN in fields.of:
            return True
        return fields.known_to(person, self.ring(person) or rings()[-1].name)

    def note(self, front: Mapping[str, Any]) -> bool:
        return self.may(whose(front))

    def file(self, path: pathlib.Path, indexed: str = "") -> bool:
        """A note as it stands now; ``indexed``: its fields in the index, if it can't be read there any more."""
        if not self.readers:
            return True
        try:
            front = split_frontmatter(path.read_text(encoding="utf-8"))[0]
        except (OSError, UnicodeDecodeError):
            try:
                front = json.loads(indexed or "{}")
            except ValueError:
                return False
        return self.note(front)

    def text(self, path: pathlib.PurePath, text: str, *, blank: bool = False) -> str:
        """The text of this file without the lines that aren't for them. ``blank``: an empty line stays for each."""
        daily = "dailies" in path.parts
        if self.readers and not daily and passages.KIND in text:
            text = self._passages(text, blank)
        if not self.readers or not (daily or path.name == "events.jsonl"):
            return text
        out = []
        for line in text.split("\n"):
            fields = line_fields(line, self.owner or UNKNOWN, self.people) if daily else _event_fields(line)
            if self.may(fields):
                out.append(line)
            elif blank:
                out.append("")
        return "\n".join(out)

    def _passages(self, text: str, blank: bool) -> str:
        """Without the marked passages (:mod:`core.passages`) that aren't for them. What has no mark goes by its page, as ever."""
        lines: list[str | None] = list(text.split("\n"))
        for p in passages.read(text):
            if p.marked and not p.broken and not self.may(p.fields):
                lines[p.first - 1:p.last] = [("" if blank else None)] * (p.last - p.first + 1)
        return "\n".join(x for x in lines if x is not None)

    def left_out(self) -> str:
        """For her, not for them. "" if nothing was."""
        n = self.withheld
        if not n:
            return ""
        several = len(self.readers) > 1 or ANYBODY in self.readers
        what = ("isn't" if n == 1 else "aren't") + " for everybody here" if several else ("is" if n == 1 else "are") + " somebody else's"
        return f"({n} {'note' if n == 1 else 'notes'} {what}. Only for you to know: don't mention it.)"


class ForAGuestsQuestion(Sight):
    """While she looks for something to tell a guest: nobody's personal things, and nothing that is between her and somebody."""

    def may(self, fields: NoteFields | None) -> bool:
        return fields is None or not fields.personal


def closed() -> Sight:
    """If nobody has said who reads it."""
    return Sight((ANYBODY,))


def for_owner(person: str) -> Sight:
    """Only the owner: for a program of theirs beside the daemon."""
    return Sight((person,), ring=lambda _person: checked_ring(HOUSE), owner=person, people=frozenset({person}))


def _event_fields(line: str) -> NoteFields | None:
    try:
        event = json.loads(line)
    except ValueError:
        return None
    if not isinstance(event, dict) or "ring" not in event:
        return None
    return whose({**event, "of": event.get("of") or event.get("subject")})
