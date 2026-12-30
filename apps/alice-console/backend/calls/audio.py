"""A call's audio: the Unix socket signal-call-tunnel opens for it.

Both ways 48 kHz, 16-bit, mono. What the caller says is read as it comes.
Alice's speech is written LEAD_S ahead of real time, because this process also
runs the speech models and can't keep a 10 ms beat; the tunnel buffers it (up
to 500 ms) and plays silence when there is nothing.

What is written ahead has to go when she is to be quiet. The tunnel keeps the
newest BUFFER_S and forgets what is older, so writing exactly that much takes the
place of all it still had to say.
"""
from __future__ import annotations

import asyncio
import io
import time
import wave
from pathlib import Path
from typing import Any, AsyncIterator

import numpy as np

RATE = 48000
STT_RATE = 16000
FRAME = 2049                 # samples per frame handed on (43 ms): what the browser's voice detection
                             # is tuned for, made a multiple of three for to_stt
FRAMES = 3                   # …which comes in so many parts
LEAD_S = 0.2                 # how far ahead speech is written
BUFFER_S = 0.5               # MAX_CAPTURE_MS in signal-call-tunnel (sandbox/call-tunnel/tunnel.patch)
FADE_S = 0.01                # no click when she is stopped
STEP_S = 0.02
DUCK_GAIN = 0.3              # <alice-chat>'s CONV_DUCK_VOLUME


def to_stt(x: np.ndarray) -> np.ndarray:
    """48 kHz int16 → 16 kHz int16 (each sample the mean of three, as the browser does)."""
    x = x[len(x) % 3:]
    return x.reshape(-1, 3).astype("int32").mean(axis=1).astype("<i2")


def _lowpass(cut: float, taps: int = 63) -> np.ndarray:
    n = np.arange(taps) - (taps - 1) / 2
    h = np.sinc(2 * cut * n) * np.hamming(taps)
    return h / h.sum()


def wav_to_call(wav: bytes) -> np.ndarray:
    """A WAV from the speech engine → 48 kHz int16 mono."""
    with wave.open(io.BytesIO(wav)) as w:
        rate = w.getframerate()
        x = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype("float64")
        if w.getnchannels() > 1:
            x = x.reshape(-1, w.getnchannels()).mean(axis=1)
    if rate != RATE and len(x):
        k = RATE // rate
        if k * rate == RATE:          # 24 and 16 kHz: insert zeros, filter off the mirror images
            up = np.zeros(len(x) * k)
            up[::k] = x * k
            x = np.convolve(up, _lowpass(0.5 / k), mode="same")
        else:
            x = np.interp(np.arange(0, len(x), rate / RATE), np.arange(len(x)), x)
    return np.clip(np.rint(x), -32768, 32767).astype("<i2")


def without_lead(x: np.ndarray) -> np.ndarray:
    """Without the silence a made sentence begins with (up to 0.1 s)."""
    loud = np.abs(x.astype("int32"))
    return x[max(0, int(np.argmax(loud > loud.max() * 0.02)) - RATE // 100):] if len(x) else x


class CallAudio:
    lead_s = LEAD_S

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._r, self._w = reader, writer
        self._stop = asyncio.Event()
        self._gain = 1.0
        self._pcm: np.ndarray | None = None    # what she is saying
        self._start = 0.0          # when its first sample was heard, as it were
        self._full_until = 0.0     # the tunnel has silence to play until then
        self._aside: object | None = None      # a listening sound that is playing
        self._aside_db = -120.0
        self.sent = 0              # samples of the last play() that went out; once stopped, those heard
        # A file that plays (backend/playing). While she speaks it is mixed into her sound.
        self._tape: Any = None                 # what it is read from
        self._tape_sent = 0        # samples of it that went out; while she speaks, until she began
        self._tape_from, self._tape_start = 0, None    # which one was heard when it began, and when that was
        self._tape_mixed = 0       # so many are in what she is saying
        self._alone: np.ndarray | None = None  # …and that without them
        self.file_gain = 1.0

    @classmethod
    async def connect(cls, path: Path) -> "CallAudio":
        return cls(*await asyncio.open_unix_connection(str(path)))

    async def frames(self) -> AsyncIterator[np.ndarray]:
        """What the caller says, a third of a FRAME at a time, until the tunnel
        closes the socket."""
        while True:
            try:
                raw = await self._r.readexactly(FRAME // FRAMES * 2)
            except (asyncio.IncompleteReadError, ConnectionError):
                return
            yield np.frombuffer(raw, dtype="<i2")

    def show(self, key: str, words: Any) -> None:
        """What stands on the screen while the next piece is heard. A phone has none."""

    async def play(self, pcm: np.ndarray, on_first: Any = None) -> bool:
        """Say ``pcm``. Returns when it has been heard; False if stopped."""
        self._stop.clear()
        self._aside = None                     # its rest is written over
        self._alone, pcm = pcm, self._with_file(pcm)
        self._pcm, self._start, self.sent = pcm, time.monotonic(), 0
        try:
            while self.sent < len(pcm):
                if self._stop.is_set():
                    return False
                now = time.monotonic()
                first = not self.sent
                if first and now < self._full_until:
                    self._replace(0)
                else:
                    if self._start + self.sent / RATE < now - 0.01 and not first:
                        self._start = now - self.sent / RATE     # held up: go on from here, don't rush
                    upto = min(len(pcm), int((now - self._start + self.lead_s) * RATE))
                    if upto > self.sent:
                        self._write(self._louder(self._pcm[self.sent:upto]))
                        self.sent = upto
                try:
                    await self._w.drain()
                except ConnectionError:
                    return False
                if self._stop.is_set():
                    return False
                if first and on_first:
                    on_first()
                await asyncio.sleep(STEP_S)
            left = self._start + len(pcm) / RATE - time.monotonic()
            if left > 0:
                try:
                    await asyncio.wait_for(self._stop.wait(), left)
                    return False
                except asyncio.TimeoutError:
                    pass
            return True
        finally:
            self._pcm = self._alone = None
            self._tape_sent += min(self.sent, self._tape_mixed)
            self._tape_mixed = 0

    # ── a file ──

    #: Does the client play files itself? Then this is only where it is told to.
    plays_files = False

    async def file_play(self, tape: Any, at: int) -> bool:
        """Play it from sample ``at`` on. Returns when all of it was heard; False: it was taken off, or the line is gone."""
        self._tape, self._tape_sent, self._tape_start = tape, at, None
        while self._tape is tape:
            now = time.monotonic()
            if self._pcm is None and self._aside is None and (self._tape_start is not None or now >= self._full_until):
                if self._tape_start is None or self._tape_from + (now - self._tape_start) * RATE > self._tape_sent:
                    self._tape_from, self._tape_start = self._tape_sent, now      # it begins, or was held up
                upto = self._tape_from + int((now - self._tape_start + self.lead_s) * RATE)
                x = tape.take(self._tape_sent, upto - self._tape_sent)
                if len(x):
                    self._write((x * self.file_gain).astype("<i2"))
                    self._tape_sent += len(x)
                elif tape.over(self._tape_sent) and self.file_at >= self._tape_sent:
                    self._tape = None
                    return True
                try:
                    await self._w.drain()
                except ConnectionError:
                    self.file_off()
                    return False
            await asyncio.sleep(STEP_S)
        return False

    @property
    def rolling(self) -> bool:
        return self._tape is not None

    @property
    def file_at(self) -> int:
        """Up to which sample it has been heard."""
        if self._tape is None or self._tape_start is None:
            return self._tape_sent + min(self._at() if self._pcm is not None else 0, self._tape_mixed)
        return min(self._tape_sent, self._tape_from + int((time.monotonic() - self._tape_start) * RATE))

    def file_off(self) -> int:
        """Silent at once, also what was written ahead. She goes on speaking. Returns where that was."""
        at, self._tape = self.file_at, None
        if self._pcm is not None and self._tape_mixed:
            i = self._at()
            self._pcm = np.concatenate([self._pcm[:i], self._alone[i:]])
            if self.sent:
                self._again(i)
        elif self._pcm is None and self._tape_start is not None:
            self._file_quiet()
        self._tape_sent, self._tape_start, self._tape_mixed = at, None, 0
        return at

    def _file_quiet(self) -> None:
        self._replace(0, np.zeros(0, "<i2"))

    def _again(self, at: int) -> None:
        """What she says is another one from sample ``at`` on."""
        self._replace(at)

    def _with_file(self, pcm: np.ndarray) -> np.ndarray:
        """What she is about to say, and the file under it."""
        if self._tape is None:
            return pcm
        self._tape_sent, begun, self._tape_start = self.file_at, self._tape_start is not None, None
        if begun:
            self._file_ahead_off()
        x = self._tape.take(self._tape_sent, len(pcm))
        self._tape_mixed = len(x)
        both = pcm.astype("int32")
        both[:len(x)] += (x * self.file_gain).astype("int32")
        return np.clip(both, -32768, 32767).astype("<i2")

    def _file_ahead_off(self) -> None:
        self._full_until = time.monotonic() + BUFFER_S      # what she says is written over it

    async def aside(self, pcm: np.ndarray) -> None:
        """A small sound while she says nothing. It isn't speech: whatever she says takes its place."""
        if self._pcm is not None:
            return
        self._aside = me = object()
        self._aside_db = float(20 * np.log10(np.sqrt(np.mean((pcm / 32768.0) ** 2)) + 1e-6))
        n = int(BUFFER_S / 2 * RATE)
        for i in range(0, len(pcm), n):
            self._write(pcm[i:i + n])
            self._full_until = time.monotonic() + BUFFER_S
            await asyncio.sleep(len(pcm[i:i + n]) / RATE - (STEP_S if i + n < len(pcm) else 0))
            if self._aside is not me:
                return
        self._aside = None

    def aside_over(self) -> None:
        if self._aside is not None:
            self._aside = None
            self._replace(0, np.zeros(0, "<i2"))

    def stop(self) -> None:
        """Quiet at once, also what was written ahead."""
        self._stop.set()
        if self._pcm is not None and self.sent:
            at = self._at()
            end = self._louder(self._pcm[at:at + int(FADE_S * RATE)])
            self._replace(at, (end * np.linspace(1, 0, len(end))).astype("<i2"))
            self.sent, self._pcm = at, None

    @property
    def stopped(self) -> bool:
        return self._stop.is_set()

    @property
    def gain(self) -> float:
        return self._gain

    @gain.setter
    def gain(self, gain: float) -> None:
        """How loud she is, from now on: not only what is still to be written."""
        if gain != self._gain:
            self._gain = gain
            if self._pcm is not None and self.sent:
                self._replace(self._at())

    @property
    def level(self) -> float:
        """How loud she is just now, in dB."""
        if self._pcm is None and self._tape_start is not None and self._tape is not None:
            x = self._tape.look(max(0, self.file_at - RATE // 32), RATE // 32) * self.file_gain
            return float(20 * np.log10(np.sqrt(np.mean((x / 32768.0) ** 2)) + 1e-6)) if len(x) else -120.0
        if self._pcm is None:
            return -120.0 if self._aside is None else self._aside_db
        at = self._at()
        x = self._pcm[max(0, at - RATE // 32):at]
        return float(20 * np.log10(np.sqrt(np.mean((x / 32768.0) ** 2)) * self._gain + 1e-6)) if len(x) else -120.0

    @property
    def silence(self) -> float:
        """Seconds until something can be heard in what she says."""
        x = np.abs((self._pcm if self._pcm is not None else np.zeros(0))[:RATE].astype("float32"))
        x = x[:len(x) // 480 * 480].reshape(-1, 480).mean(axis=1)      # 10 ms each
        return int(np.argmax(x > 0.05 * x.max())) / 100 if len(x) else 0.0

    def saying(self, until: float, n: int) -> np.ndarray:
        """The ``n`` samples of hers that went out up to ``until`` (time.monotonic())."""
        out = np.zeros(n, "<i2")
        if self._pcm is not None:
            at = int((until - self._start) * RATE)
            x = self._pcm[max(0, at - n):max(0, at)]
            out[:len(x)] = x
        return out

    def _at(self) -> int:
        """How many samples of it have been heard."""
        return max(0, min(self.sent, int((time.monotonic() - self._start) * RATE)))

    def _louder(self, x: np.ndarray) -> np.ndarray:
        return x if self._gain == 1.0 else (x * self._gain).astype("<i2")

    def _replace(self, at: int, by: np.ndarray | None = None) -> None:
        """What the tunnel still has to say is forgotten: it goes on with what
        she says from sample ``at`` on, or with ``by`` and then silence."""
        n = int(BUFFER_S * RATE)
        x = self._louder(self._pcm[at:at + n]) if by is None else by
        self._write(np.concatenate([x, np.zeros(n - len(x), "<i2")]))
        self.sent = at + len(x)
        self._full_until = time.monotonic() + BUFFER_S

    def _write(self, x: np.ndarray) -> None:
        if not self._w.is_closing():
            self._w.write(x.astype("<i2").tobytes())

    async def close(self) -> None:
        self.stop()
        self._w.close()
        try:
            await self._w.wait_closed()
        except (ConnectionError, OSError):
            pass
