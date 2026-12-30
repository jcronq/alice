"""Filing a note into the vault so that its ring stays with it (:mod:`core.passages`).

Both who file use this: the memory worker calls it, thinking runs it as a command and is checked afterwards
(:class:`Watch`). Off unless ``memory_worker.mark_passages`` is ``true`` in ``alice.config.json``; then everything is
filed as before.
"""

from __future__ import annotations

import argparse
import datetime
import json
import logging
import pathlib
import re
import sys
import time
from dataclasses import replace
from typing import Any, Mapping, Optional

from core import note_fields, passages
from core.kernel import NullHandler
from core.note_fields import NoteFields, SYSTEM, UNKNOWN
from indexer.yaml_lite import split_frontmatter

from . import vault_lock

log = logging.getLogger(__name__)

SETTING = "mark_passages"
#: In a page made from one note: which.
FROM = "filed_from"
#: What a page gets that says nothing of itself, and what thinking added on its own.
HOUSE = NoteFields(of=(SYSTEM,), ring="parents")


def on(mind: pathlib.Path) -> bool:
    try:
        section = json.loads((mind / "config" / "alice.config.json").read_text(encoding="utf-8")).get("memory_worker")
        return isinstance(section, dict) and section.get(SETTING) is True
    except (OSError, ValueError, AttributeError):
        return False


def _day(fm: Mapping[str, Any]) -> str:
    """The day it was told."""
    found = re.match(r"\d{4}-\d\d-\d\d", str(fm.get("created") or fm.get("date") or ""))
    return found[0] if found else datetime.date.today().isoformat()


def added(page: str, body: str, fm: Mapping[str, Any], note: str) -> str:
    """``page`` with the note as a passage at its end. What the page says of itself stays as it is."""
    fields = note_fields.read(fm)
    text = passages.block(body, fields if fields else HOUSE, day=_day(fm), note=pathlib.PurePath(note).stem)
    return f"{page.rstrip()}\n\n## Update {datetime.date.today().isoformat()}\n\n{text}"


def behind(mind: pathlib.Path, fields: NoteFields) -> str:
    """What goes behind a line of a daily: always a name and a ring, so that no words of the line can pass for it."""
    if not on(mind):
        return note_fields.named(fields, note_fields.owner_names(mind))
    fields = fields if fields else HOUSE
    return note_fields.named(replace(fields, of=tuple("somebody" if p == SYSTEM else p for p in fields.of or (UNKNOWN,))),
                             frozenset()).replace("(somebody, ", f"({SYSTEM}, ")


# -- what thinking does itself --------------------------------------------------------

TOLD = """

## Filing with rings (this wins over what stands above about adding to a page and about new notes)

What you add to an existing page, or a new page made from one note, goes in with this command, never by hand. It puts the mark around the passage that says who told it and how far out it may go, `> [!told] …`:

    python3 -m alice_thinking.filing ~/alice-mind/inner/notes/<note>.md --page <slug>
    python3 -m alice_thinking.filing ~/alice-mind/inner/notes/<note>.md --new <folder>/<slug> --title "<title>"

`--text "…"` files your own words about that note instead of the note's. Run it before you move the note to `.consumed/`.
Never write, change, move or remove a `[!told]` line, nor its `>`. Behind a line in a daily always a name and the ring: `(pat, home)`, `(system, contributors)`. Code checks each page you have changed when you are done: whatever it can't trace to a note is closed to everybody outside the house."""


def file(mind: pathlib.Path, note: pathlib.Path, *, page: str = "", new: str = "", title: str = "", text: str = "") -> pathlib.Path:
    """Returns the page it stands on: what is personal goes on one of its own beside a page of others."""
    fm, body = split_frontmatter(note.read_text(encoding="utf-8"))
    body, fields = (text or body).strip(), note_fields.read(fm) or HOUSE
    vault = (mind / "cortex-memory").resolve()
    if page:
        found = [p for p in vault.rglob(f"{pathlib.PurePath(page).stem}.md") if not any(x.startswith(".") for x in p.relative_to(vault).parts)]
        if len(found) != 1:
            raise LookupError(f"{len(found)} pages are called {page}")
        with vault_lock.acquire(found[0], mode=vault_lock.LockMode.EXCLUSIVE):
            there = found[0].read_text(encoding="utf-8")
            if (passages.page_fields(there) or NoteFields()).may_join(fields):
                found[0].write_text(added(there, body, fm, note.name), encoding="utf-8")
                return found[0]
        new, body = f"{found[0].parent.relative_to(vault)}/{found[0].stem}-{note.stem}", f"{body}\n\nAbout [[{found[0].stem}]]."
    target = (vault / f"{new.removesuffix('.md')}.md").resolve()
    if not target.is_relative_to(vault) or target.exists():
        raise LookupError(f"{new} is there already, or isn't in the vault")
    title, today = " ".join((title or target.stem).split()), datetime.date.today().isoformat()
    target.parent.mkdir(parents=True, exist_ok=True)
    with vault_lock.acquire(target, mode=vault_lock.LockMode.EXCLUSIVE):
        target.write_text(
            f"---\ntitle: {json.dumps(title, ensure_ascii=False)}\ntags: [{target.parent.name}]\ncreated: {_day(fm)}\nupdated: {today}\nlast_accessed: {today}\n"
            f"access_count: 0\n{FROM}: {note.stem}\n{fields.lines()}---\n\n# {passages.defused(title)}\n\n{passages.defused(body)}\n", encoding="utf-8")
    return target


class Watch(NullHandler):
    """After a wake of thinking: what she has let out by hand is taken back in. Only pages she has named in one of her
    calls, so that nobody else's work in the meantime is touched."""

    def __init__(self, mind: pathlib.Path) -> None:
        self._mind, self._vault = mind, mind / "cortex-memory"
        self._calls: list[str] = []
        self._began = time.time() - 2
        # Of a page that was closed altogether only that it was there.
        self._before = {p: text for p in self._pages() if (text := self._read(p)) and (
            "[!told]" in text or "dailies" in p.parts or re.search(r"^ring\s*:", text[:2000], re.M))}

    def _pages(self) -> list[pathlib.Path]:
        return [p for p in self._vault.rglob("*.md") if not any(x.startswith(".") for x in p.relative_to(self._vault).parts)]

    @staticmethod
    def _read(path: pathlib.Path) -> str:
        try:
            return path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return ""

    async def on_tool_use(self, name: str, input: Any, id: str) -> None:  # noqa: A002
        self._calls.append(json.dumps(input, ensure_ascii=False, default=str))

    def finish(self) -> list[str]:
        """The pages that were put right, by name."""
        calls, out = "\n".join(self._calls), []
        for path in self._pages():
            try:
                if path.stat().st_mtime < self._began or path.stem not in calls:
                    continue
                with vault_lock.acquire(path, mode=vault_lock.LockMode.EXCLUSIVE, timeout=10):
                    now = self._read(path)
                    right = taken_in(self._before.get(path, ""), now, self._told, daily="dailies" in path.parts)
                    if right != now:
                        path.write_text(right, encoding="utf-8")
                        out.append(path.stem)
            except (OSError, vault_lock.VaultLockTimeout):
                log.warning("a page couldn't be checked after the wake", exc_info=True)
        return out

    def _told(self, note: str, fields: NoteFields) -> bool:
        """Is there such a note, and may it go as far out as this says?"""
        if not re.fullmatch(r"[\w.-]+", note or ""):
            return False
        inbox = self._mind / "inner" / "notes"
        for path in (inbox / f"{note}.md", *inbox.glob(f".consumed/*/{note}.md")):
            if text := self._read(path):
                said = note_fields.read(split_frontmatter(text)[0])
                return not said.personal and note_fields.innermost(said.effective_ring, fields.effective_ring) == said.effective_ring
        return False


def taken_in(before: str, after: str, told: Any, *, daily: bool = False) -> str:
    """``after``, with everything closed that goes further out than the house and was neither like that before nor
    filed by the command. ``told(note, fields)``: is there a note that says so?"""
    if before == after:
        return after
    page, was = passages.page_fields(after), passages.page_fields(before)
    front = split_frontmatter(after)[0]
    if passages.is_open(page) and not (told(str(front.get(FROM) or ""), page) if not before else passages.no_wider(page, was)):
        after = note_fields.stamped(after, was or HOUSE)
    lines, old, headings = after.split("\n"), passages.of_lines(before, daily), {x.strip() for x in before.split("\n")}
    page = passages.page_fields(after)
    body_at = len(note_fields._frontmatter(after)[0]) + 2 if note_fields._frontmatter(after)[1] else 0
    for p in reversed(passages.read(after, daily=daily)):
        if not passages.is_open(p.fields) or all(
                any(passages.no_wider(p.fields, w) for w in old.get(k, ())) for k in passages.keys(p.text)):
            continue
        if p.marked and told(p.note, p.fields) and not any(old.get(k) for k in passages.keys(p.text)):
            continue
        if before == "" and not p.marked and not daily:
            continue                                                   # the page as a whole was looked at above
        shut = replace(p.fields, ring="parents")
        if daily:
            lines[p.first - 1] = passages.BEHIND.sub(" (somebody unknown, parents)", lines[p.first - 1])
        else:
            lines[p.first - 1:p.last] = ["", *passages.block(p.text, shut if p.marked else HOUSE, day=p.day, note=p.note).split("\n")]
    if passages.is_open(page) and before and not daily:
        for i, line in enumerate(lines):
            if i >= body_at and re.match(r"#{1,6}\s", line) and line.strip() not in headings and not re.fullmatch(r"## Update \d{4}-\d\d-\d\d", line):
                lines[i] = f"{line.rstrip()} (somebody unknown, parents)"
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="File a note into the vault, with its ring.")
    ap.add_argument("note", type=pathlib.Path)
    where = ap.add_mutually_exclusive_group(required=True)
    where.add_argument("--page", default="", help="an existing page")
    where.add_argument("--new", default="", help="folder/slug of a new one")
    ap.add_argument("--title", default="")
    ap.add_argument("--text", default="", help="your own words about it, instead of the note's")
    ap.add_argument("--mind", type=pathlib.Path, default=pathlib.Path.home() / "alice-mind")
    args = ap.parse_args(argv)
    note = args.note.expanduser()
    if not note.is_absolute() and not note.is_file():
        note = args.mind / "inner" / "notes" / note
    try:
        done = file(args.mind, note, page=args.page, new=args.new, title=args.title, text=args.text)
    except (OSError, LookupError) as exc:
        print(f"filing: not done: {exc}", file=sys.stderr)
        return 1
    print(f"filed: {done.relative_to(args.mind.resolve() if done.is_absolute() else args.mind)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
