"""The voice for whole pages, in a process of its own.

A page is minutes of work for a few cores, and somebody may be talking with Alice meanwhile. So:
another process than the console's, the lowest priority there is, ``THREADS`` threads, one
sentence at a time. It ends when nobody has wanted anything for ``REST_S``.

``python -m backend.reading.voice``: a line of JSON ``{"text", "voice"}`` in, its length (4 bytes) and
that many bytes of sound out; length 0 = it failed. The sound is MP3 at a constant rate without a bit
reservoir: every frame is ``FRAME`` bytes and stands alone, so pieces and silence are put together
by writing them one after another, and a place in time is a place in the file.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import struct
import sys
from pathlib import Path
from typing import Any

log = logging.getLogger("alice-console.reading")

THREADS = 4
REST_S = 600.0
ANSWER_S = 120.0             # the first one ever may have to download the voice; that goes on in the console, too
RATE, BITS = 24000, 64000
SAMPLES = 576                # of one frame (MPEG-2 layer III)
FRAME = 192                  # its bytes: SAMPLES / RATE * BITS / 8
BYTES_S = BITS // 8


def frames(seconds: float) -> int:
    return max(0, round(seconds * RATE / SAMPLES))


def encode(x: Any) -> bytes:
    """Samples (int16, mono, ``RATE``) as whole frames."""
    import av
    import numpy as np

    c = av.CodecContext.create("libmp3lame", "w")
    c.sample_rate, c.layout, c.format, c.bit_rate, c.options = RATE, "mono", "s16p", BITS, {"reservoir": "0"}
    c.open()
    out = []
    for at in range(0, len(x), SAMPLES):
        part = x[at:at + SAMPLES]
        f = av.AudioFrame.from_ndarray(np.pad(part, (0, SAMPLES - len(part)))[None], format="s16p", layout="mono")
        f.sample_rate, f.pts = RATE, at
        out += c.encode(f)
    data = b"".join(bytes(p) for p in out + c.encode(None))
    if len(data) % FRAME:
        raise RuntimeError("the MP3 encoder doesn't keep to one frame size")
    return data


_silent = b""


def silence() -> bytes:
    """One silent frame."""
    global _silent
    if not _silent:
        import numpy as np

        _silent = encode(np.zeros(SAMPLES * 8, "int16"))[4 * FRAME:5 * FRAME]
    return _silent


class Voice:
    """The console's end of it. One question at a time (backend/reading/sounds.py asks so)."""

    def __init__(self) -> None:
        self._p: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()
        self._rest: asyncio.TimerHandle | None = None

    async def _up(self) -> asyncio.subprocess.Process:
        if self._p is None or self._p.returncode is not None:
            self._p = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "backend.reading.voice", cwd=str(Path(__file__).resolve().parents[2]),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
        if self._rest:
            self._rest.cancel()
        self._rest = asyncio.get_running_loop().call_later(REST_S, self.close)
        return self._p

    async def say(self, text: str, voice: str) -> bytes:
        async with self._lock:
            p = await self._up()
            try:
                p.stdin.write(json.dumps({"text": text, "voice": voice}).encode() + b"\n")
                await p.stdin.drain()

                async def answer() -> bytes:
                    n = struct.unpack(">I", await p.stdout.readexactly(4))[0]
                    return await p.stdout.readexactly(n)

                data = await asyncio.wait_for(answer(), ANSWER_S)
            except BaseException:            # also cancelled: half an answer would be taken for the next one's
                self.close()
                raise
            if not data:
                raise RuntimeError("the voice failed")
            return data

    def close(self) -> None:
        if self._rest:
            self._rest.cancel()
            self._rest = None
        p, self._p = self._p, None
        if p is not None and p.returncode is None:
            try:
                p.kill()
            except ProcessLookupError:
                pass


def main() -> None:
    os.nice(19)                               # before the voice makes its threads: they inherit it
    out = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)                             # whatever a library prints is not sound
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("phonemizer").setLevel(logging.ERROR)   # a warning for every sentence
    import io
    import wave

    import numpy as np

    from .. import voice as v

    tts = v.FakeTTS() if v.VOICE_BACKEND == "fake" else v.KokoroTTS(threads=THREADS)
    if v.VOICE_BACKEND == "local":
        try:
            tts._load()
        except Exception as e:  # noqa: BLE001 — said again, and answered, when something is asked
            log.warning("reading: the voice can't be loaded: %s", e)
    for line in sys.stdin.buffer:
        data = b""
        try:
            ask = json.loads(line)
            with wave.open(io.BytesIO(tts.synth(ask["text"], voice=ask["voice"]))) as w:
                rate, x = w.getframerate(), np.frombuffer(w.readframes(w.getnframes()), "<i2")
            if rate != RATE:
                n = int(len(x) * RATE / rate)
                x = np.interp(np.arange(n) * rate / RATE, np.arange(len(x)), x).astype("int16")
            data = encode(x)
        except Exception as e:  # noqa: BLE001 — never the words: they may be private
            log.warning("reading: a sentence failed (%s)", type(e).__name__)
        out.write(struct.pack(">I", len(data)) + data)
        out.flush()


if __name__ == "__main__":
    main()
