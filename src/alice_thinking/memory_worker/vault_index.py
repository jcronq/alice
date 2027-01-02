"""The whole vault, read once per run of the memory worker.

Every question grooming asks (who links to this note, which notes name that word, whose slug is
taken) used to read all files again, often once per note: 29 GB in ten minutes on a vault of 7,700
notes, and no run came to its end. Now one :class:`VaultIndex` is made at the start and handed on.

It is for *finding*. Whoever changes a note reads it again from disk under its lock, writes, and then
says so with :meth:`VaultIndex.refresh`; the questions after that are answered from the new state.
Something another program writes meanwhile is seen in the next run.

The pages of the second folder (:mod:`indexer.folders`) are read too: their links count, and links to them
are not broken. Going through the index gives only the notes of the vault itself, which are those grooming
may change; :meth:`VaultIndex.everywhere` gives all.
"""

from __future__ import annotations

import pathlib
import re
from collections import defaultdict
from functools import cached_property
from typing import Any, Callable, Iterable, Iterator, Optional

from indexer import folders
from indexer.yaml_lite import _strip_code, split_frontmatter

WIKILINK_RE = re.compile(r"\[\[([^\]|#]+?)(?:#[^\]|]*)?(?:\|[^\]]*)?\]\]")


def _targets(text: str) -> list[str]:
    """What the links in ``text`` name, without folder, as written."""
    return [m.group(1).strip().rsplit("/", 1)[-1] for m in WIKILINK_RE.finditer(text)]


class Note:
    """One file as it was when it was read. What is asked for is worked out once."""

    def __init__(self, path: pathlib.Path, rel: str, raw: bytes) -> None:
        self.path, self.rel, self.raw = path, rel, raw
        #: In the second folder: to be read, not to be changed.
        self.elsewhere = rel.startswith("../")
        #: Below the folder it is in.
        self.parts: tuple[str, ...] = tuple(rel.split("/")[2 if self.elsewhere else 0:])
        self.fm, body = split_frontmatter(self.text)
        #: Links in the body, code left out.
        self.links: tuple[str, ...] = tuple(_targets(_strip_code(body))) if "[[" in body else ()
        #: Links in the body, those in code too.
        self.raw_links: frozenset[str] = frozenset(_targets(body)) if "[[" in body else frozenset()

    @property
    def text(self) -> str:
        return self.raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")

    @property
    def body(self) -> str:
        return split_frontmatter(self.text)[1]

    @property
    def stem(self) -> str:
        return self.path.stem

    @property
    def hidden(self) -> bool:
        return any(part.startswith(".") for part in self.parts)

    @property
    def slug(self) -> str:
        """What links call it: ``slug:`` if it has one, else the file's name."""
        raw = self.fm.get("slug")
        return raw.strip() if isinstance(raw, str) and raw.strip() else self.stem

    @cached_property
    def all_links(self) -> frozenset[str]:
        """In lower case: what the body names anywhere, and what the frontmatter does."""
        out = {t.lower() for t in self.raw_links}
        for value in self.fm.values():
            for item in value if isinstance(value, list) else (value,):
                if isinstance(item, str) and "[[" in item:
                    out.update(t.lower() for t in _targets(item))
        return frozenset(out)

    @cached_property
    def text_links(self) -> frozenset[str]:
        """In lower case: what the whole file names, frontmatter too, code left out."""
        return frozenset(t.lower() for t in _targets(_strip_code(self.text))) if b"[[" in self.raw else frozenset()


class VaultIndex:
    def __init__(self, vault: pathlib.Path) -> None:
        self.vault = vault
        self._notes: dict[str, Note] = {}
        self._made: dict[Any, Any] = {}
        for root in (vault, folders.second_of(vault)):
            if root is not None and root.is_dir():
                for path in root.rglob("*.md"):
                    self._read(path)

    def _read(self, path: pathlib.Path) -> None:
        rel = folders.rel(path, self.vault)
        self._notes.pop(rel, None)
        try:
            self._notes[rel] = Note(path, rel, path.read_bytes())
        except (OSError, UnicodeDecodeError):
            pass                                  # gone, or no text: not a note anybody can link from

    def refresh(self, *paths: pathlib.Path) -> None:
        """These files were written, moved or deleted."""
        for path in paths:
            self._read(path)
        if paths:
            self._made.clear()

    def __iter__(self) -> Iterator[Note]:
        """The vault's own notes, by path, so that a run that breaks off can be repeated."""
        return iter(self.once("own", lambda: [n for n in self.everywhere() if not n.elsewhere]))

    def everywhere(self) -> list[Note]:
        """Those of the second folder too, after the vault's own."""
        return self.once("sorted", lambda: sorted(self._notes.values(), key=lambda n: (n.elsewhere, n.path)))

    def __len__(self) -> int:
        return sum(1 for _ in self)

    def get(self, path: pathlib.Path) -> Optional[Note]:
        return self._notes.get(folders.rel(path, self.vault))

    def once(self, key: Any, make: Callable[[], Any]) -> Any:
        """What ``make`` finds, kept until a note changes."""
        if key not in self._made:
            self._made[key] = make()
        return self._made[key]

    def inbound(
        self,
        name: str,
        links: Callable[[Note], Iterable[str]],
        among: Callable[[Note], bool] = lambda _n: True,
    ) -> dict[str, set[str]]:
        """``{what is named: {rel path of who names it}}``. ``name`` says which question it is."""

        def make() -> dict[str, set[str]]:
            out: dict[str, set[str]] = defaultdict(set)
            for note in self._notes.values():
                if among(note):
                    for target in links(note):
                        if target:
                            out[target].add(note.rel)
            return dict(out)

        return self.once(("inbound", name), make)

    def all_links_degree(self, path: pathlib.Path) -> int:
        """How many other notes link to ``path``, from body or frontmatter."""
        note = self.get(path)
        by = self.inbound("all", lambda n: n.all_links, lambda n: not n.hidden)
        return len(by.get(path.stem.lower(), set()) - ({note.rel} if note else set()))

    def stems(self) -> dict[str, pathlib.Path]:
        """``{file name in lower case: a file of that name}``, hidden folders too. The vault's own comes first."""
        return self.once("stems", lambda: {n.stem.lower(): n.path for n in reversed(self.everywhere())})

    def names(self) -> frozenset[str]:
        """In lower case, all a link may call a note: file name, ``slug:``, ``aliases:``; and the canvases."""

        def make() -> frozenset[str]:
            out = {p.stem.lower() for root in (self.vault, folders.second_of(self.vault)) if root is not None for p in root.rglob("*.canvas")}
            out |= {f"{stem}.canvas" for stem in out}
            for note in self._notes.values():
                aliases = note.fm.get("aliases") or []
                out |= {note.stem.lower(), note.slug.lower()}
                out |= {str(a).strip().lower() for a in (aliases if isinstance(aliases, list) else [aliases]) if a}
            return frozenset(out)

        return self.once("names", make)

    def saying(self, needle: str) -> list[Note]:
        """The notes that have ``needle`` in them, by path, those of the second folder too."""
        raw = needle.encode()
        return [n for n in self.everywhere() if raw in n.raw]

    def named_elsewhere(self, note: Note) -> bool:
        """Does a page of the second folder link to it? Those links can't be changed."""
        return note.stem.lower() in self.inbound("elsewhere", lambda n: n.all_links, lambda n: n.elsewhere)


def of(vault: pathlib.Path, index: Optional[VaultIndex]) -> VaultIndex:
    """``index``, or a new one for whoever asks a single question."""
    return index if index is not None else VaultIndex(vault)
