"""Where a stopped message has its content from, as far as the code can tell.

The owner may read what was stopped, unless it rests on something another person told
her in confidence: in a private chat or call, or in a note marked as such. Compared are
the words of the message with who said them where: the running turn, the turn log, the
console's chat logs, his settings, the notes she has read. Told in other words, a
confidence isn't recognised that way; docs/components/outbound_privacy.md says more.
Everything here stays in memory, and nothing of it says who told her.
"""

from __future__ import annotations

import contextlib
import itertools
import json
import os
import pathlib
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Optional

from core import secret_net
from indexer import folders

from ..call_answer import SAID
from .rules import plain

#: It may be shown; it rests on a confidence; the code can't tell.
SHOWN, CONFIDENCE, UNKNOWN = "shown", "confidence", "unknown"

#: Of each log, from the end: about a month of turns.
READ_BYTES = 4 << 20
#: Lines of a console chat that are read as one.
_TOGETHER = 3

#: As many as ``read_memory`` lists for a pattern.
_MATCHES = 40

_NUMBER = re.compile(r"\+?\d(?:[ ().-]{0,2}\d){6,}")
_WORD = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+|\w+")
#: Words that say nothing about where something comes from.
_COMMON = frozenset("""
about above after again all also always and another any anybody anyone anything are aren around ask asked away back
because been before being both but can cannot come could couldn day did didn does doesn doing don done down each either
else even ever every everybody everyone everything few for from get gets getting give goes going gone good got had has
hasn have haven having hello her here hers hey him his how into isn its just know last later least less let like little
look lot made make many may maybe mean might more most much must need never new next nobody none not nothing now off
okay once one only other our out over own perhaps please put quite rather really right said same say says see seem
shall she should shouldn since some somebody someone something soon still such sure take tell than thank thanks that
the their them then there these they thing things think this those though through till time today told tomorrow tonight
too turn turned two under until upon use used very want wants was wasn way well were what when where whether which while
who whole whose why will with without won would wouldn yes yesterday yet you your yours
""".split())
_MARKS = frozenset({"confidential", "in-confidence"})


@dataclass(frozen=True)
class Turn:
    """The running turn, noted down when the check begins: others may join it later."""

    #: He began it, alone or in a group.
    his: bool = False
    #: Somebody else is, or was, alone with her in it.
    others: bool = False
    #: What was said in it.
    said: tuple[str, ...] = ()
    #: In a group, where nothing is told in confidence.
    group: bool = False
    #: Notes she has read, in this turn and lately.
    notes: tuple[str, ...] = ()
    #: It came from another agent, not from a person.
    peer: bool = False
    #: She knows something in it that was said in private and is written down nowhere.
    hidden: bool = False


@dataclass
class Told:
    """The words of everything on record, by who has heard it already."""

    #: Said by or to the owner, said in a group, or one of his settings.
    his: list[frozenset[str]] = field(default_factory=list)
    #: Said in private with somebody else, or in a note marked as a confidence.
    theirs: list[frozenset[str]] = field(default_factory=list)
    #: Said, but it isn't known by whom.
    unsure: list[frozenset[str]] = field(default_factory=list)
    #: Said by or to another agent. A machine tells no confidences; but the owner hasn't heard it.
    peers: list[frozenset[str]] = field(default_factory=list)
    #: Somebody else, or nobody knows who, has said something in private of which the records only
    #: have the marker (:data:`..call_answer.SAID`). It may be what the message rests on.
    hidden: bool = False

    def add(self, to: list[frozenset[str]], *texts: Any) -> None:
        """The marker is no word of anybody's."""
        text = "\n".join(str(t or "") for t in texts)
        self.hidden |= SAID in text and to is not self.his and to is not self.peers
        to.append(words(text.replace(SAID, " ")))


def _stem(word: str) -> str:
    for end in ("ing", "ed", "es", "s", "e"):
        if word.endswith(end) and len(word) - len(end) >= 3:
            return word[: -len(end)]
    return word


def words(text: Any) -> frozenset[str]:
    """What is telling in ``text``: no small words; a number is one, however it is written. Nor what
    stands where a password was cut out: it is nobody's word, and no confidence."""
    text = plain(str(text or "").replace(secret_net.MARK, " ")).lower()
    numbers = {re.sub(r"\D", "", m)[-10:] for m in _NUMBER.findall(text)}
    rest = _NUMBER.sub(" ", text).replace("_", " ")
    return frozenset(numbers | {
        w if "@" in w else _stem(w) for w in _WORD.findall(rest) if len(w) > 2 and w not in _COMMON})


def _weight(found: Iterable[str]) -> int:
    """A phone number or an address says as much as two words."""
    return sum(2 if "@" in w or (w.isdigit() and len(w) > 6) else 1 for w in found)


def covers(new: str, old: str) -> bool:
    """Does ``new`` say at least half of what ``old`` does?"""
    was = words(old)
    return _weight(was) >= 2 and 2 * _weight(was & words(new)) >= _weight(was)


def decide(message: str, told: Told, turn: Turn, *, whose: str = "unclear", names: frozenset[str] = frozenset(),
           house: bool = False, copied: bool = False) -> str:
    """:data:`SHOWN`, :data:`CONFIDENCE` or :data:`UNKNOWN`.

    ``whose``: the checker's opinion, which only counts where no record speaks against it.
    ``names``: words that are people's names; that somebody was mentioned says nothing.
    ``house``: how a house and its devices are set up. ``copied``: it repeats words of a
    private call or text conversation, of which no record says whose it was."""
    said = words(message) - names
    need = min(2, _weight(said))
    his = {found for s in told.his if (found := said & s)}
    peers = {found for s in told.peers if (found := said & s)}

    def news(segments: list[frozenset[str]], heard: set[frozenset[str]]) -> int:
        """How much of what stands in one of them isn't in one place of ``heard``."""
        most = 0
        for s in {found for s in segments if (found := said & s)}:
            if s not in heard:
                most = max(most, min((_weight(s - h) for h in heard), default=_weight(s)))
            if most >= need:
                break
        return most

    private = news(told.theirs, his)
    if private and private >= need:
        return CONFIDENCE
    if turn.hidden:
        return CONFIDENCE if turn.others else UNKNOWN
    if house:
        return SHOWN
    known = frozenset().union(*(h for h in his if _weight(h) >= need))
    if turn.others:
        return SHOWN if said and known == said else CONFIDENCE
    # What an agent has said and gets to hear again, or somebody else does, needs no other source.
    explained = known.union(*(p for p in peers if _weight(p) >= need))
    if told.hidden and explained != said:
        return UNKNOWN
    if whose == "owner":
        return SHOWN
    if copied or news(told.theirs, his | peers) or news(told.unsure, his | peers):
        return UNKNOWN
    if turn.his or (said and 2 * _weight(explained) >= _weight(said)):
        return SHOWN
    return UNKNOWN


# -- the records -------------------------------------------------------------------


def _rows(path: pathlib.Path) -> list[dict[str, Any]]:
    """The end of a log. One that isn't there is empty; one that can't be read raises."""
    try:
        with open(path, "rb") as f:
            start = max(0, f.seek(0, os.SEEK_END) - READ_BYTES)
            f.seek(start)
            lines = f.read().split(b"\n")[1 if start else 0:]
    except FileNotFoundError:
        return []
    out = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def _settings(value: Any, path: str = "") -> Iterable[str]:
    """Each setting as one text: its name and what it is set to."""
    if isinstance(value, Mapping):
        for key, v in value.items():
            yield from _settings(v, f"{path} {key}")
    elif isinstance(value, (list, tuple)):
        yield f"{path} {' '.join(v for v in value if isinstance(v, str))}"
        for v in value:
            if isinstance(v, Mapping):
                yield from _settings(v, path)
    else:
        yield f"{path} {value if isinstance(value, str) else ''}"


def _confidence(path: pathlib.Path) -> Optional[str]:
    """The text of a note marked ``confidential: true`` or tagged ``in-confidence``."""
    import yaml

    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return None
    m = re.match(r"---\n(.*?)\n---\n", text, re.S)
    if m is None:
        return None
    try:
        head = yaml.safe_load(m[1])
    except yaml.YAMLError:
        # Not readable as YAML: rather one hidden too many.
        return text[m.end():] if any(mark in m[1].lower() for mark in _MARKS) else None
    if not isinstance(head, dict):
        return None
    tags: set[str] = set()
    for key in ("tag", "tags"):
        value = head.get(key)
        tags |= {str(t).strip().lstrip("#").lower() for t in (value if isinstance(value, list) else str(value or "").split(","))}
    return text[m.end():] if head.get("confidential") is True or tags & _MARKS else None


def _note_paths(read: Iterable[str], slugs: set[str], mind: pathlib.Path) -> set[pathlib.Path]:
    out = set()
    root = mind.resolve()
    for name in set(read):
        # A path, or a pattern as ``read_memory`` takes it.
        found: list[pathlib.Path] = [pathlib.Path(name)] if os.path.isabs(name) else []
        for folder in (root, *folders.places(root / folders.MAIN), root / "memory") if not found else ():
            with contextlib.suppress(ValueError):
                found += itertools.islice(folder.glob(name), _MATCHES)
        out.update(p for f in found if (p := f.resolve()).suffix == ".md" and p.is_relative_to(root) and p.is_file())
    if slugs:       # the lookup's records have only the file's name
        for place in folders.places(root / folders.MAIN):
            for folder, _dirs, files in os.walk(place):
                out.update(pathlib.Path(folder, f) for f in files if f.endswith(".md") and f[:-3] in slugs)
    return out


def gather(turn: Turn, *, chat: Iterable[str], people: Mapping[str, Optional[bool]], turn_log: pathlib.Path,
           chats: Iterable[tuple[pathlib.Path, bool]], settings: Any, mind: Optional[pathlib.Path],
           agents: frozenset[str] = frozenset()) -> Told:
    """Read the records; blocking.

    ``chat``: what was said in the group the message was for. ``people``: address →
    is it the owner's (``None``: two people have it). ``agents``: names and addresses of other agents. ``chats``: console logs, and
    whether it is his."""
    told = Told()
    told.his += [words(t) for t in (*chat, *_settings(settings or {}))]
    here = (told.his if turn.group or (turn.his and not turn.others) else told.theirs if turn.others
            else told.peers if turn.peer else told.unsure)
    for t in turn.said:
        told.add(here, t)
    slugs: set[str] = set()
    for row in _rows(turn_log):
        sender = str(row.get("sender_number") or "")
        whose = True if row.get("channel") == "group" else people.get(sender)
        to = told.peers if sender in agents else told.unsure if whose is None else told.his if whose else told.theirs
        told.add(to, row.get("inbound"), row.get("outbound"))
        slugs |= {str(c["slug"]) for c in row.get("vault_candidates") or () if isinstance(c, dict) and c.get("slug")}
    for path, own in chats:
        to, lines = told.his if own else told.theirs, []
        for r in _rows(path):
            told.add(to, r.get("text"))
            lines.append(to.pop())
        to += [frozenset().union(*lines[i:i + _TOGETHER]) for i in range(max(1, len(lines) - _TOGETHER + 1))]
    if mind is not None:
        for note in _note_paths(turn.notes, slugs, mind):
            text = _confidence(note)
            told.theirs += [words(part) for part in re.split(r"\n\s*\n", text or "")]
    return told
