"""Where the notes are: the one place that knows the folders.

``cortex-memory`` holds what she looks things up in. ``cortex-memory-research``, beside it, holds the pages in which
she studies her own memory: thinking searches and writes there, the everyday lookup doesn't go there. Links go
by a page's name, so a page is linked the same wherever it is. Grooming changes only the first folder.

An installation without the second folder works as if there were no such thing; as soon as it is there, it is used.

Needs nothing but the standard library (:mod:`indexer.build_index` also runs as a plain script).
"""

from __future__ import annotations

import os
from pathlib import Path

MAIN = "cortex-memory"
SECOND = "cortex-memory-research"


def places(path: Path) -> list[Path]:
    """``path``, somewhere in the first folder, and the same place in the second one if that exists."""
    parts = Path(path).parts
    if MAIN not in parts:
        return [path]
    at = len(parts) - 1 - parts[::-1].index(MAIN)
    twin = Path(*parts[:at], SECOND, *parts[at + 1:])
    return [path, twin] if twin.exists() else [path]


def find(path: Path) -> Path | None:
    """The file ``path``, or the one of that name in the same place in the second folder."""
    return next((p for p in places(path) if p.is_file()), None)


def second_of(vault: Path) -> Path | None:
    """The second folder that belongs to the vault ``vault``."""
    return next((p for p in places(vault)[1:] if p.is_dir()), None)


def rel(path: Path, vault: Path) -> str:
    """How ``path`` is named seen from ``vault``: ``research/a.md``, or
    ``../cortex-memory-research/research/a.md``, so that ``vault / rel`` is always the file."""
    try:
        return path.relative_to(vault).as_posix()
    except ValueError:
        return Path(os.path.relpath(path, vault)).as_posix()


def second_index(db: Path) -> Path:
    """The search index of the second folder: ``cortex-index.db`` → ``cortex-research-index.db``."""
    return db.with_name(f"{db.stem.removesuffix('index')}research-index{db.suffix}")


def self_study(mind: Path) -> Path:
    """Where a new page about her own memory goes."""
    return places(mind / MAIN)[-1] / "research"


def home_id(name: str) -> str:
    """A page's path below the mind as it was before it moved out of the first folder."""
    return MAIN + name[len(SECOND):] if name.startswith(SECOND + "/") else name
