"""While she speaks: has the caller begun to?

The recogniser needs a word, and loudness needs 0.3 s. Silero's voice detection
takes 0.1 s, so this opens the ears that much sooner. It doesn't know a voice from
every noise: of 320 loud ones about the house (coughs, a dog, a door) it took 133 for
a voice (scripts/interrupt_eval.py). So by itself it stops her only with ``interrupt:
"voice"``, and a book only when it lasts (:attr:`Ear.lasting`). Else a word does.

Some of her own voice comes back from a phone on speaker, and that is a voice too.
How loud it comes back is learned as she talks: what isn't clearly louder is hers.
What the caller says, and the moment before, is kept out of that.
"""
from __future__ import annotations

import re
from collections import deque
from difflib import SequenceMatcher
from typing import Any, Callable

import numpy as np

from .audio import RATE, STT_RATE, to_stt

WINDOW = 512                 # samples at 16 kHz (32 ms): what Silero takes
VOICE = 0.5                  # its probability
IN_A_ROW = 3                 # windows
MARGIN_DB = 5.0              # above what comes back of her…
SURE_MARGIN_DB = 8.0         # …when the voice alone is to stop her
ROOM_DB = 8.0                # above the room
MIN_DB = -55.0
ECHO_DB = -25.0              # how loud she comes back, against how loud she is, until it is known
ECHO_PCT = 90                # …then this percentile
ECHO_MEMORY = 150            # of so many windows (5 s)
UNSURE = 10                  # windows: one is learned from only if no voice began so soon after
OVER = 40                    # windows without a voice, and the caller has finished
PAUSE_S = 0.16               # no voice for so long: they have paused
EARLY = 3                    # windows: after so many (0.1 s) it is worth getting ready for one
ECHO_LAG = (3, 16)           # windows from her sound being sent to its coming back: 0.1 to 0.5 s
HERS_DB = -35.0              # quieter than that nothing of her comes back
LASTING = (26, 32, 0.8)      # so many of so many windows (1 s), more likely a voice than that: none of those noises


def level(x: np.ndarray) -> float:
    return float(20 * np.log10(np.sqrt(np.mean((x / 32768.0) ** 2)) + 1e-6)) if len(x) else -120.0


def without_hers(words: list[Any], hers: str) -> list[Any]:
    """Of the recogniser's words ``[word, start, end]``, those that aren't an echo of
    what she is saying: two or more of hers in a row."""
    plain = lambda w: re.sub(r"[^a-z0-9]", "", w.lower())      # noqa: E731
    mine = SequenceMatcher(None, [plain(w[0]) for w in words], [plain(w) for w in hers.split()], autojunk=False)
    echo = {i for a, _, n in mine.get_matching_blocks() if n > 1 for i in range(a, a + n)}
    return [w for i, w in enumerate(words) if i not in echo]


class Ear:
    def __init__(self, voice: Callable[[np.ndarray], float], *, sure: bool = False) -> None:
        """``voice``: 512 samples → the probability of a voice (vad.stream()).
        ``sure``: she stops for it, with no word to confirm it."""
        self._voice, self._margin = voice, SURE_MARGIN_DB if sure else MARGIN_DB
        self._buf = np.zeros(0, "<i2")
        self._room: deque[float] = deque(maxlen=90)
        self._hers: deque[float] = deque([-120.0] * (ECHO_LAG[1] + 1), maxlen=ECHO_LAG[1] + 1)
        self._back: deque[float] = deque([ECHO_DB] * 20, maxlen=ECHO_MEMORY)
        self._unsure: deque[float] = deque(maxlen=100)
        self._echo = ECHO_DB
        self._run = 0
        self.talking = False                   # a voice that isn't hers, and no pause since
        self._silent = 0                       # windows without it
        self.careful = False                   # a file is playing: whoever reads it is a voice, too, and never pauses for long
        self._long: deque[bool] = deque(maxlen=LASTING[1])
        self.loudest, self.voiced = -120.0, 0  # dB and windows of the last sound that was taken for a voice
        self._since: int | None = None         # windows since the caller's voice; None: they are quiet

    def hear(self, x: np.ndarray, hers: float) -> bool:
        """The next samples (48 kHz), and how loud she is just now. True: a voice
        that isn't hers has just begun."""
        self._buf = np.concatenate([self._buf, x])
        n = WINDOW * RATE // STT_RATE
        began = False
        while len(self._buf) >= n:
            began |= self._window(to_stt(self._buf[:n]), hers)
            self._buf = self._buf[n:]
        return began

    @property
    def pausing(self) -> bool:
        """Has the voice just stopped, and may it be a pause?"""
        return self.talking and self._silent > 1

    @property
    def lately(self) -> bool:
        """Has there been a voice just now, whether or not it has stopped?"""
        return self._since is not None

    @property
    def lasting(self) -> bool:
        """A voice for so long that no word is needed to believe it."""
        return sum(self._long) >= LASTING[0]

    @property
    def sound(self) -> dict[str, int]:
        """The last one, for the log."""
        return {"level_db": round(self.loudest), "voice_ms": self.voiced * 1000 * WINDOW // STT_RATE}

    @property
    def paused(self) -> bool:
        """Get ready: they may have finished. Sooner than ``talking`` says so, which
        decides whose turn it is; if they go on, only work was for nothing."""
        return not self.talking or self._silent >= EARLY

    def was_hers(self) -> None:
        """What began was nobody: learn from it."""
        self._learn(len(self._unsure))
        self._since = None

    def _learn(self, n: int) -> None:
        for _ in range(n):
            self._back.append(self._unsure.popleft())
        if n:
            self._echo = float(np.percentile(self._back, ECHO_PCT))

    def _window(self, x: np.ndarray, hers: float) -> bool:
        p, db = self._voice(x.astype("float32") / 32768.0), level(x)
        self._hers.append(hers)
        self._room.append(db)
        her = max(list(self._hers)[:-ECHO_LAG[0]])
        room = float(np.percentile(self._room, 20))
        if her > HERS_DB:
            self._unsure.append(db - her if db > room + 6 else ECHO_DB - 10)
        near = db > max(her + self._echo + (SURE_MARGIN_DB if self.careful else self._margin), room + ROOM_DB, MIN_DB)
        self._long.append(near and p > LASTING[2])
        if p > VOICE and near:
            self._run += 1
            if self._since is None and self._run == 1:
                self.loudest, self.voiced = -120.0, 0
            self.loudest, self.voiced = max(self.loudest, db), self.voiced + 1
            if self.talking or self._run >= IN_A_ROW:
                self.talking, self._silent = True, 0
            if self._since is not None or self._run >= IN_A_ROW:
                self._since = 0
            return self._run == IN_A_ROW
        self._run = 0
        self._silent += 1
        self.talking &= self._silent * WINDOW < PAUSE_S * STT_RATE
        if self._since is None:
            self._learn(max(0, len(self._unsure) - UNSURE))
        else:
            self._since += 1
            if self._since > OVER:
                self._since = None
                self._unsure.clear()
        return False
