"""How far out each passage of a page may go (``docs/components/passages.md``).

A page's own fields (:mod:`core.note_fields`) count for all of its text that has no mark. A passage with a mark goes by
that, whatever the page says. The mark is a callout, so it can be read in Obsidian, and every line of the passage carries
its ``>``, so nothing that cuts a page at its headings can cut one in half::

    > [!told] friends · by pat · 2026-12-30 · 20261230-101500-keyboard
    > The new layout is out for testing.
    >
    > It learns from what you type.

Ring; who told it (``pat + sam``, ``nobody``, ``somebody unknown``); the day, or ``undated``; the note it came from. For
what is between the two of them, ``between us`` stands in the ring's place.

**In doubt it is closed**: a mark that can't be read, a page that says nothing. Where two things say something about the
same text (a mark in a code block, a line stuck to the end of a passage, a heading with ``(pat, home)`` behind it) the
inner ring wins.

``python -m core.passages FILE…`` shows how a page is read.
"""

from __future__ import annotations

import hashlib
import re
import sys
from dataclasses import dataclass, replace
from typing import Iterable, Optional

from core import note_fields
from core.note_fields import NoteFields, SYSTEM, UNKNOWN, checked_ring, innermost, line_fields, rings, who_decides
from indexer.marks import without as without_marks

KIND = "[!told]"
BETWEEN_US = "between us"
NOBODY, SOMEBODY = "nobody", "somebody unknown"
UNDATED = "undated"
#: Nobody may see it but her: said by nobody who can be told, for them alone.
CLOSED = NoteFields(of=(UNKNOWN,), ring=rings()[0].name, between_us=True)

_QUOTE = re.compile(r" {0,3}> ?")
_MARK = re.compile(r"\[!told\][+-]?(?=\s|$)", re.I)
_ANY_MARK = re.compile(r"\[!\s*told\s*\]", re.I)
_PERSON = r"[A-Za-z0-9_][\w.@:-]*"
_DAY = r"\d{4}-\d\d-\d\d"
_HEAD = re.compile(
    rf"\[!told\][+-]?[ ]+(?P<ring>[a-z][a-z ]*?) · by (?P<by>{SOMEBODY}|{_PERSON}(?: \+ (?:{SOMEBODY}|{_PERSON}))*)"
    rf" · (?P<day>{_DAY}|{UNDATED}) · (?P<note>[\w.-]+)[ ]*")
_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})")
BEHIND = re.compile(r" \([^()]+\)\s*$")
_HEADING = re.compile(r"(#{1,6})\s+(.*)")
_ENDS = re.compile(r"\r\n|[\n\r\x0b\x0c\x1c-\x1e\x85  ]")


@dataclass(frozen=True)
class Passage:
    text: str
    #: ``None``: nobody has said how far out it may go.
    fields: Optional[NoteFields]
    #: Lines of the whole file, from 1.
    first: int
    last: int
    #: It has a mark of its own; with it, the day and the note.
    marked: bool = False
    day: str = ""
    note: str = ""
    #: A mark stands there and can't be read.
    broken: bool = False
    #: The headings it stands under, if they may go as far out as it.
    under: tuple[str, ...] = ()

    @property
    def ring(self) -> str:
        """"" if nobody has said."""
        return self.fields.effective_ring if self.fields else ""


# -- writing ------------------------------------------------------------------


def defused(text: str) -> str:
    """``text`` without anything that would be read as a mark. For all that comes from outside of the code here."""
    return _ANY_MARK.sub("[told]", text)


def block(text: str, fields: NoteFields, *, day: str = "", note: str = "") -> str:
    """The passage with its mark. No text can get out of it, or pretend to be another."""
    ring = BETWEEN_US if fields.between_us else fields.effective_ring
    # An id that can't stand there: then it is somebody unknown, which opens it to nobody.
    people = [{SYSTEM: NOBODY, UNKNOWN: SOMEBODY}.get(p) or (p if re.fullmatch(_PERSON, p) else SOMEBODY) for p in fields.of]
    by = " + ".join(dict.fromkeys(people)) or SOMEBODY
    note = re.sub(r"[^\w.-]+", "-", note).strip("-") or "by-hand"
    head = f"{KIND} {ring} · by {by} · {day if re.fullmatch(_DAY, day) else UNDATED} · {note}"
    lines = _ENDS.split(defused(text).strip())
    return "\n".join([f"> {head}", *(f"> {line}".rstrip() for line in lines)]) + "\n"


# -- reading --------------------------------------------------------------------


def _mark(line: str) -> tuple[NoteFields, str, str] | None:
    found = _HEAD.fullmatch(line)
    if found is None:
        return None
    between = found["ring"] == BETWEEN_US
    ring = rings()[0].name if between else checked_ring(found["ring"])
    if not ring:
        return None
    of = tuple({NOBODY: SYSTEM, SOMEBODY: UNKNOWN}.get(p, p) for p in found["by"].split(" + "))
    return NoteFields(of=of, ring=ring, between_us=between), "" if found["day"] == UNDATED else found["day"], found["note"]


def tighter(a: Optional[NoteFields], b: Optional[NoteFields]) -> Optional[NoteFields]:
    """Both hold for the same text. ``None`` (nobody has said) is closed, so it wins."""
    if a is None or b is None:
        return None
    if a.between_us or b.between_us:
        return a if a.between_us else b
    if a.personal and b.personal and set(a.of) != set(b.of):
        return CLOSED                                       # each for somebody else
    return a if innermost(a.effective_ring, b.effective_ring) == a.effective_ring else b


def page_fields(text: str) -> Optional[NoteFields]:
    """What the page says of itself. Two rings in it: the inner one."""
    front, rest = note_fields._frontmatter(text)
    if not rest:
        return None
    fields = note_fields.whose(note_fields._parsed(front))
    said = [m[1].split(" #")[0].strip().strip("\"'") for line in front if (m := re.match(r"\s*[\"']?ring[\"']?\s*:(.*)", line))]
    if fields is None or len(said) < 2:
        return fields
    return replace(fields, ring=innermost(*(checked_ring(s) or rings()[0].name for s in said)))


def _said_behind(line: str) -> Optional[NoteFields]:
    """What code has put behind a line or heading: ``(pat, home)``."""
    found = line_fields(line, UNKNOWN, frozenset())
    return found if found is not None and (found.ring or found.between_us) else None


def read(text: str, *, daily: bool = False) -> list[Passage]:
    """The whole page, passage by passage. ``daily``: there each line goes by what stands behind it."""
    page = page_fields(text)
    lines = text.split("\n")
    front, rest = note_fields._frontmatter(text)
    at = len(front) + 2 if rest else 0
    out: list[Passage] = []
    loose: list[tuple[int, str, Optional[NoteFields]]] = []
    headings: list[tuple[int, str, Optional[NoteFields]]] = []
    fence = ""

    def here() -> Optional[NoteFields]:
        now = page
        for _level, _title, fields in headings:
            now = tighter(now, fields)
        return now

    def put() -> None:
        """What has come without a mark, as one passage for each run of the same fields."""
        while loose and not loose[0][1].strip():
            loose.pop(0)
        run: list[tuple[int, str, Optional[NoteFields]]] = []
        for row in [*loose, None]:
            if run and (row is None or row[2] != run[0][2]):
                body = "\n".join(r[1] for r in run).rstrip()
                if body.strip():
                    out.append(Passage(body, run[0][2], run[0][0] + 1, run[-1][0] + 1, under=_above(headings, run[0][2])))
                run = []
            if row is not None:
                run.append(row)
        loose.clear()

    before: Optional[NoteFields] = None             # of the passage right above, if there is no blank line between
    while at < len(lines):
        line = lines[at]
        quoted = _QUOTE.match(line)
        inner = line[quoted.end():] if quoted else ""
        if quoted and _MARK.match(inner):
            put()
            first, mark = at, _mark(inner.rstrip())
            body = []
            at += 1
            while at < len(lines) and (q := _QUOTE.match(lines[at])) and not _MARK.match(lines[at][q.end():]):
                body.append(lines[at][q.end():])
                at += 1
            fields, day, note = mark or (CLOSED, "", "")
            # In a code block it may be an example, and an open one swallows the rest of the page.
            fields = tighter(fields, here() or CLOSED) if fence else fields
            fields = tighter(fields, before) if before is not None else fields
            if "\n".join(body).strip():
                out.append(Passage("\n".join(body).strip(), fields, first + 1, at, True, day, note, mark is None, _above(headings, fields)))
            before = fields if at < len(lines) and _QUOTE.match(lines[at]) else None
            while before is None and at < len(lines) and lines[at].strip() and not _HEADING.match(lines[at]):
                # Stuck to its end: Markdown counts it in, whoever wrote it may not have.
                loose.append((at, lines[at], tighter(here(), fields)))
                at += 1
            put()
            continue
        if _ANY_MARK.search(line) and not fence:
            # Something that was meant as a mark, in a list or in the middle of a line.
            put()
            first = at
            while at < len(lines) and lines[at].strip():
                at += 1
            out.append(Passage("\n".join(lines[first:at]), CLOSED, first + 1, at, True, broken=True))
            continue
        if f := _FENCE.match(line):
            if not fence:
                fence = f[1]
            elif f[1].startswith(fence) and not line.strip().strip(fence[0]):
                fence = ""
        behind = _said_behind(line)
        if (h := _HEADING.match(line)) and not fence:
            put()
            headings[:] = [x for x in headings if x[0] < len(h[1])]
            headings.append((len(h[1]), h[2].strip(), behind if behind is not None else page))
        elif not line.strip() and not daily:
            put()
        elif line.strip():
            now = here()
            # "(public)" alone may be part of the sentence: only a name and a ring open a line of a daily.
            opens = daily and behind is not None and ", " in line[line.rindex("("):]
            loose.append((at, line, now if behind is None else behind if opens else tighter(now, behind)))
        if daily:
            put()
        at += 1
    put()
    return out


def _above(headings: Iterable[tuple[int, str, Optional[NoteFields]]], fields: Optional[NoteFields]) -> tuple[str, ...]:
    """The headings that whoever may know the passage may know as well."""
    if fields is None:
        return ()
    return tuple(t for _level, t, f in headings if f is not None and (
        f == fields or not f.personal and innermost(f.effective_ring, fields.effective_ring) == fields.effective_ring))


def innermost_fields(text: str) -> Optional[NoteFields]:
    """What holds for something made from the whole page. ``None``: nobody has said, for some part of it."""
    found = [p.fields for p in read(text)]
    now = page_fields(text)
    for f in found:
        now = tighter(now, f) if now is not None else None
    return now


def combined(*texts: str) -> tuple[NoteFields, list[str]]:
    """For a new page made from these: what it carries, and what of each may go into it (without the marks).

    Everything goes in, and the new page is in the innermost ring of it all. Whoever told a part of it may know the
    whole only by their ring, unless they told all of it. What is personal goes in only if all the rest is of the
    same people: else it stays out, and so does a passage that can't be read."""
    pages = [page_fields(t) for t in texts]
    base = note_fields.made_from(p or NoteFields() for p in pages)
    if not any(_ANY_MARK.search(t) for t in texts):
        return base, list(texts)
    found = [read(t) for t in texts]
    everything = [*pages, *(p.fields for ps in found for p in ps if not p.broken)]
    of = set(everything[0].of) if everything[0] else set()
    alike = bool(of) and UNKNOWN not in of and all(f is not None and set(f.of) == of for f in everything)
    theirs = next((set(p.of) for p in pages if p is not None and p.personal), None)

    def goes_in(p: Passage) -> bool:
        if p.broken:
            return False
        if alike:
            return True
        return p.fields is None or not p.fields.personal if theirs is None else p.fields is not None and set(p.fields.of) == theirs

    out, parts, marked = [], [p or NoteFields() for p in pages], False
    for text, ps in zip(texts, found):
        lines: list[Optional[str]] = list(text.split("\n"))
        for p in ps:
            if goes_in(p):
                parts.append(p.fields or NoteFields())
                marked = marked or p.marked
            else:
                lines[p.first - 1:p.last] = [None] * (p.last - p.first + 1)
        out.append(without_marks("\n".join(x for x in lines if x is not None)))
    if not marked:
        return base, out
    whole = parts[0]
    for f in parts[1:]:
        whole = whole.plus(f)
    told_all = [x for x in whole.of if x != UNKNOWN and all(x in f.of for f in parts)]
    everybody = {x for f in parts for x in f.of or (UNKNOWN,)}
    ring = innermost(*(f.effective_ring for f in parts))
    return replace(whole, of=(*told_all, *((UNKNOWN,) if everybody - set(told_all) else ())), ring=ring), out


# -- changes ------------------------------------------------------------------------


def key(p: Passage) -> str:
    """This passage and no other: its words and its whole mark."""
    f = p.fields or NoteFields()
    return hashlib.sha256("\n".join((f.effective_ring, str(f.between_us), *f.of, p.day, p.note, "", p.text)).encode()).hexdigest()


def title_of(text: str) -> str:
    front, _rest = note_fields._frontmatter(text)
    return next((m[1].strip().strip("\"'") for line in front if (m := re.match(r"title\s*:(.*)", line))), "")


def unmarked(text: str) -> str:
    """What of the page goes by its own fields: its title and all that has no mark."""
    front, rest = note_fields._frontmatter(text)
    title = title_of(text)
    lines: list[Optional[str]] = list(text.split("\n"))
    for p in read(text):
        if p.marked:
            lines[p.first - 1:p.last] = [None] * (p.last - p.first + 1)
    body = "\n".join(x for x in lines[len(front) + 2 if rest else 0:] if x is not None)
    return "\n\n".join(x for x in (title, re.sub(r"\n{3,}", "\n\n", body).strip()) if x)


def page_key(text: str) -> str:
    """The page as :func:`key`: by its fields and :func:`unmarked`. Not by dates and counters, which change by themselves."""
    return hashlib.sha256(f"{(page_fields(text) or NoteFields()).lines()}\n{unmarked(text)}".encode()).hexdigest()


def whole_key(text: str) -> str:
    """A note that isn't filed yet, to the letter: nothing in it is a mark."""
    return hashlib.sha256(text.encode()).hexdigest()


def moved_out(text: str, which: str, ring: str, asked_by: Iterable[str], owner: str = "") -> str:
    """The page with the one passage ``which`` (:func:`key`) in a ring further out, no longer between us. Everything else has to
    stay exactly as it is. The rest as :func:`core.note_fields.moved_out`."""
    before = read(text)
    at = [i for i, p in enumerate(before) if p.marked and not p.broken and key(p) == which]
    if len(at) != 1:
        raise LookupError("the passage isn't there any more as it was")
    p = before[at[0]]
    lines = text.split("\n")
    found = _HEAD.search(lines[p.first - 1])
    fields = p.fields or CLOSED
    if not checked_ring(ring) or innermost(fields.effective_ring, ring) != fields.effective_ring or checked_ring(ring) == fields.effective_ring:
        raise ValueError(f"not further out: {ring}")
    if not (needed := who_decides(fields, owner)) or not needed <= set(asked_by):
        raise PermissionError("only those who told it can move it out")
    if found is not None:
        head = lines[p.first - 1]
        lines[p.first - 1] = f"{head[:found.start('ring')]}{checked_ring(ring)}{head[found.end('ring'):]}"
    after = "\n".join(lines)
    now = read(after)
    want = replace(fields, ring=checked_ring(ring), between_us=False)
    if len(now) != len(before) or any(
            (n.text, n.fields) != (b.text, want if i == at[0] else b.fields) for i, (b, n) in enumerate(zip(before, now))):
        raise ValueError("it can't be moved out by itself: something else on the page depends on it, or holds it in")
    return after


def _words(line: str) -> str:
    """A line as it is found again: without quoting, bullets, marks of emphasis and spaces."""
    return re.sub(r"[\W_]+", " ", _QUOTE.sub("", line)).strip().lower()


def keys(text: str) -> list[str]:
    """Its lines, as :func:`of_lines` finds them again."""
    return [k for line in text.split("\n") if (k := _words(BEHIND.sub("", line)))]


def of_lines(text: str, daily: bool) -> dict[str, list[Optional[NoteFields]]]:
    out: dict[str, list[Optional[NoteFields]]] = {}
    for p in read(text, daily=daily):
        for key in keys(p.text):
            out.setdefault(key, []).append(p.fields)
    return out


def widens(before: str, after: str, *, daily: bool = False) -> str:
    """Why the page may not be changed like this, or "": something in it would then go further out than it does, or
    something new says of itself that it may go far out."""
    if why := note_fields.widens(before, after):
        return why
    old, new = of_lines(before, daily), of_lines(after, daily)
    for key, now in new.items():
        was = old.get(key)
        if was is None:
            continue
        for f in now:
            if not any(no_wider(f, w) for w in was):
                return "a passage would go further out than it does now"
    kept = {(p.ring, p.day, p.note) for p in read(before) if p.marked}
    if any(p.marked and not p.broken and (p.ring, p.day, p.note) not in kept and is_open(p.fields) for p in read(after)):
        return "only the filing of a note writes marks that let something out"
    return ""


def refuses(before: str, after: str, *, daily: bool = False) -> str:
    """For an edit of a file: :func:`widens` where there are marks. On a page without any, only the page's own fields count, as ever."""
    return widens(before, after, daily=daily) if _ANY_MARK.search(before + after) else note_fields.widens(before, after)


def no_wider(now: Optional[NoteFields], was: Optional[NoteFields]) -> bool:
    if now is None or now == was:
        return True
    was = was or NoteFields(of=(UNKNOWN,))                  # old: as in note_fields.widens
    if now.personal:
        return not was.personal or set(now.of) == set(was.of) or now == CLOSED
    return not was.personal and innermost(now.effective_ring, was.effective_ring) == now.effective_ring


def is_open(fields: Optional[NoteFields]) -> bool:
    """Further out than the house."""
    names = [r.name for r in rings()]
    return fields is not None and names.index(fields.effective_ring) > names.index(checked_ring("home") or names[0])


def main(argv: Optional[list[str]] = None) -> int:
    wrong = 0
    for name in sys.argv[1:] if argv is None else argv:
        with open(name, encoding="utf-8") as fh:
            text = fh.read()
        page = page_fields(text)
        print(f"{name}: the page says {page.effective_ring if page else 'nothing (closed)'}")
        for p in read(text, daily="/dailies/" in name):
            wrong += p.broken
            print(f"  {p.first}-{p.last}  {'CAN’T BE READ' if p.broken else BETWEEN_US if p.fields and p.fields.between_us else p.ring or 'closed'}"
                  f"{'  marked' if p.marked else ''}")
    return 1 if wrong else 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["CLOSED", "KIND", "Passage", "block", "defused", "combined", "innermost_fields", "is_open", "key", "moved_out", "page_fields", "page_key", "read", "refuses", "tighter",
           "title_of", "unmarked", "whole_key", "widens"]
