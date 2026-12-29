"""From the wake word to silence: one conversation in one room.

It is a phone call in every way that matters (:class:`..calls.session.Call`): the same
hearing, turn taking, interrupting and speaking while Alice still writes. This is what is
different: nobody picks up or hangs up, nobody is greeted, it ends by itself when nothing is
said for a few seconds, and who is speaking has to be known by the voice alone.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import voice
from ..calls.answer import Answer
from ..calls.phrases import FILLERS, Phrases, is_goodbye
from ..calls.session import FILL_AFTER_S, Call, Caller, Deps
from ..calls.turns import Turns
from . import guest
from .sound import LISTENING, THINKING, EchoAudio
from .who import RoomVoices
from .word import meant, only_called

if TYPE_CHECKING:
    from .house import House

log = logging.getLogger("alice-console.echo")

FIRST_S = 6.0                # after the wake word: so long for a first word
OWED_S = 60.0                # no answer for so long: she says so, and the microphone closes
MAX_S = 600.0
GUEST_TURNS = 6              # a voice she doesn't know, or the television: then the wake word again
GUEST_GAP_S = 8.0            # the quick model writes nothing for so long
LATER = "That takes a bit longer. I'll put the answer in the chat."
LATER_GUEST = "Sorry, I lost my thread there."
_ENOUGH = re.compile(r"(?:(?:ok|okay|no|alice|hey|please|be|just|it|that'?s|all|thanks|thank you|"
                     r"stop|never ?mind|forget|cancel|enough|quiet|silence|shush|shut up)\W*)+", re.I)
_ENDS = re.compile(r"\b(?:stop|never ?mind|forget|cancel|enough|quiet|silence|shush|shut up|that'?s all)\b", re.I)


class _NoMinutes:
    """A call is followed by its minutes, in writing. A word in the kitchen isn't."""

    def begin(self) -> None: ...

    def over(self, why: str) -> None: ...

    def close(self) -> None: ...


def is_enough(text: str, *, asked: bool) -> bool:
    """"Stop", "never mind", "thanks, bye": over, and nothing to answer. If she has asked
    something, "cancel" is an answer."""
    if is_goodbye(text, asked=asked):
        return True
    return not asked and _ENDS.search(text) is not None and _ENOUGH.fullmatch(text.strip()) is not None


class Visit(Call):
    def __init__(self, house: "House", room: str, sound: EchoAudio, deps: Deps, phrases: Phrases, *,
                 people: tuple[str, ...], threads: tuple["str | None", ...], model: str, follow_s: float, word: str = "") -> None:
        super().__init__(Caller(id=f"echo:{room}", name="somebody", thread=None, signal=()), deps, Path(), None,
                         max_s=MAX_S, phrases=phrases, tell=house.tell)
        self._talk = _NoMinutes()              # type: ignore[assignment]
        self._voices = RoomVoices(people)      # type: ignore[assignment]
        self._audio: EchoAudio = sound         # type: ignore[assignment]
        self._wait_ms = voice.call_wait_ms()
        self.room, self._house, self._threads = room, house, threads
        self._model, self._follow_s, self._word = model, follow_s, word
        self.began = time.monotonic()
        self.answers_here = False              # of the Echos that heard the wake word, this one
        self._called = False                   # they have said her name and nothing else yet
        self._known = False                    # somebody she knows has spoken
        self._runs = sound.runs
        self._chats: dict[int, "str | None"] = {}    # turn → whose chat it went to
        self._guests = 0
        self._lines: list[tuple[str, str]] = []      # of a chat with a voice she doesn't know

    # ── its life ──

    async def run(self) -> None:
        try:
            self._turns = await Turns.start(self._interrupt, self._wait_ms)
            self._began_at = self._active_at = time.monotonic()
            self._connected.set_result(None)
            self._listening = self._spawn(self._listen(), self._ears)
            for thread in self._threads:
                self._spawn(self._read_chat(thread), self._ears)
            for part in (self._prepare(), self._speak(), self._mind()):
                self._spawn(part)
            await self._over.wait()
        except Exception as e:  # noqa: BLE001
            log.warning("echo: %s: %s: %s", self.room, type(e).__name__, e)
            self.over(f"error:{type(e).__name__}")
        except asyncio.CancelledError:
            self.over("console_stopping")
            raise
        finally:
            await asyncio.shield(self._clean_up(hang_up=False))

    async def _last_words(self) -> None:
        """Hanging up ends a sentence. The mute button doesn't, it takes it back; and else
        nothing was being said any more."""

    @property
    def heard_words(self) -> bool:
        return bool(self._stream is not None and self._stream.words)

    @property
    def clearness(self) -> float:
        return self._audio.clearness

    @property
    def hears_somebody(self) -> bool:
        return not self.ended and (self.heard_words or bool(self._finals))

    def was_said(self, thread: "str | None", at: str) -> bool:
        """Was the message from ``at`` in this chat said here?"""
        turn = self._ours.get(at)
        return turn in self._chats and self._chats[turn] == thread

    async def _mind(self) -> None:
        while True:
            await asyncio.sleep(0.1)
            now = time.monotonic()
            for a in self._answers.values():
                if not a.settled and a.said:
                    self._settle(a, "said")
            busy = self._busy
            working = busy or bool(self._owed) or any(not a.settled for a in self._answers.values())
            hearing = self.heard_words or bool(self._finals) or self._onset
            if self._end_at is not None:
                if not busy:
                    self.over("over")
                continue
            if not busy:
                self._audio.show(THINKING if (working or self._finals) and not self.heard_words else LISTENING)
            if now - self._began_at > self._max_s and not busy:
                self.over("long_enough")
            elif working:
                self._active_at = max(self._active_at, now if busy else 0.0)
                if self._owed and not busy and not self._writing:
                    self._wait(now)
            elif self._audio.deaf:             # the mute button, or the Echo has given up
                self.over("deaf")
            elif not hearing and now - self._active_at > (self._follow_s if self._answers else FIRST_S):
                self.over("quiet")

    def _wait(self, now: float) -> None:
        """She is still at it. Say so, now and then."""
        waited = now - self._quiet_since
        if waited > OWED_S:
            self._owed.clear()                 # what she writes is in the chat
            self.say(LATER if self._known else LATER_GUEST)
            self.end_soon(for_good=True)
        elif (self._filled < len(FILL_AFTER_S) and waited > FILL_AFTER_S[self._filled]
              and self._turns.can_speak and not self._turns.hearing and not self._onset):
            self._fill(FILLERS[self._filled])
            self._filled += 1

    # ── hearing ──

    async def _recognise(self, path: Path, sentence: str, heard: int) -> dict[str, Any]:
        """As for a voice message in the browser. A mode the console doesn't keep anything of."""
        return await voice.transcribe_file(path, ".wav", path.stat().st_size, '{"mode": "room"}')

    async def _do(self, effects: list[dict[str, Any]]) -> None:
        if self._audio.deaf:                   # muted in the middle of a sentence: it doesn't count
            effects = [e for e in effects if e["do"] not in ("send", "check")]
        await super()._do(effects)

    # ── what becomes of what was said ──

    async def _send(self, text: str, turn: int, about: dict[str, Any], who: dict[str, str]) -> None:
        if not self.answers_here:
            if self._word and self._audio.by_word:
                if only_called(text, self._word):
                    self._called, self._active_at = True, time.monotonic()
                    await self._pass(turn)
                    return
                if not self._called and not meant(text, self._word):
                    self.over("not_meant")     # a false alarm, or they were talking about her
                    return
            if not self._house.claims(self):
                self.over("another_echo")
                return
            self.answers_here = True
        if self._audio.runs != self._runs:     # the wake word again: it may be somebody else now
            self._runs, self._known = self._audio.runs, False
        if is_enough(text, asked=self._asked):
            self.over("they_said_so")
        elif who.get("may"):
            self._known = True
            self._chats[turn] = self._house.thread(who["may"])
            await super()._send(text, turn, {**about, "room": self.room}, who)
        elif self._known:
            # She was talking with somebody she knows, and nobody has said the wake word.
            log.info("echo: %s: another voice, not for her", self.room)
            await self._pass(turn)
        else:
            await self._chat(text, turn, who)

    async def _pass(self, turn: int) -> None:
        """Nothing to answer."""
        await self._do(await self._turns.ask("reply", key=uuid.uuid4().hex, kind="reply", turn=turn))

    async def _chat(self, text: str, turn: int, who: dict[str, str]) -> None:
        """With somebody she doesn't know: no tools, no notes, and nothing is written down."""
        self._taken(text, turn, who)
        if self._lines[-1:] != [("user", text)]:
            self._lines.append(("user", text))
            self._guests += 1
        await self._do(await self._turns.ask("sent", turn=turn))
        a = self._answers[turn] = Answer(turn, uuid.uuid4().hex, self._turns.split,
                                         lambda raw: self._part(raw, turn))
        said = False
        try:
            if self._model:
                words = guest.answer(self._deps.quick, self._model, self.room, self._deps.about_her(), self._lines)
                while not a.settled:
                    try:
                        s = await asyncio.wait_for(words.__anext__(), GUEST_GAP_S)
                    except StopAsyncIteration:
                        said = True            # or she has nothing to say to it
                        break
                    said = True
                    await a.feed(s + " ")
        except Exception as e:  # noqa: BLE001 — the model is slow or away
            log.warning("echo: the quick model: %s", type(e).__name__)
        if not said and not a.settled:
            await a.feed(guest.NO_MODEL)
        if a.text.strip():
            self._lines.append(("assistant", a.text.strip()))
        await self.written(a)
        if self._guests >= GUEST_TURNS:
            self.end_soon(for_good=True)

    def _part(self, raw: str, turn: int) -> Any:
        if turn in self._times:
            self._times[turn].setdefault("answer", time.monotonic() * 1000)
        return self.say(raw, "answer", turn)


__all__ = ["Visit", "is_enough"]
