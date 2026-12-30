"""Learning somebody's voice over the phone, when they ask for it.

Alice starts it with a tool, and only ``Voices.learn`` says whether she may. Then the
next sentences of the voice that asked are averaged into a second voiceprint, next to
the one from the console. What is said aloud about it is fixed here: that it begins,
and what came of it. If the call is over before they could hear that, nothing is kept.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Callable

import numpy as np

from .. import speaker
from .answer import Speech

log = logging.getLogger("alice-console.calls")

ENOUGH_S = 20.0              # of speech…
ENOUGH = 4                   # …in at least this many sentences
SENTENCE_S = 1.5             # shorter ones say too little
GIVE_UP_S = 240.0
# All of it together has to be this much like their voiceprint from the console, and more
# than like anybody else's (scripts/call_voice_eval.py ``calls``).
THEIRS, CLEARLY = 0.56, 0.10
SAY_AGAIN = 3                # …if they talked over it

BEGINS = "All right, I'll learn your voice from what you say next. Just keep talking to me, twenty seconds are enough."
LEARNED = ("Done, I've learned how you sound on the phone. "
           "I've kept a voiceprint, no recording. You can delete it in the console, under Config, Voice.")
NOT_SURE = "I haven't learned your voice. I couldn't be sure enough that it was you, so I've kept nothing."
TOO_LITTLE = "I haven't learned your voice. I didn't hear enough of you on your own, so I've kept nothing."
NOT_SAVED = "I haven't learned your voice. Something went wrong when I tried to save it."


class Lesson:
    def __init__(self, person: str, voice: int) -> None:
        self.person, self.voice = person, voice      # whose phone, and which voice of the call asked
        self.outcome = ""                            # what they are told in the end
        self._heard: dict[Any, tuple[Any, float]] = {}        # sentence → its sound, and seconds
        self.used: set[Any] = set()                  # the sentences it has listened to
        self._since = time.monotonic()
        self._began = False                          # they have heard that it begins
        self._before: dict[str, Any] | None = None
        self._said: Speech | None = None
        self._tries = 0

    @property
    def going_on(self) -> bool:
        return not self.outcome

    @property
    def speech_s(self) -> float:
        return sum(s for _, s in self._heard.values())

    def hear(self, emb: Any, speech_s: float, sentence: Any = None) -> None:
        """A sentence of that voice, and of nobody else."""
        if not self._began or self.outcome or speech_s < SENTENCE_S:
            return
        self.used.add(sentence)
        self._heard[object() if sentence is None else sentence] = emb * min(speech_s, 6.0), speech_s
        if self.speech_s >= ENOUGH_S and len(self._heard) >= ENOUGH:
            self._finish()

    def unhear(self, sentence: Any) -> None:
        """It goes on, and comes again."""
        self._heard.pop(sentence, None)

    def _finish(self) -> None:
        emb = speaker._unit(np.sum([e for e, _ in self._heard.values()], axis=0))
        scores = speaker.score_all(emb, speaker.enrolled())
        mine = scores.pop(self.person, 0.0)
        if mine < THEIRS or mine - max(scores.values(), default=0.0) < CLEARLY:
            self._end(NOT_SURE)
            return
        try:
            self._before = speaker.save_phone(self.person, emb, len(self._heard), self.speech_s)
        except OSError as e:
            log.warning("calls: a voiceprint couldn't be saved: %s", type(e).__name__)
            self._end(NOT_SAVED)
            return
        self._end(LEARNED)

    def _end(self, outcome: str) -> None:
        self._heard.clear()
        self._said, self._tries = None, 0
        self.outcome = outcome
        log.info("calls: learning a voice: %s", outcome.partition(".")[0])

    def mind(self, say: Callable[[str], Speech]) -> None:
        """Every tenth of a second: say what has to be said, until it was heard."""
        if not self.outcome and time.monotonic() - self._since > GIVE_UP_S:
            self._end(TOO_LITTLE)
        sp = self._said
        if sp is None or (sp.dropped and not sp.said and self._tries < SAY_AGAIN and (self.outcome or not sp.begun)):
            self._said, self._tries = say(self.outcome or BEGINS), self._tries + 1
        elif sp.begun and not self.outcome:
            self._began = True

    def over(self) -> None:
        """The call is. What nobody was told isn't kept."""
        self._heard.clear()
        if self.outcome == LEARNED and not (self._said is not None and self._said.begun):
            speaker.restore_phone(self.person, self._before)
            log.info("calls: the call ended before they heard that their voice was learned, so it wasn't kept")
