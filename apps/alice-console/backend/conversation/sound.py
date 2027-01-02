"""A client's sound, in the shape a call's has (:class:`..calls.audio.CallAudio`).

In: 16 kHz, all the time. Out: her voice's own 24 kHz, LEAD_S ahead of real time so that a
mobile network may stall for a moment. What was sent and not yet played is taken back by telling
the client to throw it away, which also makes the fade.

The line may drop. For RESUME_S everything stays as it is: silence is heard, and she waits
with what she still has to say.
"""
from __future__ import annotations

import asyncio
import time
from collections import deque
from typing import Any, AsyncIterator

import numpy as np

from ..calls.audio import FRAME, FRAMES, RATE, STT_RATE, CallAudio

OUT_RATE = 24000
RESUME_S = 20.0
STARVED_S = 0.5              # no sound for so long: the network stalls, and it counts as silence
MOST_S = 15.0                # so much sound waits for this process
STILL_MS = 5000              # at most, in one frame
WAITING = 40                 # pieces for a client that doesn't take them
BUFFERED_S = 0.2             # a client holds this much back before it plays: rather hear it twice than not
GONE_S = 2.0                 # nothing at all from the client for so long: the line is broken
FILE_URL = "/api/voice/conversation/audio/{}"
FILE_BEGINS_S = 15.0
FILE_DB = -20.0              # how loud a file is that the client plays itself, about


class _Line:
    """What CallAudio expects of a socket."""

    def __init__(self, audio: "ClientAudio") -> None:
        self._a = audio

    async def drain(self) -> None:
        a = self._a
        while not a.closed and (not a.there.is_set() or a.interrupted or len(a.out) > WAITING):
            await asyncio.sleep(0.02)
        if a.closed:
            raise ConnectionError


class ClientAudio(CallAudio):
    lead_s = 0.5

    def __init__(self) -> None:
        super().__init__(None, _Line(self))      # type: ignore[arg-type]
        self._in: deque[bytes] = deque()
        self._waiting = 0                      # bytes in it
        self._came = asyncio.Event()
        self.out: deque[bytes | dict[str, Any]] = deque()
        self.more = asyncio.Event()            # something is in ``out``
        self.there = asyncio.Event()           # a client is connected
        self._gone_at = time.monotonic()
        self.line = 0                          # which connection it is
        self.closed = False
        self.muted = False
        self.interrupted = False               # the client's system has given the sound to somebody else
        self.echoes = False                    # the client can't cancel her echo: deaf while she speaks
        self._odd = np.zeros(0, "<i2")
        self.plays_files = False               # it said so in its hello
        self._file: Any = None                 # …and plays this one
        self._file_at, self._file_since = 0, None      # where it was, and when it said that it plays from there
        self._file_over: asyncio.Event | None = None
        self._file_ended = False
        self._mixed = False                    # what played last went through here all the same
        self._fed_at = time.monotonic()        # when the client was last heard of
        self.mic_s = [0.0, 0.0]                # seconds of sound that came, and in how many
        self._words: tuple[str, Any] | None = None     # what is on the screen with what she is saying
        self._tell_words = False               # …and the client has to be told where it is in that

    # ── the connection ──

    def attach(self) -> int:
        self.line += 1
        self._tell_words = True
        self.there.set()
        return self.line

    def detach(self, line: int) -> None:
        if line == self.line:                  # else another one has taken over already
            self.there.clear()
            self._gone_at = time.monotonic()
            self.out.clear()

    def tell(self, **msg: Any) -> None:
        self.out.append(msg)
        self.more.set()

    def feed(self, pcm: bytes) -> None:
        now = time.monotonic()
        if now - self._fed_at < GONE_S:
            self.mic_s[1] += now - self._fed_at
            self.mic_s[0] += len(pcm) / 2 / STT_RATE
        self._fed_at = now
        if self.muted or self._waiting > MOST_S * STT_RATE * 2:
            return
        self._in.append(pcm[:len(pcm) // 2 * 2])
        self._waiting += len(self._in[-1])
        self._came.set()

    def still(self, ms: Any) -> None:
        """An empty room: the client sends how long instead of the sound."""
        if isinstance(ms, (int, float)) and 0 < ms <= STILL_MS:
            self.feed(bytes(int(ms * STT_RATE / 1000) * 2))

    def interrupt(self, on: bool) -> None:
        """A phone call, an alarm, a message read aloud: she waits, and goes on when it is over."""
        self.interrupted = on
        if on:
            self.take_back()

    # ── what they say ──

    async def frames(self) -> AsyncIterator[np.ndarray]:
        """At 48 kHz, as from a call. While nothing comes, silence: the clock of whose turn it is
        runs on sound."""
        n = FRAME // FRAMES
        buf, starved = np.zeros(0, "<i2"), False
        while not self.closed:
            if not self._in:
                self._came.clear()
                try:
                    await asyncio.wait_for(self._came.wait(), n / RATE if starved or self.muted else STARVED_S)
                except asyncio.TimeoutError:
                    starved = True
                    if not self.there.is_set() and time.monotonic() - self._gone_at > RESUME_S:
                        return
                    buf = np.concatenate([buf, np.zeros((n + 2) // 3 * 3, "<i2")])      # by threes, as below
                    while len(buf) >= n:
                        yield buf[:n]
                        buf = buf[n:]
                continue
            starved = False
            raw = self._in.popleft()
            self._waiting -= len(raw)
            x = np.frombuffer(raw, "<i2")
            if self.echoes and self._pcm is not None:
                x = np.zeros_like(x)
            buf = np.concatenate([buf, np.repeat(x, RATE // STT_RATE)])
            while len(buf) >= n:
                yield buf[:n]
                buf = buf[n:]

    # ── what she says ──

    async def play(self, pcm: np.ndarray, on_first: Any = None) -> bool:
        self.aside_over()
        self._full_until = 0.0                 # nothing has to be written over here
        self._tell_words = True
        try:
            return await super().play(pcm, on_first)
        finally:
            self._words = None

    def show(self, key: str, words: Any) -> None:
        self._words = (key, words) if words is not None else None

    def _tell_them(self) -> None:
        """Before the first sound they belong to, and again if some of it got lost: the times count from the
        sound that comes next."""
        self._tell_words = False
        if self._words is None or self._pcm is None:
            return
        key, w = self._words
        gone = self.sent * 1000 // RATE
        self.tell(type="words", id=key, n=w.n, text=w.text, at=[max(0, t - gone) for t in w.at], by=w.by)

    def aside_over(self) -> None:
        if self._aside is not None:
            self._aside = None
            self.take_back()

    def stop(self) -> None:
        self._stop.set()
        if self._pcm is not None and self.sent:
            self.sent, self._pcm = self._at(), None
            self.take_back()

    def take_back(self) -> None:
        """What the client hasn't played it throws away."""
        self.out = deque(x for x in self.out if isinstance(x, dict))
        self._odd = np.zeros(0, "<i2")
        self.tell(type="stop")
        self._tell_words = True

    @property
    def gain(self) -> float:
        return self._gain

    @gain.setter
    def gain(self, gain: float) -> None:
        """From what comes next on: sending the last half second again would be heard as a stutter."""
        self._gain = gain

    def _replace(self, at: int, by: "np.ndarray | None" = None) -> None:
        """Nothing waits for silence here (CallAudio does this to a tunnel's buffer)."""

    def _write(self, x: np.ndarray) -> None:
        if self.closed or self.interrupted or not self.there.is_set() or not len(x):
            self._tell_words = True            # that much is lost
            return
        if self._tell_words:
            self._tell_them()
        x = np.concatenate([self._odd, x.astype("<i2")])
        n = len(x) // 2 * 2
        self._odd = x[n:]
        if n:
            self.out.append(x[:n:2].tobytes())
            self.more.set()

    # ── a file ──
    # Mixed here like on a call, or, for a client that says it can, played by the client from an
    # address: then it has the file's own quality, and nothing of it goes through here.

    async def file_play(self, tape: Any, at: int) -> bool:
        # A short sound is there sooner than any address, and a page has none: it is made while they listen.
        self._mixed = tape.short or getattr(tape, "mixed", False)
        if not self.plays_files or self._mixed:
            return await super().file_play(tape, at)
        self._file, self._file_at, self._file_since = tape, at, None
        self._file_over, self._file_ended = asyncio.Event(), False
        self.tell(type="player", op="load", id=tape.id, url=FILE_URL.format(tape.id), at_ms=round(at * 1000 / RATE),
                  title=tape.title or tape.path.stem)
        self.tell(type="player", op="volume", id=tape.id, gain=self._file_gain)
        self.tell(type="player", op="play", id=tape.id)
        over, asked = self._file_over, time.monotonic()
        while self._file is tape and not over.is_set():
            if self._file_since is None and time.monotonic() - asked > FILE_BEGINS_S:
                raise OSError("the client doesn't play it")
            try:
                await asyncio.wait_for(over.wait(), 1)
            except asyncio.TimeoutError:
                pass
        if self._file is tape:
            self._file = None
        return self._file_ended and over is self._file_over

    def file_news(self, state: str, at: int) -> bool:
        """The client says where it is. False: it can't know yet what it was told last."""
        if self._file is None or state != "playing" and self._file_since is None:
            return False
        self._file_at = at
        self._file_since = time.monotonic() if state == "playing" else None
        if state == "ended":
            self._file_ended = True
            self._file_over.set()
        return True

    @property
    def rolling(self) -> bool:
        return self._file is not None or super().rolling

    @property
    def file_at(self) -> int:
        if not self.plays_files or self._tape is not None or self._mixed:
            return super().file_at
        since = self._file_since if self._file is not None else None
        return self._file_at + (int((time.monotonic() - since) * RATE) if since is not None else 0)

    def file_off(self) -> int:
        if self.plays_files and self._tape is None:
            self._file_at, tape, self._file = self.file_at, self._file, None
            self._file_since = None
            self._file_over.set()
            self.tell(type="player", op="pause", id=tape.id)       # it answers with the exact place
            at = self._file_at
        else:
            at = super().file_off() - int(BUFFERED_S * RATE)
        if not self.muted and (gap := time.monotonic() - self._fed_at) > GONE_S:
            at -= int(gap * RATE)              # the line broke that long ago, and only now it is known
        return max(0, at)

    def _file_quiet(self) -> None:
        self.take_back()

    _file_ahead_off = _file_quiet

    def _again(self, at: int) -> None:
        self.take_back()
        self.sent = at

    @property
    def file_gain(self) -> float:
        return self._file_gain

    @file_gain.setter
    def file_gain(self, gain: float) -> None:
        self._file_gain = gain
        if getattr(self, "_file", None) is not None:
            self.tell(type="player", op="volume", id=self._file.id, gain=gain)

    @property
    def level(self) -> float:
        # What the client plays isn't known here, only that it does.
        return max(super().level, FILE_DB if self._file is not None and self._file_since is not None else -120.0)

    async def close(self) -> None:
        self.stop()
        self.closed = True
        self._came.set()
        self.more.set()
