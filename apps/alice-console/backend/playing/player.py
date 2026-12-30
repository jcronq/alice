"""What plays in a conversation, on whatever device.

* Somebody speaks, to her or to anybody: it stops, at once and really (:meth:`Player.he_speaks`,
  from the voice detection, before there is a word). It never only gets quieter for him.
* It goes on only when they say so: by :mod:`.words` at once, or by Alice's tool in a turn on what
  they have just said. No clock, no end of a call or an interruption starts it again. If they
  have said something else since, that request is too old and does nothing.
* It goes on where it stopped. The place is written down every few seconds, per person.
* When *she* says something meanwhile, it is turned down for as long as that takes.
* Short sounds (:meth:`Player._play_short`) are played as they are, one or several in a row, and she says
  nothing over them. They are over in a moment, so one that has begun is played to its end, and what
  they say after it is an answer. A book that was on keeps its place.
* Of a book she has the words that were read out, and only up to where they have come.

How the sound gets there is the line's business (:meth:`..calls.audio.CallAudio.file_play`).
"""
from __future__ import annotations

import asyncio
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

import numpy as np

from .. import voice
from ..calls.audio import RATE, to_stt
from .library import MOST, Item, Library, _words
from .places import Places, Said
from .tape import BEHIND_S, Short, Tape
from .words import Wish, again, understand

if TYPE_CHECKING:
    from ..calls.session import Call

log = logging.getLogger("alice-console.calls")

SAVE_S = 5.0
NEAR_S = 900.0               # so long after it stopped a bare "go on" still means it
DISK_S = 15.0                # the disk may be another machine's
STRETCH_S = 10.0             # so much of a book is written down at a time
CUT_S = 3.0                  # …ending where it is quietest in the last part of that
HEARD_S = 30.0               # after a jump: only when so much was heard have they come that far
LATELY = 1200                # characters of the book that the quick one sees
MOST_TEXT = 24000            # …and that Alice gets at a time
GAP_S = 0.6                  # between short sounds, if nobody says how much
AFTER_S = 0.3                # …and before she says anything
MOST_SHORT = 12              # in a row
UNDER = 0.2                  # how loud it is while she speaks

_KINDS = {"books": "An audiobook", "music": "Music", "sounds": "A recording"}
#: Another machine's disk can hang. Then these hang, and not the threads that hear.
_disk = ThreadPoolExecutor(3, "playing-disk")
#: One thread, so what is written is written in order.
_notes = ThreadPoolExecutor(1, "playing-notes")


def folder() -> Path:
    return voice.SETTINGS_FILE.parent / "audio"


async def from_disk(fn: Callable[..., Any], *a: Any) -> Any:
    return await asyncio.wait_for(asyncio.get_running_loop().run_in_executor(_disk, fn, *a), DISK_S)


def _note(fn: Callable[..., Any], *a: Any) -> None:
    def write() -> None:
        try:
            fn(*a)
        except Exception as e:  # noqa: BLE001
            log.warning("playing: a note couldn't be written: %s", type(e).__name__)

    _notes.submit(write)


def spoken_time(s: float) -> str:
    h, m, s = int(s) // 3600, int(s) // 60 % 60, int(s) % 60
    return " ".join(x for x in (f"{h} h" if h else "", f"{m} min" if m else "", f"{s} s" if s or not (h or m) else "") if x)


class Player:
    def __init__(self, call: "Call", library: Library | None) -> None:
        """``library``: None, it isn't on for them."""
        self._call, self._library = call, library
        self._places = Places(folder(), call.who.id)
        self.item: Item | None = None
        self.n = 0                             # which of its files
        self.playing = False                   # or about to
        self.turn = 0                          # their last one
        self.voices = 0                        # how often a voice has begun
        self._at = 0                           # samples into that file, while it doesn't play
        self._tape: Tape | None = None
        self._about: dict[str, Any] = {}       # of a file that isn't open: chapter, duration
        self._ended = False                    # all of it was played
        self._reached = (0, 0.0)               # the furthest they have come: file, seconds
        self._from = 0                         # where it began to play last
        self._said: Said | None = None
        self._noted_to = 0                     # the words are written down to here
        self._stretches: asyncio.Queue[tuple[Said, int, int, np.ndarray]] = asyncio.Queue()
        self._task: asyncio.Task | None = None
        self._busy = asyncio.Lock()
        self._here = False                     # it has played in this conversation
        self._stopped_at = 0.0
        self._saved_at = 0.0
        self.alone = False                     # a short sound: she waits with what she has to say
        self._short: tuple[list[Item], list[Short], float] | None = None      # what was played last, if it was that
        self._short_task: asyncio.Task | None = None

    # ── what the conversation tells it ──

    @property
    def on(self) -> bool:
        return self._library is not None

    async def begin(self) -> None:
        """What they were in the middle of last time stands ready, and is silent."""
        if self._library is None:
            return
        try:
            last = await asyncio.wrap_future(_notes.submit(lambda: self._places.last))
            item = await from_disk(self._library.get, last) if last else None
            if item is not None and self.item is None:
                await self._take(item)
        except Exception as e:  # noqa: BLE001 — then they have to say what
            log.info("playing: what was on last isn't there: %s", type(e).__name__)
        await self._write_down()

    def he_speaks(self) -> None:
        if self.playing:
            self.pause()

    def under(self, on: bool) -> None:
        """She speaks, or has finished."""
        if self.on and self._call._audio is not None:
            self._call._audio.file_gain = UNDER if on else 1.0

    def mind(self) -> None:
        """Ten times a second."""
        if self.alone:                         # that is no silence to be filled
            self._call._quiet_since = self._call._active_at = time.monotonic()
        if not self.playing or not self._audio.rolling:
            return
        now = time.monotonic()
        self._call._active_at = now            # nobody hangs up on a book
        if self._tape is not None and self._tape.error:
            self.pause()
            self._call.say("Sorry, I can't play that any further. Something is wrong with the file.")
            return
        self._come_to(self._now)
        self._stretch(self._now)
        if now - self._saved_at > SAVE_S:
            self._save()

    def pause(self) -> None:
        if self._short_task is not None and not self._short_task.done():
            if self.alone and self._audio.rolling:
                self._audio.file_off()
            self._short_task.cancel()
        if not self.playing:
            return
        self.playing, self._stopped_at = False, time.monotonic()
        if self._audio.rolling:
            self._at = self._audio.file_off()
        if self._task is not None:
            self._task.cancel()
        self._come_to(self._at)
        self._stretch(self._at, rest=True)
        self._save()

    def close(self) -> None:
        self.pause()
        self._shut()

    def reported(self, tape: Any, state: Any, at_ms: Any) -> None:
        """A client that plays the file itself says where it is."""
        if (self._tape is None or tape != self._tape.id or isinstance(at_ms, bool)
                or not isinstance(at_ms, (int, float)) or not 0 <= at_ms < 1e9):
            return
        at = int(at_ms * RATE / 1000)
        if self.playing:
            if self._audio.file_news(str(state), at) and state == "paused":      # its system did that
                self.pause()
        elif state == "paused":                # exactly there
            self._at = at
            self._save()

    def file_of(self, tape: str) -> Path | None:
        """For the client that fetches it."""
        if self._tape is None or self._tape.id != tape or self.item is None or self._tape.path not in self.item.files:
            return None
        return self.item.file(self.item.files.index(self._tape.path))

    # ── what they say ──

    def understand(self, text: str, she_said: str, busy: bool) -> Wish | None:
        """``busy``: she is in the middle of an answer, so "go on" is for her."""
        if self._short is not None and not busy and (wish := again(text)) is not None:
            return wish
        if self.item is None:
            return None
        near = self._here and self._short is None and not busy and (self.playing or time.monotonic() - self._stopped_at < NEAR_S)
        return understand(text, near=near, she_said=she_said)

    def obey(self, wish: Wish) -> None:
        if wish.do == "pause":
            self.pause()
        else:
            self._call._spawn(self._obey(wish, self.voices))

    async def _obey(self, wish: Wish, voices: int) -> None:
        try:
            async with self._busy:
                if wish.do == "again":
                    self._start_short(voices)
                    return
                if wish.do == "seek":
                    await self._seek(by_s=wish.by_s, chapter=wish.chapter)
                why = self._start(voices)
            if why == "echo":
                self._call.say("I can't play that here. This device doesn't cancel its echo, so I wouldn't hear you over it.")
        except Exception as e:  # noqa: BLE001
            self._failed(e)

    # ── what Alice asks for ──

    async def ask(self, req: dict[str, Any]) -> dict[str, Any]:
        """Her tool (alice_speaking/tools/calls.py). ``live``: it is a turn on what this person has just
        said, in the message from ``at``."""
        if self._library is None:
            return {"ok": False, "error": "off"}
        do, voices = str(req.get("do") or ""), self.voices
        try:
            if do == "find":
                return await self._find(str(req.get("what") or ""), str(req.get("kind") or ""))
            if do == "play":
                async with self._busy:
                    return await self._play(req, voices)
            if do == "again" and self._short is not None:
                why = self._too_late(req) or self._start_short(voices)
                return {"ok": not why, "now": self.line(), **({"error": why} if why else {})}
            if self.item is None:
                return {"ok": False, "error": "nothing"}
            if do == "text":
                return {"ok": True, "now": self.line(), "text": self.text(str(req.get("what") or ""), req.get("minutes"))}
            if do == "pause":
                self.pause()
            elif do == "stop":
                self._stop()
                return {"ok": True, "now": "Nothing is playing. The place is kept."}
            elif do in ("resume", "seek"):
                async with self._busy:
                    if do == "seek":
                        await self._seek(by_s=_seconds(req.get("by_s")), to_s=_seconds(req.get("to_s")), chapter=req.get("chapter"))
                    why = self._too_late(req) or self._start(voices)
                if why:
                    return {"ok": False, "error": why, "now": self.line()}
            elif do != "status":
                return {"ok": False, "error": "unknown"}
            return {"ok": True, "now": self.line()}
        except LookupError:
            return {"ok": False, "error": "no_chapter", "now": self.line()}
        except Exception as e:  # noqa: BLE001
            log.warning("playing: %s: %s", do, type(e).__name__)
            return {"ok": False, "error": "unreadable"}

    async def _find(self, what: str, kind: str) -> dict[str, Any]:
        found = ([i.id for i in await from_disk(self._library.find, what, kind)] if what.strip()
                 else await from_disk(self._library.names, kind))
        return {"ok": True, "items": found[:60], "more": max(0, len(found) - 60)}

    async def _play(self, req: dict[str, Any], voices: int) -> dict[str, Any]:
        if why := self._too_late(req):
            return {"ok": False, "error": why}
        several, items = req.get("sounds"), []
        for what in several[:MOST_SHORT] if isinstance(several, list) and several else [req.get("what")]:
            item, found = await from_disk(self._library.pick, str(what or ""), "sounds" if several else str(req.get("kind") or ""))
            if item is None:
                return {"ok": False, "error": "which" if found else "not_found", "items": [i.id for i in found[:MOST]]}
            items.append(item)
        if several or item.kind == "sounds" and len(item.files) == 1:
            try:
                return await self._play_short(items, _seconds(req.get("gap_s")), voices)
            except ValueError:                 # it is longer: a recording like any other
                if several:
                    return {"ok": False, "error": "not_short"}
        self.pause()
        self._shut()
        await self._take(item)
        if req.get("from_start") is True:
            self.n, self._at, self._ended = 0, 0, False
        await self._open()
        why = self._start(voices)
        return {"ok": not why, "now": self.line(), **({"error": why} if why else {})}

    async def _play_short(self, items: list[Item], gap: float | None, voices: int) -> dict[str, Any]:
        if any(len(i.files) > 1 for i in items):
            raise ValueError
        sounds = await asyncio.gather(*(from_disk(lambda i=i: Short(i.file(0))) for i in items))
        self.pause()
        self._short = items, sounds, GAP_S if gap is None else min(10.0, max(0.0, gap))
        why = self._start_short(voices)
        return {"ok": not why, "now": self.line(), **({"error": why} if why else {})}

    def _start_short(self, voices: int) -> str:
        if voices != self.voices:
            return "speaking"
        self.pause()
        self._short_task = self._call._spawn(self._run_short(voices))
        return ""

    async def _run_short(self, voices: int) -> None:
        call, (_, sounds, gap) = self._call, self._short
        try:
            while call._busy or call._over_her or call._turns.hearing:
                await asyncio.sleep(0.02)
            self.alone = True                  # nothing comes between that look and this
            for n, sound in enumerate(sounds):
                if n:
                    await asyncio.sleep(gap)
                if voices != self.voices or not await self._audio.file_play(sound, 0):
                    return                     # they have something to say
            await asyncio.sleep(AFTER_S)
        finally:
            self.alone = False
            call._quiet_since = time.monotonic()
            call._wake.set()

    def _too_late(self, req: dict[str, Any]) -> str:
        """Is this really a turn on what they said last? Only then it is they who want it."""
        if req.get("live") is not True:
            return "not_asked"
        turn = self._call._ours.get(str(req.get("at") or ""))
        return "spoke_again" if turn is not None and self.turn > turn else ""

    # ── what plays ──

    @property
    def _audio(self) -> Any:
        return self._call._audio

    @property
    def _now(self) -> int:
        return self._audio.file_at if self.playing and self._audio.rolling else self._at

    async def _take(self, item: Item) -> None:
        """This one, where they were."""
        place = await asyncio.wrap_future(_notes.submit(self._places.get, item.id))
        names = [f.name for f in item.files]
        n = place.get("file", 0)
        if not isinstance(n, int) or not 0 <= n < len(names) or names[n] != place.get("name"):
            n = names.index(place["name"]) if place.get("name") in names else 0
            place = place if place.get("name") in names else {}
        self.item, self.n, self._at = item, n, int(float(place.get("at") or 0) * RATE)
        self._ended, self._about = place.get("ended") is True, place
        r = place.get("reached") or [0, 0.0]
        self._reached = (int(r[0]), float(r[1]))
        self._said = await asyncio.wrap_future(_notes.submit(Said, folder(), item.id)) if item.kind == "books" else None

    async def _open(self) -> Tape:
        """The file they are in."""
        item, n = self.item, self.n
        if self._tape is not None and self._tape.path == item.files[n] and not self._tape.error:
            return self._tape
        self._shut()
        wanted = True

        def open_() -> Tape:
            t = Tape(item.file(n)).open()
            t.path = item.files[n]             # as it is compared above
            if not wanted:
                t.close()
            return t

        try:
            self._tape = await from_disk(open_)
        except BaseException:
            wanted = False
            raise
        return self._tape

    def _shut(self) -> None:
        if self._tape is not None:
            self._about = self._place()
            self._tape.close()
            self._tape = None

    def _start(self, voices: int) -> str:
        """Unless a voice has begun since that was wished for. Returns why not."""
        if voices != self.voices:
            return "speaking"
        if getattr(self._audio, "echoes", False):
            return "echo"
        if self.playing:
            return ""
        if self._ended:
            self.n, self._at, self._ended = 0, 0, False
        self.playing, self._here, self._short = True, True, None
        self._from = self._noted_to = self._at
        self._task = self._call._spawn(self._run())
        return ""

    async def _run(self) -> None:
        call = self._call
        try:
            while call._busy or call._over_her or call._turns.hearing:     # she has something to say first
                await asyncio.sleep(0.05)
            while True:
                tape = await self._open()
                if not await self._audio.file_play(tape, self._at):
                    self.playing = False       # the line is gone
                    return
                self._come_to(self._audio.file_at)
                self._stretch(self._audio.file_at, rest=True)
                if self.n + 1 >= len(self.item.files):
                    break
                self.n, self._at, self._from, self._noted_to = self.n + 1, 0, 0, 0
                self._save()
            self.playing, self._ended, self._stopped_at = False, True, time.monotonic()
            self._at = self._audio.file_at
            self._save()
        except Exception as e:  # noqa: BLE001
            self.playing = False
            if self._audio.rolling:
                self._audio.file_off()
            self._failed(e)

    def _failed(self, e: Exception) -> None:
        log.warning("playing: %s", type(e).__name__)
        self._call.say("There is no such chapter." if isinstance(e, LookupError) else "Sorry, I can't get at that file right now.")

    def _stop(self) -> None:
        self.pause()
        self._save(last=False)
        self._shut()
        self.item = None

    async def _seek(self, *, by_s: float | None = None, to_s: float | None = None, chapter: Any = None) -> None:
        was, at = self.n, self._now
        self.pause()
        tape = await self._open()
        if chapter is not None:
            n, at = self._chapter(tape, chapter, at)
        elif to_s is not None:
            n, at = was, int(max(0.0, to_s) * RATE)
        else:
            n, at = was, at + int((by_s or 0) * RATE)
            while at < 0 and n > 0:            # into the file before
                n -= 1
                self.n = n
                at += int((await self._open()).duration * RATE)
            while n + 1 < len(self.item.files) and at >= (length := int((await self._open()).duration * RATE)) > 0:
                n += 1
                self.n = n
                at -= length
        self.n, self._ended = n, False
        end = (await self._open()).duration
        self._at = max(0, min(at, int(max(0.0, end - 1) * RATE)) if end else at)
        self._save()

    def _chapter(self, tape: Tape, want: Any, at: int) -> tuple[int, int]:
        """Where a chapter begins: +1, -1 or 0 from here on, "12" for the twelfth, or a part of its
        name. A book in files has a file for each."""
        files = len(self.item.files) > 1
        names = [f.stem for f in self.item.files] if files else [t for _, t in tape.chapters]
        here = self.n if files else max((i for i, (s, _) in enumerate(tape.chapters) if s * RATE <= at + RATE), default=0)
        if isinstance(want, int) and not isinstance(want, bool):
            i = here + want
        else:
            text = str(want).strip().lower()
            if text.isdigit():                 # "Chapter 10" may be the third file
                called = [k for k, x in enumerate(names) if text in (w.lstrip("0") for w in _words(x))]
                i = called[0] if len(called) == 1 else int(text) - 1
            else:
                i = next((k for k, x in enumerate(names) if text and text in x.lower()), -1)
        if not 0 <= i < len(names):
            raise LookupError
        return (i, 0) if files else (self.n, int(tape.chapters[i][0] * RATE))

    # ── where they are ──

    def _come_to(self, at: int) -> None:
        here = (self.n, at / RATE)
        if here > self._reached and ((self.n, self._from / RATE - 1) <= self._reached or at - self._from > HEARD_S * RATE):
            self._reached = here

    def _place(self) -> dict[str, Any]:
        at, t = self._now / RATE, self._tape
        about = self._about
        if t is not None:
            chapter = next((x for s, x in reversed(t.chapters) if s <= at + 0.5), "")
            about = {"of": round(t.duration, 1), "chapter": chapter}
        return {"file": self.n, "name": self.item.files[self.n].name, "at": round(at, 3), "ended": self._ended,
                "reached": [self._reached[0], round(self._reached[1], 3)],
                "of": about.get("of", 0), "chapter": about.get("chapter", "")}

    def _save(self, *, last: bool = True) -> None:
        self._saved_at = time.monotonic()
        if self.item is not None:
            _note(lambda i=self.item.id, p=self._place(): self._places.save(i, p, last=last))

    @property
    def news(self) -> str:
        """For her, with every message: only if something was on in this conversation."""
        return self.line() if self._here or self._short is not None else ""

    def line(self) -> str:
        """What there is, in a sentence, for Alice."""
        if self._short is not None:
            return f"Short sounds, played just now: {', '.join(i.id for i in self._short[0])}."
        if self.item is None:
            return ""
        p, files = self._place(), len(self.item.files)
        state = "is playing" if self.playing else "has been played to the end" if self._ended else "is paused"
        where = [f'in the chapter "{p["chapter"]}"'] if p["chapter"] else []
        if files > 1:
            where.append(f'in part {self.n + 1} of {files}, "{Path(p["name"]).stem}"')
        of = f" of {spoken_time(p['of'])}" if p["of"] else ""
        out = f'{_KINDS[self.item.kind]}, "{self.item.title}" ({self.item.id}), {state} {", ".join([*where, spoken_time(p["at"]) + of + " into it"])}.'
        if self._reached > (self.n, p["at"] + HEARD_S):
            f, s = self._reached
            out += f" They have heard further than that once, up to {f'part {f + 1}, ' if files > 1 else ''}{spoken_time(s)}."
        return out

    def text(self, words: str = "", minutes: Any = None) -> str:
        """What was read out, only as far as they have come. ``words``: where these come up, else
        the last ``minutes``."""
        if self._said is None:
            return ""
        parts = self._said.up_to(*self._reached)
        if want := {w for w in _words(words) if len(w) > 2}:
            hits = sorted(range(len(parts)), key=lambda i: (-len(want & set(_words(parts[i][3]))), -i))
            hits = [i for i in hits[:12] if want & set(_words(parts[i][3]))]
            parts = [parts[i] for i in sorted({k for i in hits for k in (i - 1, i, i + 1) if 0 <= k < len(parts)})]
        else:
            left, kept = 60 * (minutes if isinstance(minutes, (int, float)) and minutes > 0 else 10), []
            for p in reversed(parts):
                if left <= 0:
                    break
                kept.append(p)
                left -= p[2] - p[1]
            parts = kept[::-1]
        out, size = [], 0
        for f, a, _, t in reversed(parts):
            row = f"[{f'part {f + 1}, ' if len(self.item.files) > 1 else ''}{spoken_time(a)}] {t}"
            size += len(row)
            if size > MOST_TEXT:
                break
            out.append(row)
        return "\n".join(reversed(out))

    def lately(self) -> str:
        """For the quick one: what there is, and the last that was read."""
        if self._short is not None:
            return self.line()
        if self.item is None or not self._here:
            return ""
        read = " ".join(t for *_, t in self._said.up_to(self.n, self._now / RATE)[-6:])[-LATELY:] if self._said is not None else ""
        return self.line() + (f"\nThe last that was read out: … {read}" if read else "")

    # ── the words of a book ──

    def _stretch(self, here: int, *, rest: bool = False) -> None:
        """What was played since the last one, to be written down."""
        if self._said is None or self._tape is None or here <= self._noted_to:
            return
        if (known := self._said.covers(self.n, self._noted_to / RATE)) is not None:
            self._noted_to = int(known * RATE)
            return
        a = max(self._noted_to, here - int((BEHIND_S - 5) * RATE))
        if here - a < (0.5 if rest else STRETCH_S) * RATE:
            return
        # A client that plays the file itself doesn't need this tape, so nobody else reads on in it.
        x = (self._tape.take if self._audio.plays_files else self._tape.look)(a, here - a)
        if len(x) < here - a and not rest:
            return
        if not rest:                           # not in the middle of a word
            n = RATE // 20
            tail = np.abs(x[-int(CUT_S * RATE):].astype("float32"))
            loud = tail[:len(tail) // n * n].reshape(-1, n).mean(axis=1)
            x = x[:len(x) - len(tail) + (int(loud.argmin()) + 1) * n]
        if len(x):
            self._noted_to = a + len(x)
            self._stretches.put_nowait((self._said, self.n, a, x))

    async def _write_down(self) -> None:
        while True:
            said, n, a, x = await self._stretches.get()
            try:
                async with voice._STT_SEM:
                    text, _ = await asyncio.to_thread(voice.engines()[0].words_of, to_stt(x).astype("float32") / 32768)
                said.add(n, a / RATE, (a + len(x)) / RATE, text)
            except Exception as e:  # noqa: BLE001 — then she doesn't know that part
                log.warning("playing: a part of a book couldn't be written down: %s", type(e).__name__)


def _seconds(x: Any) -> float | None:
    return float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) and abs(x) < 1e6 else None

