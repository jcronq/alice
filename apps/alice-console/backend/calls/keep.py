"""Which sentences of a call or a conversation are kept for good (..kept_audio), and which never.

* The owner's own calls, and conversations of whoever ``keep_audio`` is on for.
* Calls with anybody else: no. With them on ``calls_with_notice`` she says :data:`NOTICE` first,
  and only what begins after they have heard it to the end counts. If they talk over it, nothing does.
* A voice she knows to be somebody else's: no, on nobody's call.
* While she learns a voice: no. She says afterwards that she has kept no recording (learn.py).
* What the microphone heard of a book or music that she plays: no, unless somebody spoke after it (:func:`_only_the_file`).
* While she waits for her name: only what turns out to be for her (conversation/waiting.py).

Her own side is kept by the same rules: the samples that went out to them, one clip per sentence, up to
where she was cut off (:meth:`Keep.hers`). Not her hello, which comes before they have said anything, not a book, music or a sound that she plays, nor what she
answers to somebody whose sentence isn't kept because it is somebody else's.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Callable

import numpy as np

from .. import clips, kept_audio, vad, voice
from .answer import Speech
from .audio import RATE, STT_RATE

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
        self.person, self.client, self._of = person, client, {"call": call, "whose": whose, "conversation": call}
        self._needs_notice = not own
        self.mode = "call" if client == "call" else "conversation"
        self._on = self._may()
        self._notice: Speech | None = None
        self._heard_at = 0.0
        self._someone_else = False             # …spoke last
        self._hers: dict[Speech, dict[str, Any]] = {}      # what she has begun to say

    def _may(self, *who: Any) -> bool:
        """Settings may change meanwhile."""
        return kept_audio.may(self.person, self.mode, *who, among=kept_audio.SPOKEN, with_notice=self._needs_notice)

    def announce(self, say: Callable[[str], Speech]) -> None:
        """The call begins."""
        if self._on and self._needs_notice:
            self._notice = say(NOTICE)

    def mind(self, now: "Speech | None" = None) -> None:
        """Every tenth of a second. ``now``: what she is saying."""
        for sp in [sp for sp in self._hers if sp is not now and sp.over]:
            self._save_hers(sp)
        if self._notice is not None and not self._heard_at and self._notice.said:
            self._heard_at = time.monotonic()

    def from_here(self) -> bool:
        """A sentence begins. May it be kept?"""
        return self._on and (not self._needs_notice
                             or self._heard_at > 0 and time.monotonic() - self._heard_at > HEARD_S)

    def hers(self, sp: Speech, pcm: Any, *, private: bool = False, skip: bool = False) -> None:
        """So much of a piece of ``sp`` has just been heard. ``skip``: she is learning a voice."""
        if skip or sp.kind == "greeting" or self._someone_else or not len(pcm) or not self.from_here():
            return
        it = self._hers.setdefault(sp, {"ts": time.time() - len(pcm) / RATE, "sound": [], "private": False})
        it["sound"].append(pcm)
        it["private"] |= private

    def close(self) -> None:
        """The call is over, and with it what she was saying."""
        for sp in list(self._hers):
            self._save_hers(sp)

    def _save_hers(self, sp: Speech) -> None:
        it = self._hers.pop(sp)
        try:
            if not self._may():
                return
            n = sum(map(len, it["sound"]))
            rec = {"by": "alice", "text": sp.text, "kind": sp.kind, **self._about(it["private"]), "ts": it["ts"],
                   "secs": round(n / RATE, 2), "outcome": "played" if sp.said else "cut",
                   **({} if sp.said else {"heard": sp.heard(), "heard_ms": round((sp.done + sp.part) / RATE * 1000)})}
            self._go(_save_pcm, it["sound"], rec)
        except Exception as e:  # noqa: BLE001
            log.warning("calls: a sentence couldn't be kept: %s", type(e).__name__)

    def _about(self, private: bool) -> dict[str, Any]:
        return {"mode": self.mode, "person": self.person,
                "client": self.client, **self._of, "private": private}

    def _go(self, do: Callable[..., None], *a: Any) -> None:
        job = asyncio.create_task(asyncio.to_thread(do, *a))
        _jobs.add(job)
        job.add_done_callback(_jobs.discard)

    def sentence(self, sound: Any, res: dict[str, Any], me: str, file_until: int = 0,
                 private: bool = False) -> None:
        """Nobody waits for this, and nothing breaks because of it. ``me``: as they are enrolled.
        ``file_until``: up to this sample a file that was playing may be heard. ``private``: it was said
        in private."""
        text, who = str(res.get("text") or ""), res.get("speaker") or {}
        try:
            if not text or res.get("noise"):
                return
            self._someone_else = kept_audio.somebody_else(who, me)
            if not self._may(who, me):
                return
            rec = {"text": text, **self._about(private), "ts": time.time(), "secs": round(len(sound) / STT_RATE, 2), "stt_ms": res.get("ms"),
                   "speaker": {k: who[k] for k in ("speaker", "score", "speech_s") if k in who}}
            self._go(_save, sound, rec, file_until)
        except Exception as e:  # noqa: BLE001
            log.warning("calls: a sentence couldn't be kept: %s", type(e).__name__)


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


def _save_pcm(sound: list[Any], rec: dict[str, Any]) -> None:
    if not voice._clips_on():
        return
    try:
        clips.save(kept_audio.wav(np.concatenate(sound).astype("<i2").tobytes(), RATE), rec, for_good=True)
    except Exception as e:  # noqa: BLE001
        log.warning("calls: a sentence couldn't be kept: %s", type(e).__name__)
