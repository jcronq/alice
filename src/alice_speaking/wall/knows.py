"""What a public session may know: passages of the vault that carry a ring (:mod:`core.passages`), looked up in the daemon.

**What isn't open isn't here.** The index takes in only what goes further out than the house, in one list for each ring,
and a question is only ever held against the lists that everybody in the chat may see. So what is closed can't be found, and
can't be felt either: not in the answer, not in the ranking, not in how long it takes.

Who asks is a :class:`Reader`, made by code from the session (:meth:`.gate.Wall.reader`), never from a text. Before a
passage is shown, its page is looked at once more as it stands now.
"""

from __future__ import annotations

import hashlib
import logging
import math
import os
import pathlib
import re
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Iterator, Mapping, Optional, Sequence

from core import passages
from core.note_fields import SYSTEM, UNKNOWN, checked_ring, innermost, rings

from ..outbound_privacy import rules
from ..retrieval.excerpt import _stem, is_noise

log = logging.getLogger(__name__)

SETTING = "public_knows"
OFF, ON, ASK = "off", "on", "ask"
#: In ``speaking``: the start of the SHA-256 of ``soul/public.md`` as the owner has approved it.
VOICE = "public_voice"

#: A piece that is shown.
PIECE = 900
HITS, BEFORE_A_TURN = 5, 3
#: Not looked at: open contradictions, and what was put away as outdated.
_NOT = frozenset({"conflicts", "archive"})
NEWS_DAYS, NEWS_ITEMS, NEWS_CHARS = 21, 10, 260

_LINK = re.compile(r"!?\[\[([^\]|#]*)(?:#[^\]|]*)?(?:\|([^\]]*))?\]\]")
_WEB_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_HIDDEN = re.compile(r"<!--.*?-->|%%.*?%%", re.S)
_TOKEN = re.compile(r"[^\W_]+(?:['’][^\W_]+)?")
_PATH = re.compile(r"(?<![\w/:.])(?:~|\.{1,2})?/(?:[\w.@-]+/)+[\w.@-]*")
_DAY = re.compile(r"\d{4}-\d\d-\d\d")
_COMMON = frozenset("""a about after again all also am an and any anything are as at be been but by can could did do does doing done for from get
getting give go going got had has have he her hers here hey hi him his how i if in into is it its just know let like make me more much my new
news no not now of off on one or our out over please really say see she so some something tell than thanks that the their them then there these they
thing things think this those to too up us very want was we were what when where which who why will with would yes yet you your""".split())


def mode_of(speaking: Any) -> str:
    raw = (speaking or {}).get(SETTING)
    return raw if raw in (ON, ASK) else OFF


def words(text: str) -> list[str]:
    return [_stem(w.split("'")[0].split("’")[0]) for w in _TOKEN.findall(rules.plain(text).lower()) if w not in _COMMON and (len(w) > 1 or w.isdigit())]


def open_rings() -> tuple[str, ...]:
    """Everything further out than the house, innermost first."""
    names = [r.name for r in rings()]
    return tuple(names[names.index("home") + 1:]) if "home" in names else (names[-1],)


@dataclass(frozen=True)
class Reader:
    """Everybody who reads the answer: the ring of whoever of them is furthest out. ``person``: alone with this one."""

    ring: str = ""
    person: str = ""

    def rings(self) -> tuple[str, ...]:
        """The lists they may be shown from. Nothing of the house, whoever they are: that has a session of its own."""
        opened = open_rings()
        mine = checked_ring(self.ring) or opened[-1]
        return tuple(r for r in opened if innermost(mine, r) == mine)


@dataclass(frozen=True)
class Entry:
    id: str
    text: str
    ring: str
    path: pathlib.Path
    #: Whoever told it, for them alone; then it is in no ring's list.
    person: str = ""
    day: str = ""
    #: The page's title and headings, and how far out they may go. "" if not at all.
    title: str = ""
    under: tuple[str, ...] = ()
    title_ring: str = ""
    news: bool = False
    counts: Mapping[str, int] = field(default_factory=dict, compare=False, repr=False)
    size: int = field(default=1, compare=False)


@dataclass(frozen=True)
class Known:
    """What a model is shown of it. No path, and no title unless they may know that, too."""

    id: str
    text: str
    day: str = ""
    title: str = ""

    def as_dict(self) -> dict[str, str]:
        return {k: v for k, v in (("about", self.title), ("day", self.day), ("text", self.text)) if v}


# -- a page ------------------------------------------------------------------------------


def _pieces(text: str) -> Iterator[str]:
    piece = ""
    for part in re.split(r"\n\s*\n", text):
        while len(part) > PIECE:
            cut = max(part.rfind("\n", 0, PIECE), part.rfind(". ", 0, PIECE) + 1, part.rfind(" ", 0, PIECE)) if len(part) > PIECE else 0
            cut = cut if cut > PIECE // 3 else PIECE
            if piece:
                yield piece
                piece = ""
            yield part[:cut]
            part = part[cut:]
        if piece and len(piece) + len(part) > PIECE:
            yield piece
            piece = part
        else:
            piece = f"{piece}\n\n{part}" if piece else part
    if piece:
        yield piece


def _front(text: str) -> tuple[str, str, list[str]]:
    """Title, day and tags. Read line by line: a page that is written oddly loses its title, nothing else."""
    title = day = ""
    tags: list[str] = []
    lines = text.split("\n")
    if lines[0].strip() == "---":
        for line in lines[1:80]:
            if line.strip() == "---":
                break
            key, _, value = line.partition(":")
            value = value.strip().strip("\"'")
            if key == "title":
                title = value
            elif key in ("created", "updated") and _DAY.match(value):
                day = max(day, value[:10])
            elif key in ("tag", "tags"):
                tags += re.findall(r"[\w-]+", value.lower())
    return title, day, tags


def entries(path: pathlib.Path, text: str, *, loose: bool = False) -> list[Entry]:
    """What on this page goes further out than the house. ``loose``: a note that hasn't been filed yet; nothing in it is a mark."""
    if loose:
        head, sep, body = text.partition("\n---\n") if text.startswith("---\n") else ("", "", text)
        text = head + sep + passages.defused(body)
    page, daily = passages.page_fields(text), "dailies" in path.parts and not loose
    if page is None and not daily and passages.KIND not in text.lower():
        return []                                                # most pages: nothing on them is open
    title, day, tags = _front(text)
    page = passages.tighter(page, passages._said_behind(title)) if passages._said_behind(title) else page
    opened, out = open_rings(), []
    for p in passages.read(text, daily=daily):
        if p.fields is None or p.broken or p.fields.between_us:
            continue
        ring, person = p.ring, ""
        if p.fields.personal and len(p.fields.of) == 1 and p.fields.of[0] not in (SYSTEM, UNKNOWN):
            person = p.fields.of[0]
        elif ring not in opened:
            continue
        shown = _HIDDEN.sub("", passages.BEHIND.sub("", p.text) if "dailies" in path.parts else p.text)
        for piece in _pieces(shown):
            clean = "\n".join(x for x in piece.split("\n") if not (x.strip().startswith("- [[") and is_noise(x))).strip()
            if not _TOKEN.search(_LINK.sub("", clean)) or rules.find(clean):
                continue                                          # a key or a number has no business there, whatever its ring
            counts = Counter(words(_LINK.sub(lambda m: m[2] or "", clean)))
            out.append(Entry(
                hashlib.sha256(f"{ring}\n{person}\n{' '.join(clean.split())}".encode()).hexdigest()[:16], clean, ring, path, person,
                p.day or (path.stem[:10] if "dailies" in path.parts and _DAY.match(path.stem) else "" if p.marked else day),
                title if page is not None and not loose else "", p.under, page.effective_ring if page is not None and not loose else "",
                not {"news", "release"}.isdisjoint(tags), counts, sum(counts.values()) or 1))
    return out


# -- all of them ----------------------------------------------------------------------------------


class Knowledge:
    """The open passages of a vault. Reading it anew runs beside everything; asking it is quick."""

    def __init__(self, mind: pathlib.Path, guests: Callable[[], Iterable[str]] = tuple) -> None:
        """``guests``: whose own personal things are kept for them. Nobody else's personal passage is taken in."""
        self._guests, self._for_whom = guests, frozenset(guests())
        self._vault, self._inbox = mind / "cortex-memory", mind / "inner" / "notes"
        self._files: dict[pathlib.Path, tuple[tuple[int, int], tuple[Entry, ...]]] = {}
        self._titles: dict[str, tuple[str, str]] = {}
        self._lock = threading.Lock()
        self._by_ring: dict[str, list[Entry]] = {}
        self._by_person: dict[str, list[Entry]] = {}
        self._ids: dict[str, list[Entry]] = {}
        self.read_at = 0.0

    # -- reading ----------------------------------------------------------------------------

    def _pages(self) -> Iterator[tuple[pathlib.Path, bool]]:
        for folder, dirs, files in os.walk(self._vault):
            dirs[:] = [d for d in dirs if not d.startswith(".") and d not in _NOT]
            yield from ((pathlib.Path(folder) / f, False) for f in files if f.endswith(".md") and not f.startswith("."))
        with_notes = os.scandir(self._inbox) if self._inbox.is_dir() else ()
        yield from ((pathlib.Path(e.path), True) for e in with_notes if e.name.endswith(".md") and not e.name.startswith(".") and e.is_file())

    def refresh(self) -> bool:
        """``True``: something has changed. Only what is new is read."""
        seen, changed, now = set(), False, frozenset(self._guests())
        if now != self._for_whom:
            with self._lock:
                self._for_whom, self._files, changed = now, {}, True
        for path, loose in self._pages():
            seen.add(path)
            changed |= self._look(path, loose)
        with self._lock:
            for path in [p for p in self._files if p not in seen]:
                del self._files[path]
                changed = True
        if changed or not self.read_at:
            self._sort()
        self.read_at = time.time()
        return changed

    def add(self, path: pathlib.Path) -> None:
        """This one now: it is new, or has changed."""
        if self._look(path, path.parent == self._inbox):
            self._sort()

    def _look(self, path: pathlib.Path, loose: bool) -> bool:
        try:
            st = path.stat()
            stamp = (st.st_mtime_ns, st.st_size)
            if (had := self._files.get(path)) and had[0] == stamp:
                return False
            found = tuple(e for e in entries(path, path.read_text(encoding="utf-8"), loose=loose) if not e.person or e.person in self._for_whom)
        except FileNotFoundError:
            return self._files.pop(path, None) is not None
        except (OSError, UnicodeDecodeError):
            found, stamp = (), (0, 0)
        with self._lock:
            had = self._files.get(path)
            self._files[path] = (stamp, found)
        return had is None and bool(found) or had is not None and had[1] != found

    def _sort(self) -> None:
        by_ring: dict[str, list[Entry]] = {r: [] for r in open_rings()}
        by_person: dict[str, list[Entry]] = {}
        ids: dict[str, list[Entry]] = {}
        titles: dict[str, tuple[str, str]] = {}
        with self._lock:
            for path, (_stamp, found) in self._files.items():
                for e in found:
                    ids.setdefault(e.id, []).append(e)
                    (by_person.setdefault(e.person, []) if e.person else by_ring[e.ring]).append(e)
                    if e.title and e.title_ring in by_ring:
                        titles[path.stem.lower()] = (e.title, e.title_ring)
            self._by_ring, self._by_person, self._ids, self._titles = by_ring, by_person, ids, titles

    # -- asking ----------------------------------------------------------------------------------

    def _for(self, reader: Reader) -> list[Entry]:
        got = [e for r in reader.rings() for e in self._by_ring.get(r, ())]
        return got + self._by_person.get(reader.person, []) if reader.person else got

    def look_up(self, question: str, reader: Reader, *, limit: int = HITS, but: Iterable[str] = (), sure: bool = False,
                whole: bool = False) -> list[Known]:
        """The passages that fit best. ``sure``: only what really fits; for what is put before her unasked. ``whole``: only one with every word.
        Nothing there and nothing allowed come out as the same empty list."""
        asked = list(dict.fromkeys(words(question)))[:24]
        pool, skip = self._for(reader), set(but)
        if not asked or not pool:
            return []
        may = set(reader.rings())
        counted: list[tuple[Entry, Counter]] = []
        for e in pool:
            counts = Counter(e.counts)
            if e.title_ring in may:                 # words of a title they may not know don't help to find it
                for w in set(words(" ".join((e.title, *e.under)))):
                    counts[w] += 2
            counted.append((e, counts))
        n, mean = len(counted), sum(e.size for e in pool) / len(pool)
        weight = {w: math.log(1 + (n - df + 0.5) / (df + 0.5)) for w in asked if (df := sum(1 for _e, c in counted if c[w]))}
        if not weight:
            return []
        scored = []
        for e, c in counted:
            hit = [w for w in weight if c[w]]
            if not hit or e.id in skip:
                continue
            score = sum(weight[w] * c[w] * 2.2 / (c[w] + 1.2 * (0.25 + 0.75 * e.size / mean)) for w in hit)
            scored.append((score * (1.0 + 0.5 * len(hit) / len(asked)), len(hit), e))
        scored.sort(key=lambda x: (-x[0], -_ordinal(x[2].day), x[2].id))
        out: list[Known] = []
        seen: set[str] = set()
        need = len(asked) if whole else 2 if sure and len(asked) > 2 else 1
        for score, hits, e in scored:
            if score < 0.4 * scored[0][0] or len(out) >= limit:
                break
            if hits < need or e.id in seen or not self._still(e):
                continue
            seen.add(e.id)
            out.append(self._shown(e, reader))
        return out

    def _still(self, e: Entry) -> bool:
        """Does it stand there like that right now?"""
        self.add(e.path)
        return e.id in self._ids and any(x.id == e.id for x in self._files.get(e.path, ((0, 0), ()))[1])

    def may(self, ids: Iterable[str], reader: Reader) -> bool:
        """May they still know all of these? One that isn't where it was may have been filed on a page: looked for once more."""
        may, ids = set(reader.rings()), list(ids)

        def there(i: str) -> bool:
            for e in list(self._ids.get(i, ())):
                self.add(e.path)
            return any(e.person == reader.person if e.person else e.ring in may for e in self._ids.get(i, ()))

        if gone := [i for i in ids if not there(i)]:
            self.refresh()
            return all(map(there, gone))
        return True

    def _shown(self, e: Entry, reader: Reader) -> Known:
        may = set(reader.rings())

        def link(m: re.Match[str]) -> str:
            if m[0].startswith("!"):
                return ""
            title, ring = self._titles.get(m[1].strip().rsplit("/", 1)[-1].lower(), ("", ""))
            return m[2] or (title if ring in may else "")          # other words for it are part of what was said

        text = _PATH.sub("", _WEB_LINK.sub(lambda m: "" if m[0].startswith("!") else m[1], _LINK.sub(link, e.text)))
        text = re.sub(r"[ \t]{2,}", " ", re.sub(r"\(\s*\)", "", text)).strip()
        about = " › ".join(dict.fromkeys(x for x in (e.title, *e.under) if x)) if e.title_ring in may else ""
        return Known(e.id, text, e.day, _LINK.sub("", about))

    def subjects(self, reader: Reader) -> dict[str, frozenset[str]]:
        """The pages whose title they may know, and the words of it."""
        may = set(reader.rings())
        return {slug: frozenset(w for w in words(title) if len(w) > 2 and not w.isdigit())
                for slug, (title, ring) in self._titles.items() if ring in may and not _DAY.match(title)}

    # -- what is new -----------------------------------------------------------------------------------

    def news(self, reader: Reader, *, now: Optional[float] = None) -> list[Known]:
        """The newest that they may know: news and releases first, then the latest, two of a page at most."""
        now = time.time() if now is None else now
        since = time.strftime("%Y-%m-%d", time.localtime(now - NEWS_DAYS * 86400))
        today = time.strftime("%Y-%m-%d", time.localtime(now))
        fresh = sorted((e for r in reader.rings() for e in self._by_ring.get(r, ()) if since <= e.day <= today),
                       key=lambda e: (e.news, e.day, e.id), reverse=True)
        out: list[Known] = []
        per_page: Counter = Counter()
        for e in fresh:
            if len(out) >= NEWS_ITEMS:
                break
            if per_page[e.path] >= 2 or any(k.id == e.id for k in out) or not self._still(e):
                continue
            per_page[e.path] += 1
            k = self._shown(e, reader)
            text = " ".join(k.text.split())
            out.append(Known(k.id, text if len(text) <= NEWS_CHARS else text[:NEWS_CHARS].rsplit(" ", 1)[0] + " …", k.day, k.title))
        return sorted(out, key=lambda k: k.day, reverse=True)

    def big_news(self) -> frozenset[str]:
        """What is marked as news or a release: when something joins it, "what's new" is made again."""
        return frozenset(e.id for r in self._by_ring.values() for e in r if e.news)


def _ordinal(day: str) -> int:
    return int(day.replace("-", "")) if _DAY.fullmatch(day) else 0


class News:
    """What's new, once a day for each ring, and again after big news. The same words until then, so nothing is said twice."""

    def __init__(self, knowledge: Knowledge) -> None:
        self._k = knowledge
        self._made: dict[tuple[str, ...], tuple[str, frozenset[str], list[Known]]] = {}

    def of(self, reader: Reader) -> list[Known]:
        everybody = Reader(reader.ring)
        key, today, big = everybody.rings(), time.strftime("%Y-%m-%d"), self._k.big_news()
        had = self._made.get(key)
        if had is None or had[0] != today or big - had[1] or not self._k.may([k.id for k in had[2]], everybody):
            had = self._made[key] = (today, big, self._k.news(everybody))
        return had[2]


# -- what was said in one chat --------------------------------------------------------------------


def in_chat(lines: Sequence[Any], question: str, *, limit: int = 6) -> list[Any]:
    """Of these lines (with ``text`` and ``at``) those that fit, with the one before and after each, oldest first."""
    asked = set(words(question))
    if not asked:
        return []
    have = [Counter(words(x.text)) for x in lines]
    weight = {w: math.log(1 + len(lines) / df) for w in asked if (df := sum(1 for c in have if c[w]))}
    best = sorted(((sum(weight[w] for w in weight if c[w]), x.at, i) for i, (c, x) in enumerate(zip(have, lines)) if any(c[w] for w in weight)), reverse=True)
    if not best:
        return []
    take = {j for s, _at, i in best[:limit] if s >= 0.4 * best[0][0] for j in (i - 1, i, i + 1) if 0 <= j < len(lines)}
    return [lines[i] for i in sorted(take)]


# -- how she talks --------------------------------------------------------------------------------------


def voice(mind: pathlib.Path, speaking: Any, limit: int = 2500) -> str:
    """The public soul page, if it is what the owner has approved. "" if not."""
    approved = str((speaking or {}).get(VOICE) or "")
    try:
        raw = (mind / "soul" / "public.md").read_bytes()
    except OSError:
        return ""
    if len(approved) < 16 or not hashlib.sha256(raw).hexdigest().startswith(approved):
        return ""
    return _HIDDEN.sub("", raw.decode("utf-8", "replace"))[:limit].strip()


__all__ = ["ASK", "Entry", "Known", "Knowledge", "News", "OFF", "ON", "Reader", "SETTING", "VOICE", "entries", "in_chat", "mode_of", "voice", "words"]

