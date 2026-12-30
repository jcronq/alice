"""Pages of the console as something to listen to: "call me and read it to me".

What the page's Read aloud button reads (:mod:`..reading`), in the same voice, the same sound and the same place,
played like a book. Only pages that the person on the line could open in the console: every one is fetched for a
session of theirs, whatever the model asks for.

:class:`Reading` is one page with somebody listening to it. Its sentences are the unit: a place is a sentence and the
seconds into it, "go to the decisions" is the sentence that is that heading, and what was heard last is a list of
sentences. A sentence that isn't made yet is made at once (:meth:`..reading.sounds.Sounds.sentence`), so one needn't
wait for all that comes before it.
"""
from __future__ import annotations

import asyncio
import io
import logging
import re
import uuid
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import numpy as np

from ..calls.audio import RATE
from ..reading import text as _text
from ..reading.pages import ABOUT
from ..reading.reader import Reader, Script
from ..reading.voice import BYTES_S, FRAME, SAMPLES
from ..reading.voice import RATE as MADE_RATE
from .library import _words
from .tape import BEHIND_S, Tape

log = logging.getLogger("alice-console.calls")

KIND = "pages"
AHEAD_S = 30.0
LATELY = 400                 # sentences that count as heard lately
BACK_S = 120.0               # so much of them she gets, if she doesn't say how much
MOST_TEXT = 12000
UP = 2 * SAMPLES * (RATE // (2 * MADE_RATE))      # samples of a frame here
_SMALL = {"the", "a", "an", "of", "by", "and", "to", "for", "on", "in", "about", "page"}


@dataclass(frozen=True)
class PageItem:
    name: str                                  # as in reading/pages.py: "page/rings", "review/new-map", "about"
    title: str
    kind: str = KIND

    @property
    def id(self) -> str:
        return f"{KIND}/{self.name}"

    @property
    def files(self) -> tuple[Path, ...]:
        """It is one thing, and no file."""
        return (Path(self.name.replace("/", " ")),)

    @property
    def private(self) -> bool:
        """What she knows about them is read out only when they are alone with her."""
        return self.name == "about"


def _name(what: str) -> str:
    """An id as :meth:`Shelf.find` gave it, perhaps with the title behind it."""
    what = what.strip()
    return what.removeprefix(f"{KIND}/").partition(" (")[0] if what.startswith(f"{KIND}/") else what


def _telling(text: str) -> set[str]:
    found = set(_words(text))
    return found - _SMALL or found


def meant(what: str, titles: list[str]) -> int | None:
    """Which of these titles do they mean? ``None``: none, or it isn't clear."""
    want, whole = _telling(what), " ".join(_words(what))
    for same in (lambda t: " ".join(_words(t)) == whole, lambda t: bool(want) and _telling(t) == want):
        if len(hits := [i for i, t in enumerate(titles) if same(t)]) >= 1:
            return hits[0]
    if not want:
        return None

    def like(a: str, b: str) -> bool:          # "decision" and "decisions"; the recogniser doesn't hear the difference
        return a == b or min(len(a), len(b)) > 3 and (a.startswith(b) or b.startswith(a)) and abs(len(a) - len(b)) < 3

    hits = [i for i, t in enumerate(titles) if all(any(like(w, x) for x in _telling(t)) for w in want)]
    return hits[0] if len(hits) == 1 else None


class Shelf:
    """The pages one person may open."""

    def __init__(self, reader: Reader, session: Callable[[], "dict[str, Any] | None"], person: str) -> None:
        """``session``: as if they were signed in just now; ``None``, they may not open pages. ``person``: under
        whose name the places are."""
        self.reader, self._session, self.person = reader, session, person

    def session(self) -> dict[str, Any]:
        if (s := self._session()) is None:
            raise PermissionError("no pages for them")
        return s

    @property
    def open(self) -> bool:
        return self._session() is not None

    async def find(self, what: str) -> list[PageItem]:
        """The best first. Empty words: all of them."""
        s = self.session()
        names = await self.reader.pages.names(s)
        if exact := next((n for n in names if _name(what) == n[0]), None):
            return [PageItem(*exact)]
        want = _telling(what)
        if not _words(what):
            return [PageItem(*n) for n in names]

        def rate(some: list[tuple[str, str]]) -> list[tuple[float, float, tuple[str, str]]]:
            out = []
            for n in some:
                title = _telling(n[1])
                hit = len(want & (title | _telling(n[0]))) / len(want)
                if hit >= 0.5:
                    out.append((hit, len(want & title) / max(1, len(title)), n))
            return sorted(out, key=lambda r: (-r[0], -r[1]))

        rated = rate(names)
        if not rated or rated[0][0] < 1:       # perhaps a document of a review page
            near = [n[0].partition("/")[2] for _, _, n in rated if n[0].startswith("review/")]
            others = [n[0].partition("/")[2] for n in names if n[0].startswith("review/")]
            rated = rate([*names, *await self.reader.pages.documents(list(dict.fromkeys([*near, *others])), s)])
        best = max((r[0] for r in rated), default=0)
        return [PageItem(*n) for hit, _, n in rated if hit == best]

    async def pick(self, what: str) -> tuple[PageItem | None, list[PageItem]]:
        name = _name(what)
        if re.fullmatch(r"file/[^/]+/[^/]+", name):      # as it stood in an earlier list
            return PageItem(name, name.rpartition("/")[2]), []
        found = await self.find(what)
        if len(found) == 1:
            told = _telling(found[0].title) | _telling(found[0].name)
            return (found[0] if name == found[0].name or _telling(what) <= told else None), found
        i = meant(what, [f.title for f in found])
        return (found[i] if i is not None else None), found

    async def read(self, item: PageItem) -> "Reading":
        """It, as it is now, where they were. ``ValueError``: there is nothing to be read out."""
        script = await self.reader.script(item.name, self.session())
        if not script.readable:
            raise ValueError("no text")
        hand = await self._by_hand(script) if script.page.sound else None
        place, i, into = await asyncio.to_thread(self.reader.place, script, self.person)
        if hand is not None:
            i, into = 0, float(place.get("at") or 0) if place.get("key") == script.key else 0.0
        else:
            self.reader.sounds.want(script.key, script.name, script.said, script.voice)
        return Reading(self, item, script, i, into, hand)

    async def _by_hand(self, script: Script) -> Path:
        data = await self.reader.pages.sound(script.name, self.session())
        return await asyncio.to_thread(self.reader.sounds.put, script.key, data)


class PageTape:
    """The sound of a page from one sentence on, in the shape of :class:`.tape.Tape`. Sample 0 is where that
    sentence begins."""

    short, mixed = False, True
    path, title = Path("a page"), ""

    def __init__(self, sounds: Any, script: Script, first: int) -> None:
        self.id, self.error = uuid.uuid4().hex, ""
        self._sounds, self._script, self.first = sounds, script, first
        self.starts: list[tuple[int, int, int]] = []         # (sentence, from, to)
        self._from, self._buf = 0, np.zeros(0, "<i2")
        self._want, self._done = 0, False
        self._more = asyncio.Event()
        self._task = asyncio.create_task(self._make())

    async def _make(self) -> None:
        said, at = self._script.said, 0
        try:
            for i in range(self.first, len(said)):
                while at - self._want > AHEAD_S * RATE:
                    self._more.clear()
                    await self._more.wait()
                x = await asyncio.to_thread(decoded, await self._sounds.sentence(self._script.key, i))
                quiet = int(said[i][1] * RATE) if i > self.first else 0
                a = at + quiet
                at = a + len(x)
                keep = max(0, min(len(self._buf), self._want - self._from - int(BEHIND_S * RATE)))
                self._buf, self._from = np.concatenate([self._buf[keep:], np.zeros(quiet, "<i2"), x]), self._from + keep
                self.starts.append((i, a, at))
            self._done = True
        except Exception as e:  # noqa: BLE001 — the player says so
            log.warning("playing: a page can't be read any further: %s", type(e).__name__)
            self.error = type(e).__name__

    @property
    def end(self) -> int:
        return self.starts[-1][2] if self.starts else 0

    def take(self, at: int, n: int) -> np.ndarray:
        self._want = at
        self._more.set()
        return self.look(at, n)

    def look(self, at: int, n: int) -> np.ndarray:
        i = at - self._from
        return self._buf[i:i + max(0, n)] if i >= 0 else np.zeros(0, "<i2")

    def over(self, at: int) -> bool:
        return self._done and at >= self.end

    def where(self, at: int) -> tuple[int, float]:
        """The sentence that is heard there, or was last, and how many seconds of it."""
        i, a, b = next((s for s in reversed(self.starts) if s[1] <= at), (self.first, 0, at))
        return i, max(0, min(at, b) - a) / RATE

    def close(self) -> None:
        self._task.cancel()


def decoded(data: bytes) -> np.ndarray:
    """Whole frames as they were made (reading/voice.py) → what a call plays, exactly as long as they are."""
    import av

    wide = av.AudioResampler(format="s16", layout="mono", rate=RATE)
    with av.open(io.BytesIO(data), format="mp3") as box:
        out = [f.to_ndarray().reshape(-1) for frame in box.decode(audio=0) for f in wide.resample(frame)]
        out += [f.to_ndarray().reshape(-1) for f in wide.resample(None)]
    x, n = np.concatenate(out).astype("<i2") if out else np.zeros(0, "<i2"), len(data) // FRAME * UP
    return np.pad(x[:n], (0, max(0, n - len(x))))


class Reading:
    """One page, and somebody who listens to it."""

    def __init__(self, shelf: Shelf, item: PageItem, script: Script, i: int, into: float, hand: Path | None = None) -> None:
        self._shelf, self.item, self.script, self._hand = shelf, item, script, hand
        self.i, self.into = i, into            # where they are, when no tape says so
        self.tape: Any = None
        self._heard: deque[int] = deque(maxlen=LATELY)       # sentences, in the order they were heard
        self._heard_on: Any = None             # …and on which tape: only another one can go back
        self.length = _text.length_s(script.said)

    # ── where they are ──

    async def open(self) -> Any:
        """A tape, and it is at :attr:`at`."""
        if self._hand is not None:
            self.tape = await asyncio.to_thread(Tape(self._hand).open)
            self.tape.mixed, self.tape.title = True, self.item.title
        else:
            self.tape = PageTape(self._shelf.reader.sounds, self.script, self.i)
        return self.tape

    @property
    def at(self) -> int:
        """The place on a tape that was just opened."""
        return int(self.into * RATE)

    def come_to(self, at: int) -> None:
        """This sample of the tape is heard now."""
        if self.tape is None:
            return
        if self._hand is not None:
            self.into = at / RATE
            return
        self.i, self.into = self.tape.where(at)
        if self._heard_on is self.tape and self._heard and self.i < self._heard[-1]:
            self._heard.pop()                  # that had only been sent: they spoke before it was heard
        if not self._heard or self._heard[-1] != self.i:
            self._heard.append(self.i)
        self._heard_on = self.tape

    def shut(self) -> None:
        if self.tape is not None:
            self.tape.close()
            self.tape = None

    def begin(self) -> None:
        self.shut()
        self.i, self.into = 0, 0.0

    def keep(self, over: bool) -> None:
        """Blocks. ``over``: all of it was heard, so the next time it begins at the beginning."""
        i, into = (0, 0.0) if over else (self.i, self.into)
        if self._hand is not None:
            self._shelf.reader.save(self._shelf.person, self.item.name, {"key": self.script.key, "at": round(into, 2)})
        else:
            self._shelf.reader.keep(self.script, self._shelf.person, i, into)

    # ── to another place ──

    def go(self, *, by_s: float | None = None, to_s: float | None = None, section: Any = None) -> None:
        """``section``: +1, -1, 0 (this one from its beginning), its number, or words of its heading. ``LookupError``: there is none."""
        if section is not None:
            i, into = self._section(section), 0.0
        elif self._hand is not None:
            i, into = 0, max(0.0, to_s if to_s is not None else self.into + (by_s or 0))
        elif to_s is not None:
            i, into = self._walk(0, to_s)
        else:
            i, into = self._walk(self.i, self.into + (by_s or 0))
        self.shut()
        self.i, self.into = i, into

    def _seconds(self, i: int) -> float:
        """Of a sentence, with the silence before it; about, if it isn't made yet."""
        marks = self._marks
        return (self.script.said[i][1] + (marks[i][2] - marks[i][1]) / BYTES_S if i < len(marks)
                else _text.length_s([self.script.said[i]]))

    @property
    def _marks(self) -> list[Any]:
        return self._shelf.reader.sounds.marks(self.script.key)

    def _walk(self, i: int, left: float) -> tuple[int, float]:
        """To the beginning of the sentence that is so many seconds after that of sentence ``i``."""
        last = len(self.script.said) - 1
        while left < 0 and i > 0:
            i -= 1
            left += self._seconds(i)
        while i < last and left >= (s := self._seconds(i)):
            i, left = i + 1, left - s
        return i, 0.0

    @property
    def titles(self) -> list[str]:
        return [t for _, t in self.script.heads]

    def _section(self, want: Any) -> int:
        heads = self.script.heads
        if isinstance(want, int) and not isinstance(want, bool):
            here = max((k for k, (at, _) in enumerate(heads) if at <= self.i), default=-1)
            k = here + want
            if want == 0 and here < 0:
                return 0
        else:
            text = str(want).strip()
            k = meant(text, self.titles)
            if k is None and text.isdigit():
                k = next((n for n, t in enumerate(self.titles) if re.match(rf"0*{text}\b", t)), int(text) - 1)
            if k is None:
                raise LookupError
        if k == -1 and want == -1 and heads and heads[0][0] > 0:
            return 0                           # what stands above the first heading
        if not 0 <= k < len(heads):
            raise LookupError
        return heads[k][0]

    def finds(self, words: str) -> int | None:
        """Is there a section they call that?"""
        return meant(words, self.titles)

    # ── for Alice ──

    @property
    def section(self) -> str:
        at = self.script.head(self.i)
        return next((t for i, t in self.script.heads if i == at), "")

    @property
    def where(self) -> str:
        """In words: "in the section “Rings”, about 3 min of 12 min into it"."""
        from .player import spoken_time

        if self._hand is not None:
            return f"{spoken_time(self.into)} into it"
        here = _text.length_s(self.script.said[:self.i]) + self.into
        return f'{f"in the section “{self.section}”, " if self.section else ""}about {spoken_time(here)} of {spoken_time(self.length)} into it'

    def lately(self, chars: int) -> str:
        said = self.script.said
        return " ".join(said[i][0] for i in list(self._heard)[-12:])[-chars:] if self._hand is None else ""

    def text(self, words: str = "", minutes: Any = None) -> str:
        """What was heard last, sentence by sentence under its headings, so that a remark finds its place. ``words``: the
        places where these come up, among what was heard."""
        heard = list(self._heard)
        said = self.script.said
        if want := {w for w in _words(words) if len(w) > 2}:
            hits = {i for i in heard if want & set(_words(said[i][0]))}
            best = max((len(want & set(_words(said[i][0]))) for i in hits), default=0)
            hits = {i for i in hits if len(want & set(_words(said[i][0]))) == best}
            heard = [i for i in sorted(set(heard)) if {i - 1, i, i + 1} & hits]
        else:
            left, kept = 60 * minutes if isinstance(minutes, (int, float)) and minutes > 0 else BACK_S, []
            for i in reversed(heard):
                if left <= 0:
                    break
                kept.append(i)
                left -= self._seconds(i)
            heard = kept[::-1]
        out, head = [], None
        for i in heard:
            if (h := self.script.head(i)) != head:
                head = h
                out.append(f"[{next((t for k, t in self.script.heads if k == h), 'at the beginning')}]")
            if i != h:
                out.append(said[i][0])
        if heard and not want:
            out.append("(It stopped there.)")
        text = "\n".join(out)
        return text if len(text) <= MOST_TEXT else "…\n" + text[-MOST_TEXT:].partition("\n")[2]


__all__ = ["ABOUT", "KIND", "PageItem", "PageTape", "Reading", "Shelf", "meant"]
