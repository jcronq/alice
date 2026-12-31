"""What plays in a conversation, on whatever device.

* Somebody speaks, to her or to anybody: it stops, at once and really (:meth:`Player.he_speaks`), with
  their first word. A cough, a door or its own echo has none. It never only gets quieter for him.
* If nothing was said after all, it goes on by itself, from a little before (:meth:`Player._after_sound`).
* Once something was said it goes on only when they say so: by :mod:`.words` at once, or by Alice's tool in a
  turn on what they have just said. No clock, no end of a call or an interruption starts it again. If they
  have said something else since, that request is too old and does nothing.
* It goes on where it stopped. The place is written down every few seconds, per person.
* When *she* has something to say meanwhile, it stops as well, and goes on by itself when she is done
  (:meth:`Player.hold`), if they have said nothing. Whatever can wait doesn't interrupt it (:mod:`..calls.duo`).
* "Pause" gets a word from her at once (:meth:`Player.ahead`), else nobody knows whether it was heard.
* Short sounds (:class:`Row`) are played as they are, one or several in a row, and she says
  nothing over them. They are over in a moment, so one that has begun is played to its end, and what
  they say after it is an answer. A book that was on keeps its place.
* All of it stands in the one queue for what they hear (:meth:`..calls.session.Call.in_turn`): what was asked
  for first is heard first, and Alice's tool learns what was really heard, not what was asked for.
* Rows can stand ready (``next_up``), decoded and with their announcement made. Then "go" or "next" starts
  one at once, without a turn of hers.
* Of a book she has the words that were read out, and only up to where they have come.
* A page of the console is played like a book (:mod:`.pages`). One she has called to read to them stands ready, and "go" starts it.

How the sound gets there is the line's business (:meth:`..calls.audio.CallAudio.file_play`).
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import random
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

import numpy as np

from .. import voice
from ..calls.answer import Speech, sentences
from ..calls.audio import RATE, to_stt
from ..calls.phrases import PAUSED
from .library import MOST, Item, Library, _words
from .pages import KIND, PageItem, Reading, Shelf
from .places import Places, Said
from .tape import BEHIND_S, Short, Tape
from .words import Wish, again, go, next_one, nearly, to_section, understand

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
ANNOUNCED_S = 0.35           # between what she says about a sound and the sound
MOST_READY = 40              # rows that stand ready
READY_NEAR_S = 600.0         # so long "next" means them
VOICES_AHEAD = 3             # so many of their announcements are made beforehand
MOST_ANNOUNCED = 300         # characters
NOTHING_S = 2.0              # it has stopped for a sound: without a word for so long, it goes on
AGAIN_S = 1.5                # …from so much earlier
UNSURE_S = 60.0              # …and for so long only words stop it, or a crying child would every few seconds
ASKED_S = 10.0               # it has begun so short a while ago that "yes" may be the answer to her question
BACK_S = 0.5                 # she has finished: so long after it the book goes on
RECENT_S = 30.0              # it stopped so short a while ago that "go on" means it, whatever she is saying
CLOSE_S = 15.0               # …and that a short word is taken for the one it sounds like
ACKED_S = 6.0                # "Paused." is said once for one wish
WAIT_S = 20.0                # so long Alice's tool waits until it was heard

_KINDS = {"books": "An audiobook", "music": "Music", "sounds": "A recording"}
CALLED_FOR_S = 300.0         # so long after they picked up "go" means the page she has called to read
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


@dataclass(eq=False)
class Row:
    """Short sounds, one after the other, and what she says before them."""

    items: list[Item]
    sounds: list[Short]
    gap: float = GAP_S
    announce: str = ""
    voice: list[np.ndarray] = field(default_factory=list)      # …made beforehand
    first: Speech | None = None                # …in the queue
    cue: Speech | None = None                  # its own place there
    begun: bool = False
    heard: int = 0                             # so many of them
    over: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def names(self) -> str:
        return ", ".join(i.id for i in self.items)

    def line(self) -> str:
        if not self.over.is_set():
            return f"{'playing now' if self.begun else 'waiting for their turn, not heard yet'}: {self.names}"
        ids = [i.id for i in self.items]
        out = [f"played just now: {', '.join(ids[:self.heard])}"] if self.heard else []
        if self.heard < len(ids):
            out.append(f"not heard, because they spoke: {', '.join(ids[self.heard:])}")
        return ". ".join(out)


class Player:
    def __init__(self, call: "Call", library: Library | None, pages: Shelf | None = None) -> None:
        """``library``: None, it isn't on for them. ``pages``: those of the console they may open."""
        self._call, self._library, self._pages = call, library, pages if library is not None else None
        self._read: Reading | None = None      # the page they listen to; ``item`` is a PageItem then
        self._called_for = False               # she has called to read it, and it hasn't begun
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
        self._row: Row | None = None           # what was asked for last, if it was that
        self._row_sounds: tuple[Short, ...] = ()
        self._rows: list[Row] = []             # waiting or playing
        self.next_up: deque[Row] = deque()     # ready, for when they say so
        self._ready_at = 0.0
        self._ready_heard = False              # one of them was played
        self._asked_go = False                 # she wants to know whether they said "go"
        self._cue: Speech | None = None        # a book's place in the queue
        self._now_please = False               # it begins before anything that can wait
        self._rolls = asyncio.Event()          # it is heard, or won't be
        self._held: asyncio.Task | None = None      # she speaks, and it waits for her; or it was a sound
        self._for_sound = False                # …it was
        self._unsure_until = self._began_at = 0.0
        self._acked_at = float("-inf")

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
            if self.item is not None:          # she has called for something else
                last = ""
            if last.startswith(f"{KIND}/"):
                item = (await self._pages.pick(last))[0] if self._pages is not None else None
            else:
                item = await from_disk(self._library.get, last) if last else None
            if item is not None and self.item is None:
                await self._take(item)
        except Exception as e:  # noqa: BLE001 — then they have to say what
            log.info("playing: what was on last isn't there: %s", type(e).__name__)
        await self._write_down()

    async def ready(self, what: str) -> dict[str, Any]:
        """She is about to call them to read this page: it is made before they pick up, and begins when they say so.
        Returns why not: ``error``, and perhaps ``items``, which it could be."""
        if self._pages is None:
            return {"error": "off"}
        try:
            got = await self._which(what, KIND)
            if isinstance(got, dict):
                return got
            await self._take(got)
            await self._open()
        except Exception as e:  # noqa: BLE001
            log.warning("playing: a page can't be made ready: %s", type(e).__name__)
            return {"error": "no_text" if isinstance(e, ValueError) else "unreadable"}
        self._called_for = True
        return {}

    def he_speaks(self, kind: str, stop: bool = False, **sound: int) -> None:
        """``kind``: "words", or "voice" for one that lasts, and no word is known yet. ``stop``: they said "stop" or
        the like, so it stays paused whatever else is heard. ``sound``: for the log."""
        # Before it has begun she may be announcing it, and that may be her own voice coming back.
        if not self.playing or not self._rolling and self._call._speaking or kind == "voice" and time.monotonic() < self._unsure_until:
            return
        back = int(AGAIN_S * RATE) if self._rolling else 0
        self._pause(kind, **sound)
        if stop:
            return
        self._held, self._for_sound = self._call._spawn(self._after_sound(self.turn, kind, back)), True

    async def _after_sound(self, turn: int, kind: str, back: int) -> None:
        """Were there words? Then they come as a message (:meth:`they_said`), and it stays paused."""
        call, quiet = self._call, time.monotonic()
        while time.monotonic() - quiet < NOTHING_S:
            await asyncio.sleep(0.05)
            if call._busy or call._over_her or call._turns.hearing or call._finals:
                quiet = time.monotonic()
        self._held = None
        if self.turn != turn:
            return
        if kind == "voice":
            self._unsure_until = time.monotonic() + UNSURE_S
        self._at = max(0, self._at - back)
        log.info("playing: nothing was said, it goes on")
        self._start(self.voices, now=True)

    def lets_pass(self, she_asked: bool) -> bool:
        """They have said "yeah" or the like, or coughed: that is nothing to a book, unless it answers her."""
        return ((self._rolling or self._held is not None and self._for_sound)
                and not (she_asked and time.monotonic() - self._began_at < ASKED_S))

    def just_played(self, n: int, ago: float) -> np.ndarray:
        """The ``n`` samples of it that were heard up to ``ago`` seconds ago."""
        if self._tape is None or not self._rolling:
            return np.zeros(0, "<i2")
        return (self._tape.take if self._audio.plays_files else self._tape.look)(
            max(0, self._now - int(ago * RATE) - n), n)      # as in _stretch

    @property
    def _rolling(self) -> bool:
        """The book itself, not a short sound before it."""
        return self.playing and self._audio is not None and self._audio.rolling and not self.alone

    def they_said(self, turn: int) -> None:
        """A sentence of theirs is over. What was waiting to be played was for the one before."""
        self.turn = turn
        self._release()
        self._drop_waiting()

    def _drop_waiting(self) -> None:
        for row in [r for r in self._rows if not r.begun]:
            self._off(row)
        if self.playing and not self._rolling:
            self._pause()

    @property
    def heard(self) -> bool:
        """A book or music, right now, or as soon as she has finished speaking."""
        return self._held is not None or self._rolling or self.playing and self._now_please

    @property
    def busy(self) -> bool:
        """Something plays, or is about to."""
        return self.playing or self._held is not None or bool(self._rows)

    def hold(self) -> None:
        """She begins to speak. A book stops for that, and goes on when she has finished: it was she who interrupted it."""
        if self._held is None and self._rolling:
            self._pause("her")
            self._held, self._for_sound = self._call._spawn(self._after_her(self.turn)), False

    async def _after_her(self, turn: int) -> None:
        call, quiet = self._call, None
        while True:
            await asyncio.sleep(0.05)
            if call._busy or call._over_her or call._turns.hearing or call._finals:      # or they answer
                quiet = None
                continue
            quiet = quiet or time.monotonic()
            if time.monotonic() - quiet >= BACK_S:
                self._held = None
                if self.turn == turn:
                    self._start(self.voices, now=True)
                return

    def _release(self) -> None:
        """It stays paused."""
        if self._held is not None:
            self._held.cancel()
            self._held = None

    def forget(self) -> None:
        """Private mode has ended: what stands ready may have been announced for one person only."""
        self.next_up.clear()
        self._drop_waiting()

    def mind(self) -> None:
        """Ten times a second."""
        if self.alone:                         # that is no silence to be filled
            self._call._quiet_since = self._call._active_at = time.monotonic()
        if not self._rolling:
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
        """Whatever plays or waits."""
        for row in list(self._rows):
            self._off(row)
        self._pause()

    def _off(self, row: Row) -> None:
        for sp in (row.first, row.cue):
            if sp is not None and not (sp is row.cue and row.begun):
                sp.dropped = True
        if row.begun:                          # its loop sees to the rest
            row.sounds = row.sounds[:0]
            if self.alone and self._audio.rolling:
                self._audio.file_off()
        else:
            self._done(row)
        self._call._wake.set()

    def _done(self, row: Row) -> None:
        row.over.set()
        if row in self._rows:
            self._rows.remove(row)

    def _pause(self, why: str = "asked", **sound: int) -> None:
        """``why``: "words", "voice", "her" (she speaks), or "asked": by them, by Alice, or something else is to play."""
        self._release()
        if not self.playing:
            return
        rolled = self._rolling
        log.info("playing: stopped %s", json.dumps(
            {"by": why, **sound, "after_s": round(time.monotonic() - self._began_at, 1) if rolled else 0}))
        self.playing, self._stopped_at = False, time.monotonic()
        if rolled:
            self._at = self._audio.file_off()
        if self._task is not None:
            self._task.cancel()
        if self._cue is not None:
            self._cue.dropped = True
        self._rolls.set()
        self._call._wake.set()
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
        """``busy``: she is in the middle of an answer, so "go on" is for her, unless something has only just stopped."""
        now, asked, self._asked_go = time.monotonic(), self._asked_go, False
        if self._called_for and she_said and not self.playing and now - self._call._began_at < CALLED_FOR_S and go(text):
            return Wish("resume")
        if self.next_up and now - self._ready_at < READY_NEAR_S:
            if (wish := next_one(text, she_said=she_said, first=not self._ready_heard, asked=asked)) is not None:
                return wish
        if self._row is not None and not busy and (wish := again(text)) is not None:
            return wish
        if self.item is None:
            return None
        ago = 0.0 if self.playing or self._held is not None else now - self._stopped_at
        near = self._here and self._row is None and ago < (RECENT_S if busy else NEAR_S)
        if self._read is not None and (near or self._called_for) and (wish := to_section(text, self._read.finds)) is not None:
            return wish
        if (wish := understand(text, near=near, she_said=she_said)) is None and near and ago < CLOSE_S:
            wish = nearly(text)
        return wish

    def ahead(self, text: str) -> bool:
        """They have paused, and this is what they said, if that was all. "Pause" is answered now and not
        when their turn is over: it has stopped already, and if they go on, nothing is lost."""
        if self.item is None or self._row is not None or self._call._speaking:
            return False
        near = self._here and (self.playing or time.monotonic() - self._stopped_at < CLOSE_S)
        wish = (understand(text, near=near) or nearly(text)) if near else None
        if wish is None or wish.do != "pause":
            return False
        self._pause()
        self._acknowledge()
        return True

    def _acknowledge(self) -> None:
        if (now := time.monotonic()) - self._acked_at < ACKED_S:
            return
        self._acked_at = now
        call = self._call
        ready = [x for p in PAUSED if (x := call._phrases.sound(p)) is not None]
        if ready and not call._speaking:       # beside the queue: it is their turn still
            call._spawn(self._audio.aside(random.choice(ready)))
        else:
            call.say(PAUSED[0])

    def obey(self, wish: Wish) -> None:
        if wish.do == "pause":
            self.pause()
            self._acknowledge()
        elif wish.do == "sure":
            self._asked_go = True
            self._call._say_and_know("Go, or no?")
        elif wish.do in ("next", "again"):
            row = self._take_next() if wish.do == "next" else self._again()
            if row is not None:
                self._queue(row, by="rule")
        else:
            self._call._spawn(self._obey(wish, self.voices))

    async def _obey(self, wish: Wish, voices: int) -> None:
        try:
            async with self._busy:
                if wish.do == "seek":
                    await self._seek(by_s=wish.by_s, to_s=wish.to_s, chapter=wish.chapter)
                why = self._start(voices, now=True)
            if why == "echo":
                self._call.say("I can't play that here. This device doesn't cancel its echo, so I wouldn't hear you over it.")
            elif why == "company":
                self._call.say("Not now. Tell me when it's just us.")
        except Exception as e:  # noqa: BLE001
            self._failed(e)

    # ── what Alice asks for ──

    async def ask(self, req: dict[str, Any]) -> dict[str, Any]:
        """Her tool (alice_speaking/tools/calls.py). ``live``: it is a turn on what this person has just
        said, in the message from ``at``."""
        if self._library is None:
            return {"ok": False, "error": "off"}
        do, voices = str(req.get("do") or ""), self.voices
        got = await self._ask(do, req, voices)
        if got.get("ok") is True and do in ("play", "again", "pause", "stop", "resume", "seek") and self._call.duo is not None:
            self._call.duo.did(str(req.get("at") or ""))
        if (wait := got.pop("wait", None)) is None:
            return got
        try:                                   # she is told what they have heard, and not what was asked for
            await asyncio.wait_for(wait.over.wait() if isinstance(wait, Row) else self._rolls.wait(), WAIT_S)
        except asyncio.TimeoutError:
            pass                               # the line says that it still waits
        if isinstance(wait, Row):
            if wait.over.is_set() and not wait.heard:
                got = {**got, "ok": False, "error": "not_heard"}
            return {**got, "now": self._short_line(wait)}
        return {**got, "now": self.line()}

    async def _ask(self, do: str, req: dict[str, Any], voices: int) -> dict[str, Any]:
        try:
            if do == "find":
                return await self._find(str(req.get("what") or ""), str(req.get("kind") or ""))
            if do == "play":
                async with self._busy:
                    return await self._play(req, voices)
            if do == "prepare":
                return await self._prepare(req) or {"ok": True, "now": self.line()}
            if do == "again" and self._row is not None:
                if why := self._too_late(req):
                    return {"ok": False, "error": why, "now": self.line()}
                return self._queue(self._again())
            if do == "stop":
                self.next_up.clear()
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
                return {"ok": True, "wait": self._cue}
            elif do != "status":
                return {"ok": False, "error": "unknown"}
            return {"ok": True, "now": self.line()}
        except LookupError:
            return {"ok": False, "error": "no_chapter", "now": self.line()}
        except Exception as e:  # noqa: BLE001
            log.warning("playing: %s: %s", do, type(e).__name__)
            return {"ok": False, "error": "unreadable"}

    async def _find(self, what: str, kind: str) -> dict[str, Any]:
        found = [] if kind == KIND else ([i.id for i in await from_disk(self._library.find, what, kind)] if what.strip()
                                         else await from_disk(self._library.names, kind))
        if self._pages is not None and (kind == KIND or not kind and what.strip()):
            try:
                found += [f"{i.id} ({i.title})" for i in await self._pages.find(what)]
            except PermissionError:
                if kind == KIND:
                    return {"ok": False, "error": "not_allowed"}
            except Exception as e:  # noqa: BLE001 — the books are there all the same
                if kind == KIND:
                    raise
                log.info("playing: the pages can't be listed: %s", type(e).__name__)
        return {"ok": True, "items": found[:60], "more": max(0, len(found) - 60)}

    async def _play(self, req: dict[str, Any], voices: int) -> dict[str, Any]:
        if why := self._too_late(req):
            return {"ok": False, "error": why}
        if req.get("next_up") and (wrong := await self._prepare(req)):
            return wrong
        several = req.get("sounds")
        if several:
            items, wrong = await self._items(several, "sounds")
            if wrong:
                return wrong
            item: Any = items[0]
        else:
            item = await self._which(str(req.get("what") or ""), str(req.get("kind") or ""))
            if isinstance(item, dict):
                return item
            items = [item]
        if several or item.kind == "sounds" and len(item.files) == 1:
            try:
                row = await self._load(items, req)
            except ValueError:                 # it is longer: a recording like any other
                if several:
                    return {"ok": False, "error": "not_short"}
            else:
                if self.next_up and self.next_up[0].items == items:      # they have asked for it in other words
                    self._take_next()
                return self._queue(row)
        if isinstance(item, PageItem) and item.private and not self._alone_with_them:
            return {"ok": False, "error": "company"}
        self._pause()
        self._shut()
        try:
            await self._take(item)
        except ValueError:
            if isinstance(item, PageItem):
                return {"ok": False, "error": "no_text"}
            raise
        if req.get("from_start") is True:
            self._to_the_start()
        elif req.get("chapter") not in (None, "") and self._read is not None:
            self._read.go(section=req["chapter"])
        await self._open()
        why = self._start(voices, announce=_line(req.get("announce")))
        return {"ok": False, "error": why, "now": self.line()} if why else {"ok": True, "wait": self._cue}

    async def _which(self, what: str, kind: str) -> "Item | PageItem | dict[str, Any]":
        """What they mean, or what to tell Alice about it. Without a kind, books and the like come first."""
        item, found, pages = None, [], []
        if kind != KIND and not what.strip().startswith(f"{KIND}/"):
            item, found = await from_disk(self._library.pick, what, kind)
        if item is None and self._pages is not None and kind in ("", KIND):
            try:
                item, pages = await self._pages.pick(what)
            except PermissionError:
                if kind == KIND:
                    return {"ok": False, "error": "not_allowed"}
        if item is not None:
            return item
        return {"ok": False, "error": "which" if found or pages else "not_found",
                "items": [*(i.id for i in found[:MOST]), *(f"{i.id} ({i.title})" for i in pages[:MOST])]}

    # ── short sounds ──

    async def _items(self, wanted: Any, kind: str) -> tuple[list[Item], dict[str, Any] | None]:
        items: list[Item] = []
        for what in wanted[:MOST_SHORT] if isinstance(wanted, list) else ():
            item, found = await from_disk(self._library.pick, str(what or ""), kind)
            if item is None:
                return [], {"ok": False, "error": "which" if found else "not_found", "items": [i.id for i in found[:MOST]]}
            items.append(item)
        return items, None if items else {"ok": False, "error": "not_found"}

    @staticmethod
    async def _load(items: list[Item], how: dict[str, Any]) -> Row:
        if any(len(i.files) > 1 for i in items):
            raise ValueError
        sounds = await asyncio.gather(*(from_disk(lambda i=i: Short(i.file(0))) for i in items))
        gap = _seconds(how.get("gap_s"))
        return Row(items, list(sounds), GAP_S if gap is None else min(10.0, max(0.0, gap)), _line(how.get("announce")))

    async def _prepare(self, req: dict[str, Any]) -> dict[str, Any] | None:
        """These stand ready, in this order, instead of any before. Returns what is wrong with them."""
        rows, wanted = [], req.get("next_up")
        for n, x in enumerate(wanted[:MOST_READY] if isinstance(wanted, list) else (), 1):
            x = x if isinstance(x, dict) else {}
            if not _line(x.get("announce")):
                return {"ok": False, "error": "no_announcement", "n": n}
            items, wrong = await self._items(x.get("sounds"), "sounds")
            if wrong:
                return {**wrong, "n": n}
            try:
                rows.append(await self._load(items, x))
            except ValueError:
                return {"ok": False, "error": "not_short", "n": n}
        if not rows:
            return {"ok": False, "error": "not_found"}
        self.next_up, self._ready_at, self._ready_heard = deque(rows), time.monotonic(), False
        self._call._spawn(self._make_voices())
        return None

    async def _make_voices(self) -> None:
        """What is said before the next ones."""
        for row in list(self.next_up)[:VOICES_AHEAD]:
            if not row.voice:
                try:
                    row.voice = [await self._call._phrases.make(s) for s in sentences(row.announce)]
                except Exception as e:  # noqa: BLE001 — then it is made when it is needed
                    log.info("playing: an announcement couldn't be made: %s", type(e).__name__)
                    return

    def _take_next(self) -> Row | None:
        if not self.next_up:
            return None
        row = self.next_up.popleft()
        self._ready_at, self._ready_heard = time.monotonic(), True
        self._call._spawn(self._make_voices())
        return row

    def _again(self) -> Row:
        return Row(self._row.items, [*self._row_sounds], self._row.gap)

    def _queue(self, row: Row, *, by: str = "her") -> dict[str, Any]:
        """It is heard when its turn has come."""
        self._pause()
        self._row, self._row_sounds = row, tuple(row.sounds)
        self._rows.append(row)
        asked = time.monotonic()
        row.cue = Speech("", "sound", run=lambda: self._run_row(row, by, asked))
        items = [row.cue]
        if row.announce:
            items.insert(0, first := self._announcement(row.announce, row.voice))
            row.first = first
        self._call.in_turn(items, at_once=by == "rule")
        return {"ok": True, "wait": row}

    def _announcement(self, text: str, made: "list[np.ndarray] | tuple" = ()) -> Speech:
        sp = Speech(text)
        for n, (sentence, pcm) in enumerate(zip(sentences(text), made)):
            self._call._add_sound(sp, pcm, sentence, last=n == len(made) - 1)
        if made:
            sp.made = True
        else:
            self._call._make(sp)
        return sp

    def _announced(self, sp: Speech | None) -> None:
        """It was said, and both of her have to know."""
        if sp is not None and self._call.duo is not None:
            self._call.duo.lines.append(self._call.duo._line("quick", sp.text))

    async def _run_row(self, row: Row, by: str, asked: float) -> None:
        call, voices, n = self._call, self.voices, 0
        if row.over.is_set():
            return
        try:
            if row.first is not None and not row.first.said:       # they broke in on that
                return
            self._announced(row.first)
            row.begun = self.alone = True      # she waits with what she has to say
            if row.first is not None:
                await asyncio.sleep(ANNOUNCED_S)
            while n < len(row.sounds):
                if n:
                    await asyncio.sleep(row.gap)
                if voices != self.voices and (n or row.first is not None):      # they have something to say
                    return
                if not n:
                    self._log_wait(by, asked, row)
                if n >= len(row.sounds) or not await self._audio.file_play(row.sounds[n], 0):
                    return
                n += 1
                row.heard = n
            if n:
                await asyncio.sleep(AFTER_S)
        finally:
            self.alone = False
            self._done(row)
            call._quiet_since = time.monotonic()
            call._wake.set()

    def _log_wait(self, by: str, asked: float, row: Row | None = None) -> None:
        """What they have waited for it. No names."""
        now = time.monotonic()
        log.info("playing: times %s", json.dumps({
            "by": by, "kind": "sounds" if row is not None else "file", "announced": row is not None and row.first is not None,
            "asked_ms": round((now - asked) * 1000), "word_ms": round(now * 1000 - self._call._heard_until)}))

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
        return self._audio.file_at if self._rolling else self._at

    @property
    def _alone_with_them(self) -> bool:
        return self._call.private is True

    async def _take(self, item: "Item | PageItem") -> None:
        """This one, where they were."""
        if isinstance(item, PageItem):         # as it is now: it may have changed
            read = await self._pages.read(item)
            self._shut()
            self.item, self._read, self._said = PageItem(item.name, read.script.page.title or item.title), read, None
            self.n, self._at, self._ended, self._about = 0, read.at, False, {}
            return
        place = await asyncio.wrap_future(_notes.submit(self._places.get, item.id))
        names = [f.name for f in item.files]
        n = place.get("file", 0)
        if not isinstance(n, int) or not 0 <= n < len(names) or names[n] != place.get("name"):
            n = names.index(place["name"]) if place.get("name") in names else 0
            place = place if place.get("name") in names else {}
        self._shut()
        self._read = None
        self.item, self.n, self._at = item, n, int(float(place.get("at") or 0) * RATE)
        self._ended, self._about = place.get("ended") is True, place
        r = place.get("reached") or [0, 0.0]
        self._reached = (int(r[0]), float(r[1]))
        self._said = await asyncio.wrap_future(_notes.submit(Said, folder(), item.id)) if item.kind == "books" else None

    async def _open(self) -> Tape:
        """The file they are in."""
        if self._read is not None:
            if self._tape is None or self._tape.error:
                self._shut()
                self._tape = await self._read.open()
                self._at = self._from = self._read.at
            return self._tape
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

    def _to_the_start(self) -> None:
        self.n, self._at, self._ended = 0, 0, False
        if self._read is not None:
            self._tape = None
            self._read.begin()

    def _shut(self) -> None:
        if self._read is not None:
            self._read.shut()
            self._tape = None
        elif self._tape is not None:
            self._about = self._place()
            self._tape.close()
            self._tape = None

    def _start(self, voices: int, *, announce: str = "", now: bool = False) -> str:
        """Unless a voice has begun since that was wished for. Returns why not. ``now``: they have just said so,
        or she had only interrupted it. What she still wants to say and can wait doesn't come before it."""
        if voices != self.voices:
            return "speaking"
        if getattr(self._audio, "echoes", False):
            return "echo"
        if self.playing:
            return ""
        if isinstance(self.item, PageItem) and self.item.private and not self._alone_with_them:
            return "company"
        self._called_for = False
        if self._ended:
            self._to_the_start()
        self._release()
        self._now_please = now
        self.playing, self._here, self._row, self._acked_at = True, True, None, float("-inf")
        self.next_up.clear()                   # "next" and "go on" mean this now
        self._from = self._noted_to = self._at
        self._rolls = rolls = asyncio.Event()
        go, asked = asyncio.Event(), time.monotonic()

        async def its_turn() -> None:
            self._announced(first)
            if first is not None:
                await asyncio.sleep(ANNOUNCED_S)
            go.set()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(rolls.wait(), DISK_S)

        first = self._announcement(announce) if announce else None
        self._cue = Speech("", "sound", run=its_turn)
        self._task = self._call._spawn(self._run(go, rolls, asked))
        self._call.in_turn([*([first] if first else []), self._cue], first=now)
        return ""

    async def _run(self, go: asyncio.Event, rolls: asyncio.Event, asked: float) -> None:
        try:
            await self._open()                 # while she still says something
            await go.wait()
            self._log_wait("file", asked)
            self._began_at = time.monotonic()
            asyncio.get_running_loop().call_later(0.05, rolls.set)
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
        finally:
            rolls.set()

    def _failed(self, e: Exception) -> None:
        log.warning("playing: %s", type(e).__name__)
        self._call.say(("There is no such section." if self._read is not None else "There is no such chapter.") if isinstance(e, LookupError) else "Sorry, I can't get at that file right now.")

    def _stop(self) -> None:
        self.pause()
        self._save(last=False)
        self._shut()
        self.item = self._read = None
        self._called_for = False

    async def _seek(self, *, by_s: float | None = None, to_s: float | None = None, chapter: Any = None) -> None:
        was, at = self.n, self._now
        self._pause()
        if self._read is not None:
            self._read.go(by_s=by_s, to_s=to_s, section=chapter)
            self._tape, self._ended = None, False
            await self._open()
            self._save()
            return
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
        if self._read is not None:
            self._read.come_to(at)
            return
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
        if self._read is not None:             # its place is the page's own: the Read aloud button goes on there, too
            _note(self._read.keep, self._ended)
            _note(lambda i=self.item.id: self._places.save(i, {}, last=last and not self._ended))
        elif self.item is not None:
            _note(lambda i=self.item.id, p=self._place(): self._places.save(i, p, last=last))

    @property
    def news(self) -> str:
        """For her, with every message: only if something was on in this conversation."""
        return self.line() if self._here or self._row is not None or self.next_up or self._called_for else ""

    def news_and_next(self) -> str:
        """…with a message that is about what was played, while they have asked for the next one, too."""
        return f"{self._short_line(self._row, ready=False)} When they had said this, the next one began by itself, so don't play it: {self.next_up[0].names}."

    def _short_line(self, row: Row | None, *, ready: bool = True) -> str:
        out = [f"Short sounds, {row.line()}." if row is not None else "Short sounds."]
        if ready and self.next_up:
            more = f", and {len(self.next_up) - 1} more after that" if len(self.next_up) > 1 else ""
            out.append(f'Next up, not heard yet: {self.next_up[0].names}{more}. "Go" or "next" starts it, announced, without you.')
        return " ".join(out)

    def line(self) -> str:
        """What there is, in a sentence, for Alice."""
        if self._row is not None or self.next_up:
            return self._short_line(self._row)
        if self.item is None:
            return ""
        if self._read is not None and self._called_for:
            return (f'A page of the console, "{self.item.title}" ({self.item.id}), stands ready: you have called to read it to them. '
                    f'"Go" or "yes" starts it, without you; otherwise play it. It begins {self._read.where}.')
        p, files = self._place() if self._read is None else {}, len(self.item.files)
        state = "is playing" if self._rolling else "is about to play, not heard yet," if self.playing else "has stopped for a sound and goes on by itself if nothing is said," if self._held is not None and self._for_sound else "waits until you have spoken," if self._held is not None else "has been played to the end" if self._ended else "is paused"
        if self._read is not None:
            return f'A page of the console, "{self.item.title}" ({self.item.id}), {state} {self._read.where}.'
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
        if self._read is not None:
            return self._read.text(words, minutes)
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
        if self._row is not None or self.next_up:
            return self.line()
        if self.item is None or not (self._here or self._called_for):
            return ""
        if self._read is not None:
            return self.line() + (f"\nThe last that was read out: … {read}" if (read := self._read.lately(LATELY)) else "")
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


def _line(x: Any) -> str:
    """What she says before a sound."""
    return " ".join(x.split())[:MOST_ANNOUNCED] if isinstance(x, str) else ""


def _seconds(x: Any) -> float | None:
    return float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) and abs(x) < 1e6 else None

