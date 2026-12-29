"""An Echo's sound, in the shape a call's has (:class:`..calls.audio.CallAudio`).

In: 16 kHz in pieces of 64 ms, from the wake word until the run is over. Out: 24 kHz, a
little ahead of real time, because what the Echo has can't be taken back.

The run is kept open after an answer, so that she can go on listening without the wake
word: hassmic closes the microphone at ``audio-stop``, and Wyoming has no way to ask for it
again. So that comes last. Until then the ring is set by hand: ``detection`` shows that she
listens, ``voice-stopped`` that she thinks, a new ``audio-start`` that she speaks.

Two things the Echo doesn't say, and how they are noticed:

* The microphone has closed (the mute button, or 30 s without a sign of life): no sound for
  STARVED_S. ``deaf`` is true then, and what was being said is thrown away.
* The button was pressed while she spoke. The Echo is silent from then on and stays so until
  ``audio-stop``. So once she has been interrupted, the run is closed before her next answer:
  if it was the button, the Echo begins a new one by itself.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, AsyncIterator, Callable

import numpy as np

from ..calls.audio import FADE_S, FRAME, FRAMES, RATE, STT_RATE, CallAudio

OUT_RATE = 24000             # her voice's own rate
STARVED_S = 1.5              # a piece comes every 64 ms; Wi-Fi stalls for less than this
CLOSED_S = 0.6               # what is queued on the Echo has been played, or dropped
BEGINS_S = 0.15              # …and a new run follows at once, if one does
AT_ONCE_S, WORD_S = 0.1, 0.25    # after the wake word there is sound to catch up with, after the button none
MOST = 500                   # pieces that wait for this process: half a minute
RING_S = 20.0                # hassmic gives up after 30 s of listening or thinking
LISTENING, THINKING, SPEAKING = "listening", "thinking", "speaking"


class _Out:
    """What CallAudio expects of a socket. The link does the writing."""

    def __init__(self, up: Callable[[], bool], drain: Callable[[], Any]) -> None:
        self._up, self._drain = up, drain

    async def drain(self) -> None:
        if not self._up():
            raise ConnectionError
        await self._drain()


class EchoAudio(CallAudio):
    lead_s = 0.35                              # Wi-Fi is less even than a socket

    def __init__(self, send: Callable[..., None], up: Callable[[], bool], drain: Callable[[], Any]) -> None:
        super().__init__(None, _Out(up, drain))      # type: ignore[arg-type]
        self._send = send
        self._in: asyncio.Queue[bytes | None] = asyncio.Queue()
        self.deaf = False
        self.ring, self._ring_at = LISTENING, time.monotonic()
        self._playing = False                  # an audio-start without its audio-stop
        self._odd = np.zeros(0, "<i2")
        self._interrupted = False
        self._played, self._run = asyncio.Event(), asyncio.Event()
        self.runs = 1                          # so often the wake word or the button began one
        self._closed = False
        self._first_at, self._at_once = 0.0, 0.0
        # how clearly this Echo hears them
        self._levels: list[float] = []

    # ── from the Echo ──

    def feed(self, pcm: bytes) -> None:
        if self._in.qsize() > MOST:
            return
        self._in.put_nowait(pcm)
        if any(pcm):
            now = time.monotonic()
            self._first_at = self._first_at or now
            if now - self._first_at < AT_ONCE_S:
                self._at_once += len(pcm) / 2 / STT_RATE

    @property
    def by_word(self) -> bool:
        """Did the wake word begin this, and not the button? Wyoming doesn't tell the two apart."""
        return self._at_once > WORD_S

    @property
    def closed(self) -> bool:
        return self._closed

    def played(self) -> None:
        self._played.set()

    def again(self) -> None:
        """A new run, while this one was still going on."""
        self._run.set()
        self.runs += 1
        self.deaf, self.ring, self._ring_at = False, LISTENING, time.monotonic()

    async def frames(self) -> AsyncIterator[np.ndarray]:
        """At 48 kHz, as from a call. While nothing comes, silence: the clock of whose
        turn it is runs on sound."""
        n = FRAME // FRAMES
        buf = np.zeros(0, "<i2")
        while not self._closed:
            try:
                raw = await asyncio.wait_for(self._in.get(), n / RATE if self.deaf else STARVED_S)
            except asyncio.TimeoutError:
                self.deaf = True
                yield np.zeros(n, "<i2")
                continue
            if raw is None:
                return
            self.deaf = False
            x = np.frombuffer(raw[:len(raw) // 2 * 2], "<i2")
            self._note(x)
            buf = np.concatenate([buf, np.repeat(x, RATE // STT_RATE)])
            while len(buf) >= n:
                yield buf[:n]
                buf = buf[n:]

    def _note(self, x: np.ndarray) -> None:
        """The first 0.8 s are zeros. They are of use further on: somebody who speaks on after the
        wake word gives no moment of silence to tell a voice from the room by."""
        if len(self._levels) < 400 and x.any():      # the first sentence decides
            self._levels.append(float(20 * np.log10(np.sqrt(np.mean((x / 32768.0) ** 2)) + 1e-6)))

    @property
    def clearness(self) -> float:
        """How far a voice stands out from the room, in dB. The Echo raises the level of what
        it hears, near or far, so loudness alone says little."""
        return float(np.percentile(self._levels, 90) - np.percentile(self._levels, 10)) if self._levels else 0.0

    # ── to the Echo ──

    async def play(self, pcm: np.ndarray, on_first: Any = None) -> bool:
        if self._interrupted:
            await self._afresh()
        return await super().play(pcm, on_first)

    async def _afresh(self) -> None:
        """Close the run before the next answer. Without this an answer would never be heard
        after the button; with it, a voice that cut her off has to use the wake word next time."""
        self._interrupted = False
        if not self._playing or self.deaf:
            return
        self._played.clear()
        self._run.clear()
        self._stop_playing()
        for event, secs in ((self._played, CLOSED_S), (self._run, BEGINS_S)):
            try:
                await asyncio.wait_for(event.wait(), secs)
            except asyncio.TimeoutError:
                self.deaf = True

    def stop(self) -> None:
        if self._pcm is not None and self.sent:
            end = self._louder(self._pcm[self.sent:self.sent + int(FADE_S * RATE)])
            self._write((end * np.linspace(1, 0, len(end))).astype("<i2"))
            self._interrupted = True
        super().stop()

    def show(self, ring: str) -> None:
        """What the ring says while she isn't speaking."""
        old = time.monotonic() - self._ring_at > RING_S
        if self.deaf or self._closed or (ring == self.ring and not old):
            return
        if ring == LISTENING and self.ring == LISTENING:
            self._send("voice-stopped")        # the same state again wouldn't count
        elif ring == THINKING and self.ring != LISTENING:
            self._send("detection")
        self._send("detection" if ring == LISTENING else "voice-stopped")
        self.ring, self._ring_at = ring, time.monotonic()

    def _replace(self, at: int, by: "np.ndarray | None" = None) -> None:
        """What the Echo has, it plays."""

    def _write(self, x: np.ndarray) -> None:
        if self._closed or not len(x):
            return
        if self.ring != SPEAKING or not self._playing:
            self._send("audio-start", {"rate": OUT_RATE, "width": 2, "channels": 1})
            self._playing, self.ring, self._odd = True, SPEAKING, np.zeros(0, "<i2")
        x = np.concatenate([self._odd, x.astype("<i2")])
        n = len(x) // 2 * 2
        self._odd = x[n:]
        if n:
            self._send("audio-chunk", {"rate": OUT_RATE, "width": 2, "channels": 1}, x[:n:2].tobytes())

    def _stop_playing(self) -> None:
        self._send("audio-stop")
        self._playing = False

    async def close(self) -> None:
        """The run is over: the ring goes out, and so does the microphone."""
        CallAudio.stop(self)
        if self._closed:
            return
        if self._playing:
            self._stop_playing()
        else:
            self._send("error", {"text": "", "code": "stt-no-text-recognized"})
        self._closed = True
        self._in.put_nowait(None)
