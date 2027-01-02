"""A conversation in the console: a call without a phone (:class:`..calls.session.Call`)."""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import Any

from .. import listening
from ..calls.keep import Keep
from .sound import ClientAudio
from .waiting import Waits

log = logging.getLogger("alice-console.conversation")

STATE_S = 0.05


class _NoMinutes:
    """A call is followed by its minutes, on Signal. Here all of it stands in the chat they
    have in front of them."""

    def begin(self, *, opening: "str | None" = None) -> None: ...

    def over(self, why: str) -> None: ...

    def close(self) -> None: ...


class Conversation(Waits):
    def __init__(self, *a: Any, person: str = "", client: str = "app", again: bool = False, **kw: Any) -> None:
        """``person``: as they sign in to the console. ``client``: "app" or "web". ``again``: nobody has
        begun anything, the client goes on after its line was gone for too long."""
        self.person, self._again = person, again
        super().__init__(*a, max_s=float("inf"), **kw)
        self._keep = Keep(person, own=True, client=client, call=self.words.id, whose=self.words.person)
        self._talk = _NoMinutes()              # type: ignore[assignment]
        self.outgoing = False                  # they have begun it
        self.id = uuid.uuid4().hex
        self._audio: ClientAudio = ClientAudio()      # type: ignore[assignment]
        self._on_screen = ("", "")             # what they are saying, as the client shows it
        self.state = ""

    @property
    def sound(self) -> ClientAudio:
        return self._audio

    async def run(self) -> None:
        try:
            await self._start_turns()
            self._began_at = self._active_at = time.monotonic()
            self._connected.set_result(None)
            log.info("calls: a conversation with %s begins", self.who.id)
            if self._texts.use(self.who.id):   # as on a call: for whom it is, until they say otherwise
                self.go_private()
            self._listening = self._spawn(self._listen(), self._ears)
            self._spawn(self._read_chat(), self._ears)
            if not self._again:
                self._first_words()
            for part in (self._prepare(), self._speak(), self._mind(), self._show(), self.player.begin()):
                self._spawn(part)
            if self.duo is not None:
                self.duo.start()
                self._spawn(self._remember())
            self.sound.tell(type="ready", v=1, id=self.id, resume_s=self._resume_s, still=True)
            await self._over.wait()
        except Exception as e:  # noqa: BLE001
            log.warning("calls: %s: %s", type(e).__name__, e)
            self.over(f"error:{type(e).__name__}")
        except asyncio.CancelledError:
            self.over("console_stopping")
            raise
        finally:
            self.sound.tell(type="over", why=self.why)
            # Much less than all of it: the browser was too busy to take it, or the network lost it.
            log.info("calls: %.1f s of sound came from the microphone in %.1f s", *self.sound.mic_s)
            await asyncio.shield(self._clean_up(hang_up=False))

    @property
    def _resume_s(self) -> float:
        from .sound import RESUME_S

        return RESUME_S

    @property
    def why(self) -> str:
        """For the client."""
        known = {"alice_hung_up": "goodbye", "audio_closed": "gone", "no_longer_allowed": "not_allowed",
                 "calls_switched_off": "off", "console_stopping": "unavailable"}
        return "error" if self.reason.startswith("error") else known.get(self.reason, self.reason)

    def again(self) -> None:
        """The line is back."""
        self.sound.tell(type="ready", v=1, id=self.id, resume_s=self._resume_s, still=True)
        self.sound.tell(type="state", state=self.state or "listening")

    def stop_talking(self) -> None:
        """They have tapped: no more of this answer, nor of what is playing."""
        self.player.pause()
        for a in self._answers.values():
            if not a.settled and not a.said:
                self._settle(a, "cut")
                if self.duo is None or a.turn in self.duo.plain:
                    self._stop(a.turn)
        for sp in self._speech:
            sp.dropped = True
        self._owed -= self._answers.keys() - (self.duo.owed.keys() if self.duo is not None else set())
        self._hush()
        self._wake.set()

    async def deliver(self, text: str, client_id: str, about: dict[str, Any], **kw: Any) -> None:
        await super().deliver(text, client_id, {**about, "place": "console"}, **kw)

    def _listening_sounds(self) -> "dict[str, Any] | None":
        sounds = listening.sounds_for(self.person)
        return {"people": [self.person], "sounds": sounds} if sounds else None

    # ── what the client shows ──

    async def _do(self, effects: list[dict[str, Any]]) -> None:
        """Their words while they speak, to nobody but them. Not while she waits for her name: then
        nothing of it leaves this process."""
        if not self.waiting and not self.ended:
            for e in effects:
                if e["do"] == "bubble":        # "dropped": it was nothing
                    self._they_say("" if e["status"] == "dropped" else e["text"], e["status"])
                elif e["do"] == "send":        # now it comes in the chat
                    self._they_say("" if self._own_hello(e) else e["text"], "sent")
        await super()._do(effects)

    def _they_say(self, text: str, state: str) -> None:
        if (text, state) != self._on_screen:
            self._on_screen = text, state
            self.sound.tell(type="heard", text=text, state=state)

    def _state(self) -> str:
        if self.waiting and not self._speaking:
            return "waiting"
        if self._speaking and not self._held:
            return "speaking"
        if self._turns.hearing or self._stream is not None and self._stream.words:
            return "hearing"
        return "thinking" if self._owed or self._finals or self._writing else "listening"

    async def _show(self) -> None:
        while True:
            self._wait_if_quiet()
            if (now := self._state()) != self.state:
                self.state = now
                self.sound.tell(type="state", state=now)
            await asyncio.sleep(STATE_S)
