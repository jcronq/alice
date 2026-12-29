"""Puts a clean clip into a room: speed, tone, reverberation, noise at a given signal-to-noise ratio, and the level the
Echo's microphones give.  Pure numpy and scipy."""

from __future__ import annotations

import numpy as np

RATE = 16000


def dbfs(x: np.ndarray) -> float:
    """RMS level of int16-scaled samples; 0 dBFS is a full-scale square wave."""
    r = float(np.sqrt(np.mean(np.square(np.asarray(x, dtype=np.float64))))) if len(x) else 0.0
    return 20 * np.log10(max(r, 1e-3) / 32768)


def frames_db(x: np.ndarray, frame: int = 160) -> np.ndarray:
    n = len(x) // frame
    f = np.asarray(x[: n * frame], dtype=np.float64).reshape(n, frame)
    return 10 * np.log10(np.mean(f * f, axis=1) + 1e-6) - 20 * np.log10(32768)


def speech_level(x: np.ndarray) -> float:
    """Level of the parts with speech: the mean power of the 10 ms frames within 25 dB of the loudest."""
    d = frames_db(x)
    if not len(d):
        return -120.0
    return float(10 * np.log10(np.mean(10 ** (d[d > d.max() - 25] / 10))))


def bounds(x: np.ndarray, drop: float = 38.0) -> tuple[int, int]:
    """First and last sample of the sound in a clean clip: 10 ms frames within `drop` dB of the loudest."""
    d = frames_db(x)
    if not len(d):
        return 0, len(x)
    on = np.flatnonzero(d > d.max() - drop)
    return int(on[0]) * 160, min(len(x), int(on[-1] + 1) * 160)


def begins(x: np.ndarray, start: int) -> bool:
    """Is the word that starts at sample `start` of a clean clip the first one, or said after a pause of 0.12 s?"""
    k = start // 160
    if k < 8:
        return True
    d = frames_db(x)
    run = best = 0
    for v in d[max(0, k - 40) : k + 12] > speech_level(x) - 22:
        run = 0 if v else run + 1
        best = max(best, run)
    return best >= 12


def gain_to(x: np.ndarray, level: float, now: float) -> np.ndarray:
    return x * 10 ** ((level - now) / 20)


def room(x: np.ndarray, rir: np.ndarray) -> np.ndarray:
    """x in a room, aligned with the direct sound, as long as before."""
    from scipy.signal import fftconvolve

    d = int(np.argmax(np.abs(rir)))
    h = rir[d:] if d < len(rir) - 1 else rir
    y = fftconvolve(x, h.astype(np.float32))[: len(x)]
    return y.astype(np.float32)


def tilt(x: np.ndarray, low_db: float, high_db: float) -> np.ndarray:
    """A crude tone change: gains at 100 Hz and 7 kHz, straight lines between on a log scale."""
    s = np.fft.rfft(x)
    f = np.maximum(np.fft.rfftfreq(len(x), 1 / RATE), 1.0)
    g = np.interp(np.log10(f), [2.0, 3.0, np.log10(7000)], [low_db, 0.0, high_db])
    return np.fft.irfft(s * 10 ** (g / 20), len(x)).astype(np.float32)


def resample(x: np.ndarray, factor: float) -> np.ndarray:
    """Faster and higher (factor over 1) or slower and lower, together, as a smaller or larger speaker."""
    n = max(1, int(len(x) / factor))
    return np.interp(np.arange(n) * factor, np.arange(len(x)), x).astype(np.float32)


def fit(noise: np.ndarray, n: int, rng: np.random.Generator) -> np.ndarray:
    """n samples from somewhere in the noise, repeated if it is too short."""
    if len(noise) < n:
        noise = np.tile(noise, n // max(len(noise), 1) + 1)
    at = int(rng.integers(0, len(noise) - n + 1))
    return np.asarray(noise[at : at + n], dtype=np.float32)


def mix(speech: np.ndarray, noise: np.ndarray | None, level: float, snr: float, floor: float, rng: np.random.Generator,
        around: tuple[int, int] | None = None) -> np.ndarray:  # fmt: skip
    """Speech at `level` dBFS (its speech parts), noise `snr` dB below it, and the microphones' own hiss at `floor`.
    around: the samples of `speech` whose level counts.  Returns int16."""
    a, b = around or (0, len(speech))
    y = gain_to(np.asarray(speech, np.float32), level, speech_level(speech[a:b]))
    if noise is not None:
        n = np.asarray(noise, np.float32)
        y = y + gain_to(n, level - snr, dbfs(n))
    y = y + rng.standard_normal(len(y)).astype(np.float32) * 32768 * 10 ** (floor / 20)
    return np.clip(np.rint(y), -32768, 32767).astype(np.int16)
