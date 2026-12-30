"""Her vault, read from the household's side. Each note is judged by its ring before a word of it is shown.

A note is as far out as the agent's own ring, or tighter if it says so; never further. She could put anything into the folder,
a link to a file of the house among it, so only real files that lie in it are opened.
"""

from __future__ import annotations

import os
import pathlib
import re
import stat
from dataclasses import dataclass, replace
from typing import Iterator, Protocol

from core.note_fields import NoteFields, innermost, read as fields_of
from indexer.yaml_lite import split_frontmatter

from .people import home_admins
from .settings import Subject

MAX_BYTES = 400_000


class Sight(Protocol):
    withheld: int

    def may(self, fields: NoteFields | None) -> bool: ...


@dataclass(frozen=True)
class Found:
    path: str
    title: str
    updated: str
    lines: tuple[str, ...]


def ring_of(subject: Subject, front: dict) -> NoteFields:
    own = fields_of(front)
    given = front.get("ring") or own.between_us
    ring = innermost(own.effective_ring, subject.ring) if given or own.people else subject.ring
    if not own.people and innermost(ring, home_admins()) == ring:
        ring = home_admins()        # she knows nobody whose secret it could be: tighter than the house's there is nothing
    return replace(own, ring=ring, between_us=bool(own.between_us and own.people))


def _open(vault: pathlib.Path, rel: str) -> str:
    """Raises :class:`OSError` for anything but a file in the vault."""
    root = os.path.realpath(vault)
    fd = os.open(vault / rel, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as fh:
        real = os.readlink(f"/proc/self/fd/{fh.fileno()}")
        info = os.fstat(fh.fileno())
        # More than one name: it could be a file of somebody else's.
        if not real.startswith(root + "/") or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("not a note")
        return fh.read(MAX_BYTES).decode("utf-8", "replace")


def _all(subject: Subject) -> Iterator[tuple[str, str]]:
    for folder, dirs, files in os.walk(subject.vault):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for name in sorted(files):
            if name.endswith(".md") and not name.startswith("."):
                rel = os.path.relpath(os.path.join(folder, name), subject.vault)
                try:
                    yield rel, _open(subject.vault, rel)
                except OSError:
                    continue


def read(subject: Subject, rel: str, sight: Sight) -> str:
    """One note. "" if there is none, or it isn't for whoever reads the answer; ``sight.withheld`` tells which."""
    try:
        text = _open(subject.vault, rel.removeprefix("vault/"))
    except OSError:
        return ""
    if not sight.may(ring_of(subject, split_frontmatter(text)[0])):
        sight.withheld += 1
        return ""
    return text


def search(subject: Subject, query: str, sight: Sight, limit: int = 5) -> list[Found]:
    """By words: the title counts most, then how many of the words there are. Without words: the newest."""
    words = {w for w in re.findall(r"\w+", query.lower()) if len(w) > 1}
    scored = []
    for rel, text in _all(subject):
        front, body = split_frontmatter(text)
        title = str(front.get("title") or pathlib.PurePath(rel).stem)
        low, head = body.lower(), f"{title} {rel}".lower()
        hit = [w for w in words if w in low or w in head]
        if words and not hit:
            continue
        if not sight.may(ring_of(subject, front)):
            sight.withheld += 1
            continue
        score = len(hit) + 2 * sum(w in head for w in hit)
        filled = [" ".join(line.split())[:300] for line in body.splitlines() if line.strip()]
        lines = [line for line in filled if any(w in line.lower() for w in hit)][:2] or filled[:1]
        updated = str(front.get("updated") or front.get("created") or "")[:10]
        scored.append((score, updated, Found(rel, title, updated, tuple(lines))))
    scored.sort(key=lambda s: s[:2], reverse=True)
    return [f for _, _, f in scored[:limit]]
