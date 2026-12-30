"""The files that may be played: what lies in the folders the settings name.

What somebody asks for comes from a model, so it is never used as a path. The folders are
looked through, and a request only chooses among what was found there. Hidden files are left
out, and so is a link that leads out of its folder; that is looked at again before a file is opened.

An item is what one plays from beginning to end: a folder of files (a book in chapters, an
album) or a single file. Files that lie beside folders with sound of their own are single ones.
"""
from __future__ import annotations

import os
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path

KINDS = ("books", "music", "sounds")
TYPES = {".mp3": "audio/mpeg", ".m4b": "audio/mp4", ".m4a": "audio/mp4", ".mp4": "audio/mp4", ".aac": "audio/aac",
         ".wav": "audio/wav", ".flac": "audio/flac", ".ogg": "audio/ogg", ".oga": "audio/ogg", ".opus": "audio/ogg",
         ".aif": "audio/aiff", ".aiff": "audio/aiff", ".wma": "audio/x-ms-wma"}
FRESH_S = 600.0              # so long a look around counts
MOST = 8                     # so many are named when it isn't clear which


def _number_wise(name: str) -> list[tuple[int, int, str]]:
    """Chapter 2 comes before chapter 10."""
    return [(0, int(x), "") if x.isdigit() else (1, 0, x) for x in re.split(r"(\d+)", name.lower()) if x]


def _words(text: str) -> list[str]:
    return re.findall(r"\w+", re.sub(r"['’]", "", text.lower()))


@dataclass(frozen=True)
class Item:
    kind: str
    id: str                                    # "books/Some Author/Some Title": for people and models, not a path
    files: tuple[Path, ...]
    root: Path

    @property
    def title(self) -> str:
        name = self.id.rpartition("/")[2]
        return Path(name).stem if Path(name).suffix.lower() in TYPES else name

    def file(self, n: int) -> Path:
        """To be opened now: is it still in its folder?"""
        path = self.files[n].resolve(strict=True)
        if not path.is_relative_to(self.root.resolve()) or not path.is_file():
            raise PermissionError("outside the media folders")
        return path


class Library:
    def __init__(self, folders: dict[str, list[str]]) -> None:
        self.folders = folders
        self._items: dict[str, Item] = {}
        self._looked = float("-inf")
        self._lock = threading.Lock()

    def _look(self, *, again: bool = False) -> None:
        with self._lock:
            if time.monotonic() - self._looked < (0.5 if again else FRESH_S):
                return
            found: dict[str, Item] = {}
            for kind in KINDS:
                for folder in self.folders.get(kind) or ():
                    self._look_in(kind, Path(folder).expanduser(), found)
            self._items, self._looked = found, time.monotonic()

    @staticmethod
    def _look_in(kind: str, root: Path, found: dict[str, Item]) -> None:
        if not root.is_absolute() or not root.is_dir():
            return
        home, here = root.resolve(), {}
        for at, dirs, names in os.walk(root):  # doesn't follow links to folders
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            files = [Path(at, n) for n in names if not n.startswith(".") and Path(n).suffix.lower() in TYPES]
            files = [f for f in files if not f.is_symlink() or f.resolve().is_relative_to(home)]
            if files:
                here[Path(at)] = sorted(files, key=lambda f: _number_wise(f.name))
        above = {p for at in here for p in at.parents}

        def add(name: str, files: "list[Path]") -> None:
            key = f"{kind}/{name}"
            while key in found:                # the same in two folders
                key += " (another)"
            found[key] = Item(kind, key, tuple(files), root)

        for at, files in here.items():
            whole = at != root and at not in above
            if whole:
                add(at.relative_to(root).as_posix(), files)
            if not whole or kind != "books" and len(files) > 1:      # a song of an album, too
                for f in files:
                    add(f.relative_to(root).as_posix(), [f])

    def get(self, item: str) -> Item | None:
        self._look()
        if item not in self._items:
            self._look(again=True)
        return self._items.get(item)

    def find(self, what: str, kind: str = "") -> list[Item]:
        """What is meant by these words, the best first. An item's own id finds just that."""
        if (exact := self.get(what.strip())) is not None:
            return [exact]
        want = set(_words(what)) - {"the", "a", "an", "of", "by", "and"} or set(_words(what))
        if not want:
            return []
        rated = []
        for i in self._items.values():
            if kind and i.kind != kind:
                continue
            title, all_ = set(_words(i.title)), set(_words(i.id))
            hit = len(want & all_) / len(want)
            if hit >= 0.5:
                rated.append((hit, len(want & title) / max(1, len(title)), i))
        best = max((h for h, _, _ in rated), default=0)
        rated = [r for r in rated if r[0] == best]
        rated.sort(key=lambda r: (-r[1], _number_wise(r[2].id)))
        return [i for _, _, i in rated]

    def pick(self, what: str, kind: str = "") -> tuple[Item | None, list[Item]]:
        """The one that is meant, if that is clear, and all it could be."""
        found = self.find(what, kind)
        if len(found) == 1:                    # only half of the words: better ask
            all_ = {"the", "a", "an", "of", "by", "and", *_words(found[0].id)}
            return (found[0] if what.strip() == found[0].id or all_.issuperset(_words(what)) else None), found
        want = " ".join(_words(what))
        same = [i for i in found if " ".join(_words(i.title)) == want]
        return (same[0] if len(same) == 1 else None), found

    def names(self, kind: str = "") -> list[str]:
        self._look()
        return sorted((i.id for i in self._items.values() if not kind or i.kind == kind), key=_number_wise)
