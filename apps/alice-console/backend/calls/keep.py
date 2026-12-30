"""Which sentences of a call or a conversation are kept for good (..kept_audio), and which never.

* The owner's own calls, and conversations of whoever ``keep_audio`` is on for.
* Calls with anybody else: no. With them on ``calls_with_notice`` she says :data:`NOTICE` first,
  and only what begins after they have heard it to the end counts. If they talk over it, nothing does.
* A voice she knows to be somebody else's: no, on nobody's call.
* While she learns a voice: no. She says afterwards that she has kept no recording (learn.py).
* What the microphone heard of a book or music that she plays: no, unless somebody spoke after it (:func:`_only_the_file`).
* While she waits for her name: only what turns out to be for her (conversation/waiting.py).

Her own side isn't kept: its words are in the chat.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Callable

import numpy as np

from .. import clips, kept_audio, vad, voice
from .answer import Speech
from .audio import STT_RATE

log = logging.getLogger("alice-console.calls")

NOTICE = "Before we start: I'm recording this call."
#: So long after the notice was sent: the way to their phone, and the beginning of a sentence
#: reaches back a little.
HEARD_S = 2.0

_jobs: set[asyncio.Task] = set()               # they may outlive the call


class Keep:
    def __init__(self, person: str, *, own: bool, client: str = "call", call: str = "", whose: str = "") -> None:
        """``own``: it is their own console, or the owner's own call. ``call``, ``whose``: under which name,
        and for whom, the words of its private part are kept (kept.py). Who deletes those deletes these."""
        self.person, self.client, self._of = person, client, {"call": call, "whose": whose}
        self._needs_notice = not own
        self._on = kept_audio.on_for(person) if own else kept_audio.on_with_notice(person)
        self._notice: Speech | None = None
        self._heard_at = 0.0

    def announce(self, say: Callable[[str], Speech]) -> None:
        """The call begins."""
        if self._on and self._needs_notice:
            self._notice = say(NOTICE)

    def mind(self) -> None:
        """Every tenth of a second."""
        if self._notice is not None and not self._heard_at and self._notice.said:
            self._heard_at = time.monotonic()

    def from_here(self) -> bool:
        """A sentence begins. May it be kept?"""
        return self._on and (not self._needs_notice
                             or self._heard_at > 0 and time.monotonic() - self._heard_at > HEARD_S)

    def sentence(self, sound: Any, res: dict[str, Any], me: str, file_until: int = 0,
                 private: bool = False) -> None:
        """Nobody waits for this, and nothing breaks because of it. ``me``: as they are enrolled.
        ``file_until``: up to this sample a file that was playing may be heard. ``private``: it was said
        in private."""
        text, who = str(res.get("text") or ""), res.get("speaker") or {}
        on = kept_audio.on_with_notice if self._needs_notice else kept_audio.on_for
        try:
            if not text or res.get("noise") or not on(self.person) or kept_audio.somebody_else(who, me):
                return
            rec = {"text": text, "mode": "call" if self.client == "call" else "conversation", "person": self.person,
                   "client": self.client, **self._of, "private": private, "ts": time.time(), "secs": round(len(sound) / STT_RATE, 2), "stt_ms": res.get("ms"),
                   "speaker": {k: who[k] for k in ("speaker", "score", "speech_s") if k in who}}
            job = asyncio.create_task(asyncio.to_thread(_save, sound, rec, file_until))
        except Exception as e:  # noqa: BLE001
            log.warning("calls: a sentence couldn't be kept: %s", type(e).__name__)
            return
        _jobs.add(job)
        job.add_done_callback(_jobs.discard)


def _only_the_file(sound: Any, until: int) -> bool:
    """A voice stops a file at once. So if it was somebody's, it goes on when the file is silent, and if
    it was the reader's or a singer's, coming back from the loudspeaker, it doesn't. A word that was over
    before the file was ("Stop!") can't be told from that, and isn't kept either."""
    return until > 0 and vad.analyze(sound[until:])["noise"]


def _save(sound: Any, rec: dict[str, Any], file_until: int = 0) -> None:
    if not voice._clips_on():
        return
    try:
        if _only_the_file(sound, file_until):
            return
        # The very samples that came in (stream_stt.StreamSession.add).
        pcm = np.clip(np.rint(np.asarray(sound) * 32768.0), -32768, 32767).astype("<i2")
        clips.save(kept_audio.wav(pcm.tobytes(), STT_RATE), rec, for_good=True)
    except Exception as e:  # noqa: BLE001
        log.warning("calls: a sentence couldn't be kept: %s", type(e).__name__)
