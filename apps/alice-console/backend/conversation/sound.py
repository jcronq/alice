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

    # ── the connection ──

    def attach(self) -> int:
        self.line += 1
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
                    yield np.zeros(n, "<i2")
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
        return await super().play(pcm, on_first)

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
            return
        x = np.concatenate([self._odd, x.astype("<i2")])
        n = len(x) // 2 * 2
        self._odd = x[n:]
        if n:
            self.out.append(x[:n:2].tobytes())
            self.more.set()

    async def close(self) -> None:
        self.stop()
        self.closed = True
        self._came.set()
        self.more.set()
