"""The short things she says on every call, made into sound beforehand.

Making speech takes a quarter of a second or more, just when a call has been
answered or the line has gone quiet. So these are made once, when calls are
switched on or her voice is changed, and kept in memory.
"""
from __future__ import annotations

import asyncio
import logging
import random
from typing import Iterable

import numpy as np

from .. import voice
from .audio import wav_to_call

log = logging.getLogger("alice-console.calls")

#: While they wait for an answer: the first, and a different one later.
FILLERS = (
    ("Mm, let me think.", "One moment.", "Let me see.", "Hmm, give me a second."),
    ("I'm still on it.", "Bear with me, this takes a little longer.", "Just a bit longer, I'm still here."),
)
#: "Can you hear me?" gets this and nothing else: no promise that more is coming.
CHECKS = ("Yes, I can hear you.", "I can hear you.", "Yes, I'm here.")
ELSEWHERE = "I've written the answer in the chat."


def greeting(name: str) -> str:
    return f"Hi {name}, I'm here. What's up?"


def ring_back(name: str) -> str:
    return f"Hi {name}. Your call didn't come through properly, so I'm calling you back."


class Phrases:
    def __init__(self) -> None:
        self._sounds: dict[tuple[str, str], np.ndarray] = {}
        self._last = ""

    def sound(self, text: str) -> np.ndarray | None:
        return self._sounds.get((voice.current_voice(), text))

    def pick(self, phrases: tuple[str, ...]) -> str:
        """Any of them, but not the same twice running."""
        self._last = random.choice([p for p in phrases if p != self._last])
        return self._last

    async def make(self, sentence: str) -> np.ndarray:
        async with voice._TTS_SEM:
            wav = await asyncio.to_thread(voice.engines()[1].synth, sentence)
        return await asyncio.to_thread(wav_to_call, wav)

    async def prepare(self, names: Iterable[str]) -> None:
        """Have everything ready for calls with these people."""
        want = [*(p for ps in (*FILLERS, CHECKS) for p in ps),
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
