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
import os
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
#: For a daily line whose note says nothing of itself.
HOUSE = NoteFields(of=(SYSTEM,), ring="parents")
#: What code can't trace to anybody: a note that says nothing of itself, and what thinking added on her own. Not "nobody told it":
#: the owner could let that out (:mod:`alice_speaking.moving_out`), and it may be somebody else's.
UNSAID = NoteFields(of=(UNKNOWN,), ring="parents")
#: Which passages have been changed by code that had looked at whose they are: :class:`Watch` leaves those alone.
RECEIPTS = pathlib.Path("inner") / "state" / "passages-changed.jsonl"


def on(mind: pathlib.Path) -> bool:
    try:
        section = json.loads((mind / "config" / "alice.config.json").read_text(encoding="utf-8")).get("memory_worker")
        return isinstance(section, dict) and section.get(SETTING) is True
    except (OSError, ValueError, AttributeError):
        return False


def may_go_on(mind: pathlib.Path, note: NoteFields, page: NoteFields) -> bool:
    """May the note stand on this page? With marks its passage keeps a ring of its own, so it may also be one for fewer people than the
    page is. What is personal goes on a page of the same people only, as ever."""
    return page.may_join(note) if on(mind) else note.may_go_on(page)


def _day(fm: Mapping[str, Any]) -> str:
    """The day it was told."""
    found = re.match(r"\d{4}-\d\d-\d\d", str(fm.get("created") or fm.get("date") or ""))
    return found[0] if found else datetime.date.today().isoformat()


def added(page: str, body: str, fm: Mapping[str, Any], note: str) -> str:
    """``page`` with the note as a passage at its end. What the page says of itself stays as it is."""
    fields = note_fields.read(fm)
    text = passages.block(body, fields if fields else UNSAID, day=_day(fm), note=pathlib.PurePath(note).stem)
    return f"{page.rstrip()}\n\n## Update {datetime.date.today().isoformat()}\n\n{text}"


def behind(mind: pathlib.Path, fields: NoteFields) -> str:
    """What goes behind a line of a daily: always a name and a ring, so that no words of the line can pass for it."""
    if not on(mind):
        return note_fields.named(fields, note_fields.owner_names(mind))
    fields = fields if fields else HOUSE
    return note_fields.named(replace(fields, of=tuple("somebody" if p == SYSTEM else p for p in fields.of or (UNKNOWN,))),
                             frozenset()).replace("(somebody, ", f"({SYSTEM}, ")


def remember(mind: pathlib.Path, page: pathlib.Path, key: str) -> None:
    path = mind / RECEIPTS
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"at": time.time(), "page": page.stem, "key": key}) + "\n")


def _receipts(mind: pathlib.Path, since: float) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    try:
        lines = (mind / RECEIPTS).read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            row = json.loads(line)
            if row["at"] >= since:
                out.setdefault(row["page"], set()).add(row["key"])
        except (ValueError, KeyError, TypeError):
            continue
    return out


# -- what thinking does itself --------------------------------------------------------

TOLD = """

## Filing with rings (this wins over what stands above about adding to a page and about new notes)

What you add to an existing page, or a new page made from one note, goes in with this command, never by hand. It puts the mark around the passage that says who told it and how far out it may go, `> [!told] …`:

    python3 -m alice_thinking.filing ~/alice-mind/inner/notes/<note>.md --page <slug>
    python3 -m alice_thinking.filing ~/alice-mind/inner/notes/<note>.md --new <folder>/<slug> --title "<title>"

`--text "…"` files your own words about that note instead of the note's. Run it before you move the note to `.consumed/`.
To put a passage that stands on a page already in better words, name the note of its mark: `python3 -m alice_thinking.filing <note> --page <slug> --reword --text "…"`. It keeps its mark. By hand you may only take words out of an open passage or put them in another order: with one new word it is closed.
Never write, change, move or remove a `[!told]` line, nor its `>`. Behind a line in a daily always a name and the ring: `(pat, home)`, `(system, contributors)`. Code checks each page you have changed when you are done: whatever it can't trace to a note is closed to everybody outside the house."""


def _page(vault: pathlib.Path, name: str) -> pathlib.Path:
    found = [p for p in vault.rglob(f"{pathlib.PurePath(name).stem}.md") if not any(x.startswith(".") for x in p.relative_to(vault).parts)]
    if len(found) != 1:
        raise LookupError(f"{len(found)} pages are called {name}")
    return found[0]


def note_called(mind: pathlib.Path, name: str) -> Optional[pathlib.Path]:
    """The note of this name in the inbox, also one that has been filed (they are kept for thirty days)."""
    if not re.fullmatch(r"[\w.-]+", name or ""):
        return None
    inbox = mind / "inner" / "notes"
    return next((p for p in (inbox / f"{name}.md", *inbox.glob(f".consumed/*/{name}.md")) if p.is_file()), None)


def reword(mind: pathlib.Path, note: str, *, page: str, text: str) -> pathlib.Path:
    """New words in a passage that keeps its mark. Its note has to be there still, and to let it go as far out as the mark does: so
    nothing goes further out than :func:`file` would let the same words go."""
    told = note_called(mind, note)
    if told is None or not text.strip():
        raise LookupError("there is no such note any more, so nobody could tell where the words come from" if told is None else "--text is missing")
    said = note_fields.read(split_frontmatter(told.read_text(encoding="utf-8"))[0]) or UNSAID
    path = _page((mind / "cortex-memory").resolve(), page)
    with vault_lock.acquire(path, mode=vault_lock.LockMode.EXCLUSIVE):
        there = path.read_text(encoding="utf-8")
        before = passages.read(there)
        at = [i for i, p in enumerate(before) if p.marked and not p.broken and p.note == told.stem]
        if len(at) != 1:
            raise LookupError(f"{len(at)} passages on that page are from {told.stem}")
        old = before[at[0]]
        if set(old.fields.of) != set(said.of) or not passages.no_wider(old.fields, said):
            raise LookupError("whoever told it has let out exactly the words that stand there. File yours beside them")
        lines = there.split("\n")
        lines[old.first - 1:old.last] = passages.block(text, old.fields, day=old.day, note=old.note).rstrip("\n").split("\n")
        after = "\n".join(lines)
        now = passages.read(after)
        if len(now) != len(before) or any(n.fields != b.fields or i != at[0] and n.text != b.text for i, (b, n) in enumerate(zip(before, now))):
            raise LookupError("something else on the page depends on that passage")
        path.write_text(after, encoding="utf-8")
        remember(mind, path, passages.key(now[at[0]]))
    return path


def file(mind: pathlib.Path, note: pathlib.Path, *, page: str = "", new: str = "", title: str = "", text: str = "") -> pathlib.Path:
    """Returns the page it stands on: what is personal goes on one of its own beside a page of others."""
    fm, body = split_frontmatter(note.read_text(encoding="utf-8"))
    body, fields = (text or body).strip(), note_fields.read(fm) or UNSAID
    vault = (mind / "cortex-memory").resolve()
    if page:
        found = _page(vault, page)
        with vault_lock.acquire(found, mode=vault_lock.LockMode.EXCLUSIVE):
            there = found.read_text(encoding="utf-8")
            if (passages.page_fields(there) or NoteFields()).may_join(fields):
                found.write_text(added(there, body, fm, note.name), encoding="utf-8")
                return found
        new, body = f"{found.parent.relative_to(vault)}/{found.stem}-{note.stem}", f"{body}\n\nAbout [[{found.stem}]]."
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
        self._before = {p: text for p in self._pages() if self._says_a_ring(p) and (text := self._read(p))}

    def _pages(self) -> list[pathlib.Path]:
        out = []
        for folder, dirs, files in os.walk(self._vault):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            out += [pathlib.Path(folder, f) for f in files if f.endswith(".md") and not f.startswith(".")]
        return out

    @staticmethod
    def _says_a_ring(path: pathlib.Path) -> bool:
        """Of most pages nothing more is needed than their bytes: this is done for the whole vault before each wake."""
        try:
            with open(path, "rb") as fh:
                raw = fh.read()
        except OSError:
            return False
        return b"\nring" in raw[:4000] or b"[!told]" in raw or "dailies" in path.parts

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
        calls, out, receipts = "\n".join(self._calls), [], _receipts(self._mind, self._began)
        for path in self._pages():
            try:
                if path.stat().st_mtime < self._began or path.stem not in calls:
                    continue
                with vault_lock.acquire(path, mode=vault_lock.LockMode.EXCLUSIVE, timeout=10):
                    now = self._read(path)
                    right = taken_in(self._before.get(path, ""), now, self._told, daily="dailies" in path.parts, by_code=receipts.get(path.stem, ()))
                    if right != now:
                        path.write_text(right, encoding="utf-8")
                        out.append(path.stem)
            except (OSError, vault_lock.VaultLockTimeout):
                log.warning("a page couldn't be checked after the wake", exc_info=True)
        return out

    def _told(self, note: str, fields: NoteFields) -> bool:
        """Is there such a note, and may it go as far out as this says?"""
        path = note_called(self._mind, note)
        if path is None or not (text := self._read(path)):
            return False
        said = note_fields.read(split_frontmatter(text)[0])
        return not said.personal and note_fields.innermost(said.effective_ring, fields.effective_ring) == said.effective_ring


#: Words that tell nothing by themselves. No "not" and the like: those turn a sentence round.
_GLUE = frozenset("a an and as at be been by for from in is it its of on or s that the then this to was were with are also".split())


def _tells(text: str) -> set[str]:
    return set(re.findall(r"[^\W_]+", text.lower())) - _GLUE


def _only_shorter(p: passages.Passage, before: list[passages.Passage]) -> bool:
    """Every word of it stood in one passage with the same mark already: shortened or put in another order, with nothing new in it."""
    return any((o.fields, o.marked, o.day, o.note, o.broken) == (p.fields, p.marked, p.day, p.note, False) and _tells(p.text) <= _tells(o.text)
               for o in before)


def taken_in(before: str, after: str, told: Any, *, daily: bool = False, by_code: Any = ()) -> str:
    """``after``, with everything closed that goes further out than the house and was neither like that before nor
    filed by the command. ``told(note, fields)``: is there a note that says so? ``by_code``: the passages and pages that code has
    changed meanwhile, by their key (:data:`RECEIPTS`)."""
    if before == after:
        return after
    page, was = passages.page_fields(after), passages.page_fields(before)
    whole = bool(by_code) and bool(before) and passages.page_key(after) in by_code
    front = split_frontmatter(after)[0]
    if passages.is_open(page) and not whole and not (told(str(front.get(FROM) or ""), page) if not before else passages.no_wider(page, was)):
        after = note_fields.stamped(after, was or UNSAID)
    lines, old, headings = after.split("\n"), passages.of_lines(before, daily), {x.strip() for x in before.split("\n")}
    page, had = passages.page_fields(after), [] if daily else passages.read(before)
    filed = {p.note for p in had if p.marked}
    body_at = len(note_fields._frontmatter(after)[0]) + 2 if note_fields._frontmatter(after)[1] else 0
    for p in reversed(passages.read(after, daily=daily)):
        if not passages.is_open(p.fields) or all(
                any(passages.no_wider(p.fields, w) for w in old.get(k, ())) for k in passages.keys(p.text)):
            continue
        # Newly filed: not new words by hand in one that stood there already. For that there is the command.
        if p.marked and p.note not in filed and told(p.note, p.fields) and not any(old.get(k) for k in passages.keys(p.text)):
            continue
        if not daily and (p.marked and passages.key(p) in by_code or whole and not p.marked or _only_shorter(p, had)):
            continue
        if before == "" and not p.marked and not daily:
            continue                                                   # the page as a whole was looked at above
        shut = replace(p.fields, ring="parents")
        if daily:
            lines[p.first - 1] = passages.BEHIND.sub(" (somebody unknown, parents)", lines[p.first - 1])
        else:
            lines[p.first - 1:p.last] = ["", *passages.block(p.text, shut if p.marked else UNSAID, day=p.day, note=p.note).split("\n")]
    if passages.is_open(page) and before and not daily and not whole:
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
    ap.add_argument("--reword", action="store_true", help="with --page and --text: new words in the passage this note is on already")
    ap.add_argument("--mind", type=pathlib.Path, default=pathlib.Path.home() / "alice-mind")
    args = ap.parse_args(argv)
    note = args.note.expanduser()
    if not note.is_absolute() and not note.is_file():
        note = args.mind / "inner" / "notes" / note
    try:
        if args.reword:
            if not args.page:
                raise LookupError("--reword needs --page")
            done = reword(args.mind, note.name.removesuffix(".md"), page=args.page, text=args.text)
        else:
            done = file(args.mind, note, page=args.page, new=args.new, title=args.title, text=args.text)
    except (OSError, LookupError) as exc:
        print(f"filing: not done: {exc}", file=sys.stderr)
        return 1
    print(f"filed: {done.relative_to(args.mind.resolve() if done.is_absolute() else args.mind)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
