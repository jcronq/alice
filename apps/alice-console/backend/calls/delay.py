"""How long a caller really waits: what the turn's own times can't know.

They run from the last word to her first sound on this machine. A caller waits from
the end of their voice at their phone until something can be heard there. What lies
between is worked out here: when the voice ended (the recogniser gives a word's end up
to 0.2 s late), and how long the sound is under way, there and back.

The way is measured when the phone is on speaker: some of her voice comes back then, and
the delay between the two is all of it, phones included. Else signal-call-tunnel says
what WebRTC knows (a newer one does), and without that only the least it can be is known.
No sound is kept for this: four numbers for every 14 ms, a few seconds long.
"""
from __future__ import annotations

import time
from collections import deque

import numpy as np

from .audio import FRAME, FRAMES, RATE, STT_RATE

PART_S = FRAME // FRAMES / RATE
LEAST_MS = 200               # two tunnels on one machine, there and back (sandbox/call-tunnel/README.md)
PACKETS_MS = 80              # of that, what is collected before anything is sent: 60 by a phone, 20 by a
                             # signal-call-tunnel that says anything about the way
BANDS = (300, 700, 1300, 2200, 3600)    # Hz: what a small loudspeaker and a bad line leave
LAGS = round(1.6 / PART_S)
LEAST_LAG = round(0.1 / PART_S)          # sooner nothing can be back
CHUNK = round(6.0 / PART_S)
HERS = 0.4                   # so much of a chunk she has to be speaking
FLAT = round(0.5 / PART_S)   # only what changes faster than this counts
SURE, CLEAR = 0.5, 1.5       # how alike the two must be, and how much more than at any other delay
AUDIBLE = 0.05               # of the loudest
ECHO_PARTS = round(1.5 / PART_S)
ECHO_LEAST = round(0.6 / PART_S)          # less of it says nothing
ECHO_FROM = round(1.1 / PART_S)           # …with the way there and back
ECHO_LAGS = (LEAST_LAG, round(0.8 / PART_S))
ECHO_ALIKE = 0.8
_NFFT = 1024
_EDGES = [round(f * _NFFT / RATE) for f in BANDS]
_WINDOW = np.hanning(FRAME // FRAMES)


def voice_end(x: np.ndarray, word_end: float) -> float:
    """Seconds into ``x`` (16 kHz) at which the voice ended whose last word the recogniser
    lets end at ``word_end``. Where it never gets quiet, that is all there is."""
    n = STT_RATE // 100
    x = np.abs(x[:int((word_end + 0.2) * STT_RATE)])
    e = x[:len(x) // n * n].reshape(-1, n).mean(axis=1)
    at = min(len(e), round(word_end * 100))
    if at < 20:
        return word_end
    floor = float(e[max(0, at - 50):].min())
    on = np.flatnonzero(e[max(0, at - 50):] > max(AUDIBLE * float(e[max(0, at - 200):].max()), 2 * floor))
    return (max(0, at - 50) + int(on[-1]) + 1) / 100 if len(on) else word_end


class Clock:
    """When the samples that come from the tunnel were due. It sends them evenly, so
    what comes later than that has waited for this process."""

    def __init__(self) -> None:
        self._n = 0
        self._ahead: deque[float] = deque(maxlen=round(10 / PART_S))
        self.late = 0.0

    def due(self, n: int) -> float:
        now = time.monotonic()
        self._n += n
        self._ahead.append(now - self._n / RATE)
        t = self._n / RATE + min(self._ahead)
        self.late = now - t
        return t


class Echo:
    """Is what comes in only what plays, back from the loudspeaker? The recogniser hears words in it, and too often others
    than were read, so the sound is compared: how it rises and falls in three bands. Measured over 1.5 s with a voice
    reading a book (scripts/interrupt_eval.py): 0.82 to 0.97 for an echo 12 dB below it, 0.77 at most for people speaking."""

    def __init__(self) -> None:
        self._pairs: deque[tuple[np.ndarray, np.ndarray]] = deque(maxlen=ECHO_PARTS + ECHO_LAGS[1])

    def forget(self) -> None:
        self._pairs.clear()

    def hear(self, back: np.ndarray, played: np.ndarray) -> None:
        self._pairs.append((Way._bands(back), Way._bands(played)))

    @property
    def is_all(self) -> "bool | None":
        """``None``: what plays has only just begun, and it can't be told yet."""
        if len(self._pairs) < ECHO_FROM:
            return None
        back, played = (np.array(x) for x in zip(*self._pairs))
        flat = lambda a: a - a.mean(axis=0)      # noqa: E731
        for lag in range(ECHO_LAGS[0], min(ECHO_LAGS[1], len(back) - ECHO_LEAST) + 1):
            n = min(ECHO_PARTS, len(back) - lag)
            x, y = flat(back[-n:]), flat(played[len(played) - lag - n:len(played) - lag])
            if float((x * y).sum()) > ECHO_ALIKE * np.sqrt(float((x * x).sum() * (y * y).sum()) + 1e-9):
                return True
        return False


class Way:
    """How long the sound is under way, there and back."""

    def __init__(self) -> None:
        self._hers: list[np.ndarray] = []
        self._back: list[np.ndarray] = []
        self._speaking: list[bool] = []
        self._xy, self._yy, self._xx = np.zeros(LAGS), np.zeros(LAGS), 0.0
        self.echo_ms: int | None = None
        self.stats: dict[str, float] = {}

    def hear(self, back: np.ndarray, hers: np.ndarray) -> bool:
        """What came in, and what went out at that moment. True: ``learn()`` has something to do."""
        self._speaking.append(bool(np.any(hers)))
        self._hers.append(self._bands(hers))
        self._back.append(self._bands(back))
        return len(self._hers) >= CHUNK

    @staticmethod
    def _bands(x: np.ndarray) -> np.ndarray:
        if len(x) != len(_WINDOW):
            return np.zeros(len(BANDS) - 1)
        p = np.abs(np.fft.rfft(x * _WINDOW, _NFFT)) ** 2
        return 10 * np.log10(np.add.reduceat(p[:_EDGES[-1]], _EDGES[:-1]) + 1e7)      # about -60 dB

    def learn(self) -> None:
        """Where in what came back is what she said?"""
        hers, back, speaking = np.array(self._hers), np.array(self._back), np.array(self._speaking)
        self._hers, self._back, self._speaking = (x[-LAGS:] for x in (self._hers, self._back, self._speaking))
        n = len(hers) - LAGS
        now = np.flatnonzero(speaking[:n])     # else it finds who speaks when
        if len(now) < HERS * n:
            return
        k = np.ones(FLAT) / FLAT
        flat = lambda a: a - np.stack([np.convolve(c, k, "same") for c in a.T], axis=1)      # noqa: E731
        hers, back = flat(hers), flat(back)
        x = hers[now]
        self._xx += float((x * x).sum())
        for lag in range(LAGS):
            y = back[now + lag]
            self._xy[lag] += float((x * y).sum())
            self._yy[lag] += float((y * y).sum())
        alike = self._xy / np.sqrt(self._xx * self._yy + 1e-9)
        alike[:LEAST_LAG] = 0
        at = int(alike.argmax())
        others = np.delete(alike, slice(max(0, at - 12), at + 13))
        clear = alike[at] > SURE and alike[at] > CLEAR * max(0.0, float(others.max()))
        self.echo_ms = round(at * PART_S * 1000) if clear else None

    def news(self, stats: str) -> None:
        """``rtt=91,buffer=63,…`` from signal-call-tunnel."""
        for part in stats.split(","):
            name, _, value = part.partition("=")
            try:
                self.stats[name] = float(value)
            except ValueError:
                pass

    def ms(self) -> tuple[int, str]:
        """…and how that is known. Without an echo the phone's own part is missing."""
        if self.echo_ms is not None:
            return self.echo_ms, "echo"
        if {"rtt", "buffer"} <= self.stats.keys():      # their buffer won't be smaller than ours
            return round(self.stats["rtt"] + 2 * self.stats["buffer"] + PACKETS_MS), "network"
        return LEAST_MS, "least"
