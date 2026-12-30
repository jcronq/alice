"""The notes a person may see, as a folder of their own that a command can search.

The kernel knows folders and not what stands in a note, so these are copies, brought up to date when a turn begins. Only what says who may
know it is there (:mod:`core.note_fields`): an old note without a ring isn't, though ``search_notes`` still finds it. In a daily and in
``events.jsonl`` every line has its own mark, and the lines without one are left out.
"""

from __future__ import annotations

import json
import logging
import os
import pathlib
from typing import Any, Iterator

from core.note_fields import UNKNOWN, NoteFields, line_fields, whose
from indexer.yaml_lite import split_frontmatter

from ..retrieval.readers import Sight, _event_fields

log = logging.getLogger(__name__)

VAULT, EVENTS = "cortex-memory", "memory/events.jsonl"
_VERSION = 1


def _known(sight: Sight, fields: NoteFields | None) -> bool:
    return fields is not None and bool(sight.readers) and sight.may(fields)


def _seen(path: str, name: str, sight: Sight) -> str | None:
    text, rel = pathlib.Path(path).read_text(encoding="utf-8"), pathlib.PurePath(name)
    if rel.name == "events.jsonl":
        return "".join(f"{line}\n" for line in text.split("\n") if line and _known(sight, _event_fields(line))) or None
    if "dailies" in rel.parts:
        lines = [line for line in text.split("\n") if _known(sight, line_fields(line, sight.owner or UNKNOWN, sight.people))]
        return "\n".join(lines) + "\n" if lines else None
    return text if _known(sight, whose(split_frontmatter(text)[0])) else None


def _notes(mind: pathlib.Path) -> Iterator[tuple[str, str, os.stat_result]]:
    """Path, name in the view, and its state. Thousands of them before each turn, so without a path object for each."""
    left = [(str(mind / VAULT), "")]
    while left:
        folder, below = left.pop()
        with os.scandir(folder) as entries:
            for e in entries:
                if e.name.startswith("."):
                    continue
                if e.is_dir(follow_symlinks=False):              # links aren't followed
                    left.append((e.path, f"{below}{e.name}/"))
                elif e.name.endswith(".md") and e.is_file(follow_symlinks=False):
                    yield e.path, below + e.name, e.stat(follow_symlinks=False)
    if (events := mind / EVENTS).is_file():
        yield str(events), "events.jsonl", events.stat()


def bring_up_to_date(mind: pathlib.Path, view: pathlib.Path, kept: pathlib.Path, sight: Sight) -> int:
    """``view``: what the box shows. ``kept``: what is remembered of it, outside. How many notes are in it.

    ``sight`` must be for the one person alone. If their ring has changed everything is looked at again."""
    who = json.dumps([_VERSION, sight.readers, [sight.ring(p) for p in sight.readers], sight.owner, sorted(sight.people)])
    try:
        old = json.loads(kept.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        old = {}
    before: dict[str, Any] = old["notes"] if old.get("who") == who else {}
    now: dict[str, list[Any]] = {}
    changed = not before
    for path, rel, st in _notes(mind) if (mind / VAULT).is_dir() else ():
        try:
            stamp = [st.st_mtime_ns, st.st_size, st.st_ino]
            if (was := before.get(rel)) is not None and was[0] == stamp:
                now[rel] = was
                continue
            changed = True
            text = _seen(path, rel, sight)
        except (OSError, ValueError) as exc:                      # can't be told: not in it
            log.debug("a note isn't in the view: %s", type(exc).__name__)
            continue
        if text is not None:
            there = view / rel
            there.parent.mkdir(parents=True, exist_ok=True)
            tmp = there.with_name(f".{there.name}.new")
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, there)
        now[rel] = [stamp, text is not None]
    keep = {rel for rel, (_, shown) in now.items() if shown}
    if not changed and len(now) == len(before):
        return len(keep)
    for folder, _folders, names in os.walk(view, topdown=False):
        for name in names:
            path = pathlib.Path(folder, name)
            if str(path.relative_to(view)) not in keep:
                path.unlink(missing_ok=True)
        if folder != str(view) and not os.listdir(folder):
            os.rmdir(folder)
    tmp = kept.with_suffix(".tmp")
    tmp.write_text(json.dumps({"who": who, "notes": now}), encoding="utf-8")
    os.replace(tmp, kept)
    return len(keep)


__all__ = ["bring_up_to_date"]
