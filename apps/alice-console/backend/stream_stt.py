"""Streaming partial STT for conversation mode (``WS /api/voice/stream``).

Jason, 2026-12-20: "The countdown timer should be off of voices detected. If
no new words are being transcribed, then you're done. The transcription
should be a stream." The browser's energy VAD only *opens* a stream at
speech onset; from then on it sends every mic frame (16 kHz int16) and the
end of turn is decided from words, not loudness, so a baby breathing or
screaming near the mic (no words) can't hold a turn open.

Protocol (one socket per conversation; one utterance stream at a time)

  client → {"type": "start", "id": <str>}        a new utterance stream; ``eager``: Alice
                                                is speaking, so its first word is wanted soon
  client → binary int16 LE mono 16 kHz          audio for the current stream
  client → {"type": "final", "id", "meta"}      end of turn: full re-transcribe
  client → {"type": "cancel", "id"}             no words came: forget it
  server → {"type": "settings", "interrupt",    first: what stops her (voice.interrupt),
            "quiet_min"}                        and when quiet ends the mode (voice.quiet_min)
  server → {"type": "partial", "id", "seq", "text", "words": [[w, s, e]],
            "audio_ms", "ms", "speech_s"}       about every PARTIAL_STEP_S
  server → {"type": "final", "id", "result": <the /transcribe JSON>}
  server → {"type": "error", "id", "detail"}

Partials: every PARTIAL_STEP_S of new audio (and never two at once; the
STT semaphore is shared with /transcribe) the last WINDOW_S of the stream
goes through Silero, everything outside its speech segments is zeroed (the
timeline is kept, so word times stay true), and the recogniser (Parakeet,
or Whisper with ALICE_CONSOLE_STT=whisper) returns words with timestamps.
Words that ended before the window began are kept from earlier partials.
Silero zeroing is what keeps a scream or a breath from becoming "Yeah."
(the same gate /transcribe uses), so a stretch with no speech returns no
words at all.

Final: the whole stream goes through ``voice.transcribe_file`` once (the
same pipeline as /transcribe: Silero trim, STT, speaker ID, diarization,
clip log, voice token), so the message, the speaker chip and the affect
come from the full clip, never from a partial.

CPU budget (aimax1, Parakeet int8, 8 threads): a partial over a 1-10 s
window costs ~60-250 ms of model time, so at one per 400 ms the
recogniser is busy well under half the time while he talks, and not at
all while nobody does (a stream only exists between onset and end of
turn; no-speech windows skip the model after Silero's ~10-30 ms).
"""
from __future__ import annotations

import asyncio
import json
import logging
import statistics
import tempfile
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from . import kept_audio as _kept
from . import vad as _vad
from . import voice as _voice

log = logging.getLogger("alice-console.stream")

RATE = 16000
PARTIAL_STEP_S = 0.4         # new audio between partials (→ ~400 ms cadence)
WINDOW_S = 10.0              # a pass never looks further back than this
CONTEXT_S = 1.0              # lead-in before the uncommitted audio (words in it are dropped)
STABLE_FORCE_S = 1.5         # a word ended this long before the pass's end is committed regardless
# Over her voice the first word decides whether she stops, so for the first moments
# there is a look at the words every EAGER_STEP_S. It commits nothing: so early, a
# word is often still heard as another.
EAGER_STEP_S = 0.1
EAGER_FOR_S = 2.0
EAGER_MIN_SPEECH_S = 0.1
AGAIN_S = 0.28               # the same word heard once more is timed at most this much later
MASK_PAD_S = 0.2             # kept around each Silero speech segment
# Less Silero speech than /transcribe's own gate (vad.MIN_SPEECH_S, 0.3 s) in
# the window → no words, no model run. (0.15 let a breath through as a
# hallucinated word on a real clip, 20261220T205303.)
MIN_PARTIAL_SPEECH_S = _vad.MIN_SPEECH_S
STALL_S = 1.0                # the console stood still for so long: that is worth a line in the log
MAX_STREAM_S = 120.0         # audio past this is ignored (the client caps a turn at 60 s)

router = APIRouter(prefix="/api/voice")


def _norm(w: str) -> str:
    return "".join(ch for ch in w.lower() if ch.isalnum() or ch == "'")


def _heard_again(committed: list[Any], lead: list[Any], fresh: list[Any]) -> int:
    """How many of the ``fresh`` words are the last committed ones once more. With
    silence after it, a word is often timed later than before, and then lies behind the
    end of what is committed ("today. today."). If the ``lead``-in has the committed
    word too, somebody really said it twice."""
    if lead and _norm(lead[-1][0]) == _norm(committed[-1][0]):
        return 0
    for k in range(min(len(committed), len(fresh), 4), 0, -1):
        if ([_norm(w[0]) for w in committed[-k:]] == [_norm(w[0]) for w in fresh[:k]]
                and fresh[0][1] - committed[-k][1] < AGAIN_S):
            return k
    return 0


class StreamSession:
    """One utterance's audio + its partial transcripts. Not thread-safe on
    its own: ``add`` runs on the event loop, ``partial`` in a worker thread
    while ``busy`` is set (the loop never mutates ``words`` meanwhile, and
    ``add`` only appends)."""

    def __init__(self, sid: str, stt: Any, vad: Any = None) -> None:
        import numpy as np

        self.id = sid
        self._stt = stt
        self._vad = vad
        self._np = np
        self._chunks: list[Any] = []
        self.n = 0                      # samples received
        self.partial_n = 0              # samples covered by the last partial started
        self.looked_n = 0               # …or look (EAGER_STEP_S)
        self.eager = False
        self.settle = False             # he has paused: hear it through now, without a second pass
        self.words: list[tuple[str, float, float]] = []      # committed + tail (what the bubble shows)
        self.committed: list[tuple[str, float, float]] = []  # agreed on; never changes
        self.tail: list[tuple[str, float, float]] = []       # the last pass's uncommitted words
        self.heard = 0.0                # seconds: up to here there is nothing more to find
        self.seq = 0
        self.busy = False
        self.partial_ms: list[float] = []
        self.closed = False
        self.keep = False               # on a call: may its sound be kept for good (calls/keep.py)?
        self.file_until = 0             # …and up to which sample may a file that was playing be heard in it?

    def add(self, pcm16: bytes) -> None:
        if self.closed or self.n >= MAX_STREAM_S * RATE:
            return
        a = self._np.frombuffer(pcm16[: len(pcm16) // 2 * 2], dtype="<i2").astype("float32") / 32768.0
        self._chunks.append(a)
        self.n += len(a)

    def add_float(self, x: Any) -> None:
        a = self._np.asarray(x, dtype="float32")
        self._chunks.append(a)
        self.n += len(a)

    def audio(self) -> Any:
        if len(self._chunks) > 1:
            self._chunks = [self._np.concatenate(self._chunks)]
        return self._chunks[0] if self._chunks else self._np.zeros(0, dtype="float32")

    def due(self) -> bool:
        if self.busy or self.closed:
            return False
        if self.settle:
            return True
        eager = self.eager and self.n <= EAGER_FOR_S * RATE
        return (self.n - self.partial_n >= int(PARTIAL_STEP_S * RATE)
                or eager and self.n - self.looked_n >= int(EAGER_STEP_S * RATE))

    def partial(self) -> dict[str, Any]:
        """One pass over the uncommitted tail (blocking; run in a thread).

        Pseudo-streaming with the offline recogniser: each pass transcribes
        only the audio after the last *committed* word (plus CONTEXT_S of
        lead-in), never the whole utterance. A word is committed once two
        consecutive passes agree on it (the longest common prefix of their
        tails), or once it ended STABLE_FORCE_S before the pass's end (a word
        that keeps flickering can't stall the commit). Committed words never
        change; ``stable`` says how many lead the list, and only they count
        as new words for the end of turn. A burst of noise the recogniser
        turns into a word once ("Yeah.") is gone on the next pass and never
        committed.

        In an ``eager`` stream the passes in between only look. When it is to
        ``settle``, silence has followed the last word, so the pass commits all.
        """
        np = self._np
        t0 = time.perf_counter()
        end = self.looked_n = self.n
        settle, self.settle = self.settle, False
        look = end - self.partial_n < int(PARTIAL_STEP_S * RATE) and not settle
        before = (self.partial_n, list(self.committed), self.tail, self.words, self.heard)
        stable_ms = round(self.partial_n / RATE * 1000)   # audio every committed word has had two passes over
        self.partial_n = end
        if settle:
            stable_ms = round(end / RATE * 1000)
        x = self.audio()[:end]
        force = end / RATE - STABLE_FORCE_S
        k = 0                                 # an old tail word (the model fell behind) is kept, not lost
        while k < len(self.tail) and self.tail[k][2] <= force:
            k += 1
        self.committed += self.tail[:k]
        self.tail = self.tail[k:]
        cend = max(self.heard, self.committed[-1][2] if self.committed else 0.0)
        w0 = max(0, end - int(WINDOW_S * RATE), int((cend - CONTEXT_S) * RATE))
        win = x[w0:]
        off = w0 / RATE
        segs = self._vad.segments(win) if self._vad is not None else [(0.0, len(win) / RATE)]
        speech_s = round(sum(b - a for a, b in segs), 2)
        lead = cend - off                     # the committed end, on the window's clock
        new = [(max(a, lead), b) for a, b in segs if b > lead]
        fresh: list[tuple[str, float, float]] = []
        model_s = 0.0
        # He has paused after some words: the last may be a short one ("…about it.").
        brief = settle and bool(before[3]) or self.eager and end <= EAGER_FOR_S * RATE
        if sum(b - a for a, b in new) >= (EAGER_MIN_SPEECH_S if brief else MIN_PARTIAL_SPEECH_S):
            # Start CONTEXT_S before the first new speech: after a long pause
            # the silence in between is never fed to the model.
            m0 = int(max(0.0, new[0][0] - CONTEXT_S) * RATE)
            y = np.zeros(len(win) - m0, dtype="float32")
            for s, e in _vad.kept_spans(len(win), segs, MASK_PAD_S):
                s, e = max(s, m0), max(e, m0)
                y[s - m0:e - m0] = win[s:e]
            model_s = len(y) / RATE
            _text, ws = self._stt.words_of(y)
            o = off + m0 / RATE
            # Words re-heard in the lead-in belong to the committed list.
            fresh = [(w, round(s + o, 3), round(e + o, 3)) for w, s, e in ws
                     if w and (s + e) / 2 + o > cend]
            if self.committed:
                again = _heard_again(self.committed, [x for x in ws if x[0]][:-len(fresh) or None], fresh)
                if again:
                    self.heard, fresh = fresh[again - 1][2], fresh[again:]
        elif settle:
            fresh = self.tail                 # nothing more to hear than the pass before did
        k = 0
        while k < min(len(self.tail), len(fresh)) and _norm(self.tail[k][0]) == _norm(fresh[k][0]):
            k += 1
        while k < len(fresh) and (settle or fresh[k][2] <= force):
            k += 1
        self.committed += fresh[:k]
        self.tail = fresh[k:]
        if settle and segs:
            self.heard = max(self.heard, off + segs[-1][1])
        words = self.words = self.committed + self.tail
        stable = len(self.committed)
        if look:
            words, stable = before[1] + fresh, len(before[1])
            self.partial_n, self.committed, self.tail, self.words, self.heard = before
        self.seq += 1
        ms = round((time.perf_counter() - t0) * 1000, 1)
        self.partial_ms.append(ms)
        return {"type": "partial", "id": self.id, "seq": self.seq,
                "text": " ".join(w for w, _, _ in words),
                "words": [[w, s, e] for w, s, e in words],
                "stable": stable, "stable_ms": stable_ms,
                "audio_ms": round(end / RATE * 1000), "ms": ms,
                "model_s": round(model_s, 2), "speech_s": speech_s, "settled": settle}

    def stats(self) -> dict[str, int]:
        out = {"partials": self.seq}
        if self.partial_ms:
            out["partial_ms"] = int(statistics.median(self.partial_ms))
        if self.words:
            out["last_word_ms"] = int(self.words[-1][2] * 1000)
        return out


def _merge_meta(raw: Any, extra: dict[str, Any]) -> str:
    d = raw if isinstance(raw, dict) else {}
    return json.dumps({**d, **extra})


@router.websocket("/stream")
async def voice_stream(ws: WebSocket) -> None:
    e = _voice.engines()
    await ws.accept()
    if e is None:
        await ws.close(code=1013)
        return
    stt = e[0]
    if not hasattr(stt, "words_of"):
        await ws.send_text(json.dumps({"type": "error", "id": None, "detail": "engine can't stream"}))
        await ws.close(code=1013)
        return
    send_lock = asyncio.Lock()
    tasks: set[asyncio.Task] = set()
    cur: StreamSession | None = None

    async def send(obj: dict[str, Any]) -> None:
        async with send_lock:
            try:
                await ws.send_text(json.dumps(obj))
            except Exception:  # closed under us: the client fell back already
                pass

    def spawn(coro) -> None:
        t = asyncio.create_task(coro)
        tasks.add(t)
        t.add_done_callback(tasks.discard)

    async def run_partial(s: StreamSession) -> None:
        try:
            async with _voice._STT_SEM:
                if s.closed:
                    return
                out = await asyncio.to_thread(s.partial)
            if not s.closed:
                await send(out)
        except Exception as ex:   # a failed partial costs nothing; the final still runs
            log.warning("stream: partial failed: %s", ex)
        finally:
            s.busy = False
        if s.due():               # audio piled up while the model ran
            s.busy = True
            spawn(run_partial(s))

    # For the next "why was I cut off": times and lengths in the log, never a word of it.
    line = f"{id(ws) & 0xffff:04x}"

    async def watch() -> None:
        while True:
            t0 = time.perf_counter()
            await asyncio.sleep(0.5)
            if (late := time.perf_counter() - t0 - 0.5) >= STALL_S:
                log.warning("stream %s: the console stood still for %.1f s", line, late)

    async def run_final(s: StreamSession, meta: Any) -> None:
        t0 = time.perf_counter()
        log.info("stream %s: %.40r ended after %.1f s, %d partials", line, s.id, s.n / RATE, s.seq)
        try:
            x = s.audio()
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
                tmp.write(_voice.wav_bytes(x, RATE))
                path = Path(tmp.name)
            m = _merge_meta(meta, {"total_ms": int(len(x) / RATE * 1000), **s.stats()})
            res = await _voice.transcribe_file(path, ".wav", path.stat().st_size, m, client=_kept.client_of(ws),
                                               of=_voice._clips.whose(ws))
            await send({"type": "final", "id": s.id, "result": res})
            log.info("stream %s: %.40r written down in %.1f s%s", line, s.id, time.perf_counter() - t0,
                     ", but the line is gone" if gone else "")
        except Exception as ex:
            detail = getattr(ex, "detail", None) or type(ex).__name__
            log.warning("stream: final failed: %s", detail)
            await send({"type": "error", "id": s.id, "detail": str(detail)})

    gone = False
    watching = asyncio.create_task(watch())
    log.info("stream %s: line opened (%s)", line, _kept.client_of(ws))
    await send({"type": "settings", "interrupt": _voice.interrupt(), "quiet_min": _voice.quiet_min()})
    try:
        while True:
            msg = await ws.receive()
            if msg.get("type") == "websocket.disconnect":
                break
            if msg.get("bytes") is not None:
                _voice.mark_activity()
                if cur is not None:
                    cur.add(msg["bytes"])
                    if cur.due():
                        cur.busy = True
                        spawn(run_partial(cur))
                continue
            try:
                d = json.loads(msg.get("text") or "{}")
            except ValueError:
                continue
            kind, sid = d.get("type"), str(d.get("id") or "")[:40]
            if kind == "start":
                if cur is not None:
                    cur.closed = True
                # Per utterance: whatever recogniser voice.py picks now (the
                # STT language can change mid-conversation).
                e = _voice.engines()
                if e is not None and hasattr(e[0], "words_of"):
                    stt = e[0]
                cur = StreamSession(sid, stt, _vad.vad())
                cur.eager = bool(d.get("eager"))
            elif kind in ("final", "cancel") and cur is not None and cur.id == sid:
                s, cur = cur, None
                s.closed = True
                if s.eager:            # so that "I couldn't interrupt you" can be looked up; no words
                    log.info("stream: a sound over her voice, %s after %.1f s, %d words", kind, s.n / RATE, len(s.words))
                if kind == "final":
                    spawn(run_final(s, d.get("meta")))
    except WebSocketDisconnect:
        pass
    finally:
        gone = True
        watching.cancel()
        log.info("stream %s: line closed, %s, %d still at work", line,
                 f"{cur.n / RATE:.1f} s of sound in an open stream" if cur is not None else "no stream open", len(tasks))
        if cur is not None:
            cur.closed = True
        for t in list(tasks):
            if not t.done():
                try:
                    await asyncio.wait_for(asyncio.shield(t), timeout=10)
                except Exception:
                    pass
