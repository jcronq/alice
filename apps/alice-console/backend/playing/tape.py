"""An audio file as sound: 48 kHz, mono, from any place in it.

It is read a little ahead by a thread of its own, since the disk may be another machine's.
What was just played is kept for a while, so going on, or back a few seconds, takes no time.
"""
from __future__ import annotations

import logging
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import numpy as np

from ..calls.audio import RATE

log = logging.getLogger("alice-console.calls")

AHEAD_S, BEHIND_S = 30.0, 40.0
PIECE_S = 0.5
LEAD_IN_S = 0.5              # an MP3 needs some frames before a place to sound right there
BAND = 24000                 # what is above goes: it would come back as a hiss at the client's 24 kHz
SHORT_S = 15.0               # what counts as a short sound
BAD = 200                    # so many broken packets in a row, and it is no use
#: Only real sound files. A playlist called "x.mp3" could name any other file.
FORMATS = "mp3,mov,mp4,m4a,3gp,3g2,mj2,wav,flac,ogg,aac,aiff,asf"


class Tape:
    short = False

    def __init__(self, path: Path) -> None:
        self.path = path
        self.id = uuid.uuid4().hex             # the client knows it by this
        self.duration = 0.0                    # seconds, as the file has it
        self.title = ""
        self.chapters: list[tuple[float, str]] = []
        self.error = ""
        self._box: Any = None
        self._cond = threading.Condition()
        self._from, self._buf = 0, np.zeros(0, "<i2")
        self._new: list[np.ndarray] = []
        self._want = 0
        self._end: int | None = None           # its length in samples, once that is known
        self._closed = False
        self._thread: threading.Thread | None = None

    def open(self) -> "Tape":
        """Blocks. Raises if it can't be read."""
        import av

        self._box = av.open(str(self.path), metadata_errors="ignore",
                            options={"format_whitelist": FORMATS, "protocol_whitelist": "file"})
        if not self._box.streams.audio:
            self._box.close()
            raise ValueError("no sound in it")
        self.duration = (self._box.duration or 0) / av.time_base
        tags = {k.lower(): v for k, v in {**self._box.streams.audio[0].metadata, **self._box.metadata}.items()}
        self.title = str(tags.get("title") or "")
        for c in self._box.chapters():
            self.chapters.append((float(c["start"] * c["time_base"]),
                                  str((c.get("metadata") or {}).get("title") or "")))
        self._thread = threading.Thread(target=self._read, name="tape", daemon=True)
        self._thread.start()
        return self

    def take(self, at: int, n: int) -> np.ndarray:
        """Samples ``at`` to ``at + n``, or as many as are there. From here on is what is needed next."""
        with self._cond:
            self._want = at
            self._cond.notify()
            return self._part(at, n)

    def look(self, at: int, n: int) -> np.ndarray:
        """The same without needing it."""
        with self._cond:
            return self._part(at, n)

    def _part(self, at: int, n: int) -> np.ndarray:
        i = at - self._from
        return self._buf[i:i + max(0, n)].copy() if 0 <= i else np.zeros(0, "<i2")

    def over(self, at: int) -> bool:
        """Is that behind its end?"""
        with self._cond:
            return self._end is not None and at >= self._end

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify()

    # ── the thread ──

    def _read(self) -> None:
        try:
            while not self._closed:
                self._read_from(self._want)
        except Exception as e:  # noqa: BLE001
            log.warning("playing: a file can't be read any further: %s", type(e).__name__)
            self.error = type(e).__name__
        finally:
            self._box.close()

    def _wait(self) -> bool:
        """Until more is needed. False: from somewhere else."""
        with self._cond:
            while not self._closed:
                have = self._from + len(self._buf)
                if not self._from <= self._want <= have:
                    if self._end is None or self._want < self._from:
                        return False
                elif self._end is None and have - self._want < AHEAD_S * RATE:
                    return True
                self._cond.wait()
        return False

    def _add(self, x: np.ndarray) -> None:
        with self._cond:
            keep = max(0, min(len(self._buf), self._want - self._from - int(BEHIND_S * RATE)))
            self._buf, self._from = np.concatenate([self._buf[keep:], x]), self._from + keep

    def _read_from(self, at: int) -> None:
        import av

        stream = self._box.streams.audio[0]
        first = stream.start_time or 0
        self._box.seek(max(first, first + int((at / RATE - LEAD_IN_S) / stream.time_base)), stream=stream)
        narrow = av.AudioResampler(format="s16", layout="mono", rate=BAND)
        wide = av.AudioResampler(format="s16", layout="mono", rate=RATE)
        with self._cond:
            self._from, self._buf, self._end = at, np.zeros(0, "<i2"), None
        now, bad, new, size = None, 0, [], 0       # now: where the next sample belongs

        def put(frames: Any, *, last: bool = False) -> None:
            nonlocal now, new, size
            for f in frames:
                x = f.to_ndarray().reshape(-1).astype("<i2")
                skip = max(0, at - now)
                now += len(x)
                if skip < len(x):
                    new.append(x[skip:])
                    size += len(x) - skip
            if new and (last or size >= PIECE_S * RATE):
                self._add(np.concatenate(new))
                new, size = [], 0

        def through(frame: Any) -> list[Any]:
            out = []
            for f in narrow.resample(frame):
                f.pts = None
                out += wide.resample(f)
            return out

        for packet in self._box.demux(stream):
            try:
                frames = packet.decode()
                bad = 0
            except av.error.InvalidDataError:
                bad += 1
                if bad > BAD:
                    raise
                continue
            for f in frames:
                if now is None:
                    t = float((f.pts - first) * stream.time_base) if f.pts is not None else 0.0
                    now = round(t * RATE)
                f.pts = None
                put(through(f))
            if not new and not self._wait():
                return
        now = at if now is None else now
        put([*through(None), *wide.resample(None)], last=True)
        with self._cond:
            self._end = self._from + len(self._buf)
        self._wait()


class Short:
    """A short sound, all of it in memory, so that it begins at once. As it is: nothing is made louder,
    quieter or softer at its ends."""

    short, error, chapters = True, "", ()

    def __init__(self, path: Path) -> None:
        """Blocks."""
        t = Tape(path).open()
        try:
            if t.duration > SHORT_S:
                raise ValueError("not a short sound")
            end = time.monotonic() + 5
            t.take(0, 0)
            while not t.over(1 << 40):
                if t.error or time.monotonic() > end:
                    raise ValueError(t.error or "it takes too long")
                time.sleep(0.002)
            self._x = t.look(0, int(SHORT_S * RATE) + RATE)
        finally:
            t.close()
        self.path, self.id, self.duration = path, t.id, len(self._x) / RATE

    def take(self, at: int, n: int) -> np.ndarray:
        return self._x[at:at + max(0, n)]

    look = take

    def over(self, at: int) -> bool:
        return at >= len(self._x)
