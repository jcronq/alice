"""The short things she says on every call, made into sound beforehand.

Making speech takes a quarter of a second or more, just when a call has been
answered or the line has gone quiet. So these are made once, when calls are
switched on or her voice is changed, and kept in memory.
"""
from __future__ import annotations

import asyncio
import logging
import random
import re
from typing import Iterable

import numpy as np

from .. import voice, word_times
from .audio import wav_to_call
from .private import NEUTRAL

log = logging.getLogger("alice-console.calls")

#: While they wait for an answer: the first, and a different one later.
FILLERS = (
    ("Mm, let me think.", "One moment.", "Let me see.", "Hmm, give me a second."),
    ("I'm still on it.", "Bear with me, this takes a little longer.", "Just a bit longer, I'm still here."),
)
#: "Can you hear me?" gets this and nothing else: no promise that more is coming.
CHECKS = ("Yes, I can hear you.", "I can hear you.", "Yes, I'm here.")
#: "Pause" while something plays. Never "Okay.": in her voice that sounds worried.
PAUSED = ("Paused.", "Got it, paused.", "Right, paused.")
ELSEWHERE = "I've written the answer in the chat."
KEPT = 200                   # sentences of which it is known when their words are said


def greeting(name: str) -> str:
    return f"Hi {name}, I'm here. What's up?"


def ring_back(name: str) -> str:
    return f"Hi {name}. Your call didn't come through properly, so I'm calling you back."


_HELLO = (r"hello|hallo|hi|hiya|hey|yo|howdy|yes|yeah|yep|yup|ok|okay|oh|um|uh|well|so|alice|good (?:morning|afternoon|evening)|"
          r"(?:this is|its|it is) (?:me|he|she|@)|speaking|\w+ speaking|\w+ here|"
          r"whats up|sup|who is (?:this|it|there)|whos (?:this|it|there|calling)|"
          r"(?:is )?(?:anybody|anyone) there|(?:are )?you there|can you hear me")
_NO_HELLO = {"no", "nope", "stop", "wait", "hold", "help", "bye", "goodbye", "later", "dont"}


def is_hello(text: str, name: str = "") -> bool:
    """Have they only picked up: "Hello?", "Hey Alice", their name? A single word
    counts whatever it is: it may be a name, or a hello that was misheard."""
    text = re.sub(r"(?i)\b(this is|it's|it is) [A-Z]\w+", lambda m: f"{m[1]} me" if m[0].split()[-1][0].isupper() else m[0], text)
    words = " ".join(re.findall(r"\w+", re.sub(r"['’]", "", text.lower())))
    if not words or words in _NO_HELLO:
        return False
    own = "|".join(map(re.escape, re.findall(r"\w+", name.lower()))) or "alice"
    return " " not in words or re.fullmatch(rf"(?:(?:{_HELLO.replace('@', own)}|{own})(?: |$))+", words) is not None


_BYE = r"bye|goodbye|good bye|good night|see (?:you|ya)|talk (?:to you )?(?:later|soon|tomorrow)|take care|cheers|thanks|thank you"
_YES = r"yes|yeah|yep|ok|okay|sure|alright|all right|great|perfect|fine|good|cool"
_AND = (r"uh|um|oh|well|so|then|and|now|alice|later|soon|tomorrow|you too|very much|so much|a lot|for now|"
        r"have a (?:good|nice|great) (?:one|day|night|evening|weekend)|(?:i |ive )?(?:got to|gotta|have to) (?:go|run)|thats (?:all|it)")


def is_goodbye(text: str, *, asked: bool = False) -> bool:
    """Only a goodbye or thanks: nothing to answer when they have hung up. ``asked``: she
    had just asked them something, and "yes, bye" is an answer."""
    words = " ".join(re.findall(r"\w+", re.sub(r"['’]", "", text.lower())))
    return (re.search(rf"\b(?:{_BYE})\b", words) is not None
            and re.fullmatch(rf"(?:(?:{_BYE}|{_YES}|{_AND})(?: |$))+", words) is not None
            and not (asked and re.search(rf"\b(?:{_YES})\b", words)))


class Phrases:
    def __init__(self) -> None:
        self._sounds: dict[tuple[str, str], np.ndarray] = {}
        self._last = ""
        self._said: dict[str, word_times.Said] = {}      # when the words of the last sentences are said

    def sound(self, text: str) -> np.ndarray | None:
        return self._sounds.get((voice.current_voice(), text))

    def pick(self, phrases: tuple[str, ...]) -> str:
        """Any of them, but not the same twice running."""
        self._last = random.choice([p for p in phrases if p != self._last])
        return self._last

    async def make(self, sentence: str) -> np.ndarray:
        async with voice._TTS_SEM:
            wav, said = await asyncio.to_thread(word_times.make, voice.engines()[1], sentence)
        self._said.pop(sentence, None)
        self._said[sentence] = said
        for old in list(self._said)[:-KEPT]:
            del self._said[old]
        return await asyncio.to_thread(wav_to_call, wav)

    def said(self, sentence: str, seconds: float) -> word_times.Said:
        """When its words are said, in a sound that is this long."""
        known = self._said.get(sentence)
        return known if known and abs(known.seconds - seconds) < .05 else word_times.spread(sentence, seconds)

    async def prepare(self, names: Iterable[str]) -> None:
        """Have everything ready for calls with these people."""
        want = [*(p for ps in (*FILLERS, CHECKS, PAUSED, (NEUTRAL,)) for p in ps),
                *(f(n) for n in sorted(set(names)) for f in (greeting, ring_back))]
        now = voice.current_voice()
        for text in want:
            if (now, text) not in self._sounds:
                try:
                    self._sounds[now, text] = await self.make(text)
                except Exception as e:  # noqa: BLE001 — then it is made when it is needed
                    log.warning("calls: a phrase couldn't be prepared: %s", type(e).__name__)
                    return
        for key in [k for k in self._sounds if k[0] != now or k[1] not in want]:
            del self._sounds[key]
