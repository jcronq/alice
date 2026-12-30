"""The sounds of pages: made once, kept by the hash of what is said and in whose voice.

``<key>.mp3`` and beside it ``<key>.json``: whether it is whole, the pages it belongs to, and where each
sentence begins (as hashes: the words themselves aren't kept). While it is being made it is ``<key>.part``
and grows; whoever listens reads behind.

**A length before there is one.** A player that may seek needs to know the size at once. So the address
carries one, ``?n=``, that is rather too big; what is there is sent, what isn't yet is waited for, and when the
sound turns out shorter, the rest is silence. The page knows the real length by then and stops there.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any, AsyncIterator, Protocol

from .voice import BYTES_S, FRAME, frames, silence

log = logging.getLogger("alice-console.reading")

VERSION = 1                      # of text.py and the voice: another number, other sounds
KEEP_BYTES = 600 * 1024 * 1024   # 21 hours
KEEP_DAYS = 30                   # after it was last heard
CHUNK = 32 * 1024
AHEAD = 2                        # sentences made when a page is opened: a browser begins with about that much
UNHEARD = 8                      # so many beginnings are kept that nobody has tapped yet
TAIL = 16 * 1024                 # the end is silence for sure: players look there first, for a title
KEY_RE = re.compile(r"[0-9a-f]{40}")


class Says(Protocol):
    async def say(self, text: str, voice: str) -> bytes: ...


def _h(*what: Any) -> str:
    return hashlib.sha256(json.dumps(what, ensure_ascii=False).encode()).hexdigest()


# ``voice`` everywhere here: "<voice>", or "<voice>#<what else changes how it sounds>".

def key_of(said: list[tuple[str, float]], voice: str) -> str:
    return _h(VERSION, voice, said)[:40]


def mark(text: str, voice: str) -> str:
    return _h(VERSION, voice, text)[:20]


def guess_bytes(seconds: float) -> int:
    """Whole frames, a good deal more than it will be."""
    return frames(seconds * 1.12 + 6) * FRAME


class Failed(Exception):
    pass


class Making:
    """One sound that is being made."""

    def __init__(self, key: str, page: str, said: list[tuple[str, float]], voice: str, path: Path) -> None:
        self.key, self.pages, self.said, self.voice, self.path = key, {page}, said, voice, path
        self.marks: list[list[Any]] = []       # [mark, first byte, last + 1]
        self.old: dict[str, Any] = {}          # sentences that are there already
        self.size = 0
        self.done = self.failed = False
        self.heard = False                     # somebody has tapped: make all of it
        self.wanted = time.monotonic()         # the latest one asked for is made first
        self.asked: list[int] = []             # sentences wanted before their turn (somebody jumped there), the first one first
        self.ahead: dict[str, bytes] = {}      # …and those that are made
        self._grew = asyncio.Event()

    def add(self, data: bytes) -> None:
        with open(self.path, "ab") as fh:
            fh.write(data)
        self.size += len(data)
        self.tell()

    def tell(self) -> None:
        self._grew.set()
        self._grew = asyncio.Event()

    async def more(self) -> None:
        await self._grew.wait()


class Sounds:
    def __init__(self, folder: Path, voice: Says) -> None:
        self.folder, self._voice = folder, voice
        self._making: dict[str, Making] = {}
        self._task: asyncio.Task | None = None
        self._swept = False

    # ─── what is there ───

    def _file(self, key: str, kind: str) -> Path:
        return self.folder / f"{key}.{kind}"

    def meta(self, key: str) -> dict[str, Any] | None:
        """Of a sound that is whole."""
        try:
            d = json.loads(self._file(key, "json").read_text())
            return d if isinstance(d, dict) and self._file(key, "mp3").is_file() else None
        except (OSError, ValueError):
            return None

    def size(self, key: str) -> tuple[int, bool]:
        """(bytes so far, whole?)"""
        if job := self._making.get(key):
            return job.size, job.done
        return (self._file(key, "mp3").stat().st_size, True) if self.meta(key) else (0, False)

    def marks(self, key: str) -> list[list[Any]]:
        if job := self._making.get(key):
            return job.marks
        return (self.meta(key) or {}).get("marks") or []

    def belongs(self, key: str, page: str) -> bool:
        """Has this sound been made of that page?"""
        if job := self._making.get(key):
            return page in job.pages
        return page in ((self.meta(key) or {}).get("pages") or [])

    def put(self, name: str, data: bytes) -> Path:
        """A sound that was made elsewhere, for as long as it is being heard. Blocks."""
        self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = self._file(_h("by hand", name, hashlib.sha256(data).hexdigest())[:40], "mp3")
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as fh:
            fh.write(data)
        return path

    # ─── making ───

    def want(self, key: str, page: str, said: list[tuple[str, float]], voice: str, *, all_: bool = True) -> None:
        """Have it made, if it isn't there; or only its beginning."""
        if job := self._making.get(key):
            job.wanted = time.monotonic()
            job.pages.add(page)
            job.heard |= all_
            self._go()
            return
        if meta := self.meta(key):
            if page not in meta["pages"]:
                self._write_meta(key, {**meta, "pages": [*meta["pages"], page]})
            os.utime(self._file(key, "mp3"))
            return
        self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.folder, 0o700)
        path = self._file(key, "part")
        job = self._making[key] = Making(key, page, said, voice, path)     # first, so that nobody clears the file away
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600))
        job.add(silence() * frames(0.15))          # there is something to send at once
        job.heard = all_
        for old in sorted((j for j in self._making.values() if not j.heard), key=lambda j: j.wanted)[:-UNHEARD]:
            del self._making[old.key]
            old.path.unlink(missing_ok=True)
        self._go()

    def _go(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._work())

    async def _work(self) -> None:
        if not self._swept:
            self._swept = True
            await asyncio.to_thread(self._sweep)
        while todo := [j for j in self._making.values() if j.asked or j.heard or len(j.marks) < min(AHEAD, len(j.said))]:
            job = max(todo, key=lambda j: (bool(j.asked), j.heard, j.wanted))
            try:
                if job.asked:
                    await self._ahead(job)
                else:
                    await self._next(job)
            except Exception as e:  # noqa: BLE001 — this page has no sound; the next one may
                log.warning("reading: a page can't be read out (%s)", e if isinstance(e, RuntimeError) else type(e).__name__)
                job.failed = True
                job.path.unlink(missing_ok=True)
            if job.done or job.failed:
                self._making.pop(job.key, None)
                job.tell()

    async def _ahead(self, job: Making) -> None:
        """A sentence that isn't its turn yet."""
        i = job.asked.pop(0)
        name = mark(job.said[i][0], job.voice)
        if i < len(job.marks) or name in job.ahead:
            return
        if not job.marks and not job.old:
            job.old = await asyncio.to_thread(self._older, job)
        old = job.old.get(name)
        job.ahead[name] = old() if old else b""
        if not job.ahead[name]:
            job.ahead[name] = await self._voice.say(job.said[i][0], job.voice.partition("#")[0])
        job.tell()

    async def sentence(self, key: str, i: int) -> bytes:
        """The sound of one sentence, without the silence before it. If it isn't made yet, it comes before
        everything else. Of a sound that :meth:`want` was called for."""
        while True:
            job = self._making.get(key)
            if job is None or i < len(job.marks):
                _, a, b = self.marks(key)[i]       # IndexError: that sound failed, or has been cleared away
                path = job.path if job else self._file(key, "mp3")
                try:
                    return await asyncio.to_thread(_cut, path, a, b)
                except FileNotFoundError:
                    if job is None or path == job.path:
                        raise
                    continue                       # it has just become whole, and has its final name
            if data := job.ahead.get(mark(job.said[i][0], job.voice)):
                return data
            if i not in job.asked:
                job.asked.append(i)
                self._go()
            await job.more()
            if job.failed:
                raise Failed

    async def _next(self, job: Making) -> None:
        """One more sentence; or all that an older sound of the same page has already."""
        if not job.marks:
            job.old = await asyncio.to_thread(self._older, job)
        while len(job.marks) < len(job.said):
            text, before = job.said[len(job.marks)]
            name = mark(text, job.voice)
            old = job.old.get(name)
            data = job.ahead.get(name) or (old() if old else b"")
            fresh = not data
            if fresh:
                data = await self._voice.say(text, job.voice.partition("#")[0])
            if self._making.get(job.key) is not job:
                return                             # given up meanwhile
            quiet = silence() * frames(before)
            at = job.size + len(quiet)
            job.marks.append([name, at, at + len(data)])
            job.add(quiet + data)
            if fresh or job.asked:
                break                              # somebody may want another page more
            await asyncio.sleep(0)
        if len(job.marks) == len(job.said):
            job.add(silence() * frames(0.5))
            whole = self._file(job.key, "mp3")
            os.replace(job.path, whole)
            job.path = whole
            self._write_meta(job.key, {"pages": sorted(job.pages), "marks": job.marks})
            job.done = True
            await asyncio.to_thread(self._sweep)

    def _older(self, job: Making) -> dict[str, Any]:
        """The sentences that other sounds of this page have: after a small change only the new ones are made."""
        found: dict[str, Any] = {}
        for path in self.folder.glob("*.json"):
            if not KEY_RE.fullmatch(path.stem):
                continue
            meta = self.meta(path.stem)
            if not meta or not job.pages.intersection(meta["pages"]):
                continue

            def cut(a: int, b: int, sound: Path = self._file(path.stem, "mp3")) -> bytes:
                try:
                    with open(sound, "rb") as fh:
                        fh.seek(a)
                        data = fh.read(b - a)
                    return data if len(data) == b - a else b""
                except OSError:
                    return b""

            for name, a, b in meta["marks"]:
                found[name] = lambda a=a, b=b, cut=cut: cut(a, b)
        return found

    def _write_meta(self, key: str, meta: dict[str, Any]) -> None:
        tmp = self._file(key, "tmp")
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
            json.dump(meta, fh)
        os.replace(tmp, self._file(key, "json"))

    def _sweep(self) -> None:
        """What nobody has listened to for long goes, and the oldest when it is too much."""
        now, kept = time.time(), []
        for p in self.folder.iterdir():
            if p.suffix in (".part", ".tmp") and p.stem not in self._making and now - p.stat().st_mtime > 60:
                p.unlink(missing_ok=True)
            elif p.suffix == ".mp3" and p.stem not in self._making:
                st = p.stat()
                kept.append((st.st_mtime, st.st_size, p))
        total = sum(s for _, s, _ in kept)
        for at, size, p in sorted(kept):
            if now - at > KEEP_DAYS * 86400 or total > KEEP_BYTES:
                total -= size
                p.unlink(missing_ok=True)
                p.with_suffix(".json").unlink(missing_ok=True)

    # ─── sending ───

    async def read(self, key: str, start: int, end: int, n: int) -> AsyncIterator[bytes]:
        """Bytes ``start`` to ``end`` (that one, too) of a sound that is ``n`` bytes long."""
        job = self._making.get(key)
        path = job.path if job else self._file(key, "mp3")
        with open(path, "rb") as fh:               # stays readable when it is renamed or cleared away
            at = start
            while at <= end:
                size, done = (job.size, job.done) if job else (os.fstat(fh.fileno()).st_size, True)
                if at < size:
                    fh.seek(at)
                    data = fh.read(min(CHUNK, end + 1 - at, size - at))
                elif done or at >= n - TAIL:
                    k = min(CHUNK, end + 1 - at)
                    skip = at % FRAME
                    data = (silence() * ((skip + k) // FRAME + 1))[skip:skip + k]
                elif job.failed:
                    raise Failed
                else:
                    job.wanted = time.monotonic()
                    await job.more()
                    continue
                at += len(data)
                yield data

    def close(self) -> None:
        if self._task:
            self._task.cancel()
        self._making.clear()


def _cut(path: Path, a: int, b: int) -> bytes:
    with open(path, "rb") as fh:
        fh.seek(a)
        return fh.read(b - a)


def seconds(size: int) -> float:
    return round(size / BYTES_S, 2)
