"""A call's audio: the Unix socket signal-call-tunnel opens for it.

Both ways 48 kHz, 16-bit, mono. What the caller says is read as it comes.
Alice's speech is written LEAD_S ahead of real time, because this process also
runs the speech models and can't keep a 10 ms beat; the tunnel buffers it (up
to 500 ms) and plays silence when there is nothing.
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
LEAD_S = 0.2                 # how far ahead speech is written = how long she talks on when stopped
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


class CallAudio:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._r, self._w = reader, writer
        self._stop = asyncio.Event()
        self.gain = 1.0
        self.sent = 0              # samples of the last play() that went out

    @classmethod
    async def connect(cls, path: Path) -> "CallAudio":
        return cls(*await asyncio.open_unix_connection(str(path)))

    async def frames(self) -> AsyncIterator[np.ndarray]:
        """What the caller says, until the tunnel closes the socket."""
        while True:
            try:
                raw = await self._r.readexactly(FRAME * 2)
            except (asyncio.IncompleteReadError, ConnectionError):
                return
            yield np.frombuffer(raw, dtype="<i2")

    async def play(self, pcm: np.ndarray, on_first: Any = None) -> bool:
        """Say ``pcm``. Returns when it has been heard; False if stopped."""
        self._stop.clear()
        start = time.monotonic()
        self.sent = sent = 0
        while sent < len(pcm):
            if self._stop.is_set():
                return False
            now = time.monotonic()
            if start + sent / RATE < now - 0.01 and sent:   # held up: go on from here, don't rush
                start = now - sent / RATE
            upto = min(len(pcm), int((now - start + LEAD_S) * RATE))
            if upto > sent:
                part = pcm[sent:upto]
                if self.gain != 1.0:
                    part = (part * self.gain).astype("<i2")
                try:
                    self._w.write(part.tobytes())
                    await self._w.drain()
                except ConnectionError:
                    return False
                if not sent and on_first:
                    on_first()
                self.sent = sent = upto
            await asyncio.sleep(STEP_S)
        left = start + len(pcm) / RATE - time.monotonic()
        if left > 0:
            try:
                await asyncio.wait_for(self._stop.wait(), left)
                return False
            except asyncio.TimeoutError:
                pass
        return True

    def stop(self) -> None:
        self._stop.set()

    async def close(self) -> None:
        self.stop()
        self._w.close()
        try:
            await self._w.wait_closed()
        except (ConnectionError, OSError):
            pass
