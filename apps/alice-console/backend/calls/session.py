"""One call, from the first ring to the last bit cleaned up."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import tempfile
import time
import uuid
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable

import numpy as np

from .. import speakable, stream_stt, vad, voice
from .audio import DUCK_GAIN, RATE, STT_RATE, CallAudio, to_stt, wav_to_call
from .turns import Turns, now_ms

log = logging.getLogger("alice-console.calls")

ANSWER_TIMEOUT_S = 75.0      # signal-cli gives up ringing after 60
HOLD_S = 8.0                 # no answer yet: say one short thing, so the line doesn't seem dead
IDLE_S = 300.0               # nobody has said anything for this long: hang up
WARN_S = 120.0               # this long before a call has lasted as long as it may, she says so
END_GRACE_S = 2.5            # Alice hangs up: let the goodbye she just wrote arrive and be said
END_MAX_S = 30.0             # …but not for longer than this
TAIL_S = 0.1                 # how often the chat log is looked at
PREROLL_S = 1.0
STT_FAILURES = 3
ELSEWHERE = "I've written the answer in the chat."
_SOCKET_NAME = re.compile(r"call-\d{1,20}\.sock")
_SHM = "/dev/shm" if os.access("/dev/shm", os.W_OK) else None   # a clip is never written to disk


@dataclass(frozen=True)
class Caller:
    id: str
    name: str
    thread: str | None                 # their console chat; None = the owner's
    signal: tuple[str, ...]            # numbers and account ids


@dataclass(frozen=True)
class Deps:
    """What a call needs from the console."""

    #: text, thread, client_id → put a voice message in the chat (raises if it can't)
    post: Callable[[str, "str | None", str], Awaitable[None]]
    #: thread → the chat log Alice's answers land in
    chat_log: Callable[["str | None"], Path]
    #: does the server that ``post`` talks to know what a call is? One that
    #: doesn't would answer with private notes, on what may be a loudspeaker
    server_ready: Callable[[], Awaitable[bool]]


async def new_rows(path: Path) -> AsyncIterator[dict[str, Any]]:
    """Rows appended to a chat log from now on."""
    def size() -> int:
        try:
            return path.stat().st_size
        except OSError:
            return 0

    pos, buf = size(), b""
    while True:
        await asyncio.sleep(TAIL_S)
        n = size()
        if n < pos:                    # rewritten (a message was edited): old rows, skip them
            pos, buf = n, b""
        if n == pos:
            continue
        with path.open("rb") as fh:
            fh.seek(pos)
            buf += fh.read()
            pos = fh.tell()
        *lines, buf = buf.split(b"\n")
        for line in lines:
            with contextlib.suppress(ValueError):
                row = json.loads(line)
                if isinstance(row, dict):
                    yield row


class Call:
    def __init__(self, who: Caller, deps: Deps, folder: Path, signal: Any, *,
                 call_id: int | None = None, opening: str = "", max_s: float = 3600.0) -> None:
        self.who, self.call_id = who, call_id
        self._max_s = max_s
        self._warned = False
        self.outgoing = call_id is None
        self._deps, self._folder, self._signal = deps, folder, signal
        self._opening = opening or f"Hi {who.name}."
        self._connected: asyncio.Future = asyncio.get_running_loop().create_future()
        self._over = asyncio.Event()
        self.reason = ""
        self._socket: Path | None = None
        self._turns: Turns | None = None
        self._audio: CallAudio | None = None
        self._tasks: set[asyncio.Task] = set()
        # hearing
        self._ring: deque[np.ndarray] = deque()
        self._stream: stream_stt.StreamSession | None = None
        self._stt_failures = 0
        self._heard_text = ("", "")    # stream, what was heard in it so far
        # speaking
        self._texts: asyncio.Queue[tuple[int, str]] = asyncio.Queue()
        self._ready: deque[np.ndarray] = deque()
        self._gen = 0                  # goes up when she is interrupted; older speech is dropped
        self._unsaid = 0               # texts not completely turned into speech yet
        self._speaking = False
        self._wake = asyncio.Event()
        self._end_at: float | None = None
        # the chat
        self._turn_of: dict[str, int] = {}      # client id of what was said here → turn
        self._ours: dict[str, int] = {}         # the time of its row in the chat → turn
        self._others: set[str] = set()          # the times of messages from elsewhere
        self.said: set[str] = set()             # ids of the answers that were read out
        self._sent_at: float | None = None      # of a message nobody has answered or excused
        self._active_at = time.monotonic()
        self._heard_until = 0.0        # ms: the caller's last word
        self.metrics: list[dict[str, int]] = []
        self._metric: dict[str, float] | None = None

    # ── what the bridge tells it ──

    def connected(self, device: str | None) -> None:
        if not self._connected.done():
            self._connected.set_result(device)

    async def decided(self) -> bool:
        """Wait until it is answered (True) or over (False)."""
        over = asyncio.create_task(self._over.wait())
        await asyncio.wait({self._connected, over}, return_when=asyncio.FIRST_COMPLETED)
        over.cancel()
        return self._connected.done()

    @property
    def ended(self) -> bool:
        return self._over.is_set()

    def over(self, reason: str) -> None:
        if not self._over.is_set():
            self.reason = reason
            self._over.set()

    def end_soon(self) -> None:
        """Alice hangs up, once she has said what she still has to say."""
        self._end_at = time.monotonic() + END_GRACE_S

    # ── life of a call ──

    async def run(self) -> None:
        try:
            self._turns = await Turns.start()
            self.say(self._opening)                  # ready by the time they can hear it
            self._spawn(self._prepare())
            if not self.outgoing:
                await self._signal.request("acceptCall", callId=self.call_id)
            over = asyncio.create_task(self._over.wait())
            self._tasks.add(over)
            await asyncio.wait({self._connected, over}, timeout=ANSWER_TIMEOUT_S,
                               return_when=asyncio.FIRST_COMPLETED)
            if self._over.is_set() or not self._connected.done():
                self.over("not_answered")
                return
            log.info("calls: connected with %s", self.who.id)
            self._active_at = self._began_at = time.monotonic()
            self._audio = await CallAudio.connect(self._audio_path(self._connected.result()))
            for part in (self._listen(), self._speak(), self._read_chat(), self._mind()):
                self._spawn(part)
            await over
        except Exception as e:  # noqa: BLE001 — whatever it was, hang up below
            log.warning("calls: %s: %s", type(e).__name__, e)
            self.over(f"error:{type(e).__name__}")
        except asyncio.CancelledError:
            self.over("console_stopping")
            raise
        finally:
            # "signal:…": Signal ended it, so there is nothing left to hang up.
            await asyncio.shield(self._clean_up(hang_up=not self.reason.startswith("signal:")))

    async def _clean_up(self, *, hang_up: bool) -> None:
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        if self._stream is not None:
            self._stream.closed = True
        for x in (self._audio, self._turns):
            if x is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(x.close(), 3)
        if hang_up and self.call_id is not None:
            try:
                await self._signal.request("hangupCall", callId=self.call_id)
            except Exception as e:  # noqa: BLE001 — usually it is over already
                log.info("calls: hanging up: %s", e)
        if self._socket is not None:
            self._socket.unlink(missing_ok=True)
        self._ring.clear()
        self._ready.clear()
        log.info("calls: call with %s is over (%s)", self.who.id, self.reason)

    def _audio_path(self, device: str | None) -> Path:
        """The call's audio socket. The container calls the shared folder
        something else, so only the name counts, and only a proper one."""
        name = Path(str(device or "").removeprefix("unix:")).name
        if not str(device or "").startswith("unix:") or not _SOCKET_NAME.fullmatch(name):
            raise RuntimeError("the call has no audio socket (is it our signal-call-tunnel?)")
        self._socket = self._folder / name
        return self._socket

    def _spawn(self, coro: Any) -> None:
        async def guarded() -> None:
            try:
                await coro
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.warning("calls: %s: %s", type(e).__name__, e)
                self.over(f"error:{type(e).__name__}")

        t = asyncio.create_task(guarded())
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    # ── hearing ──

    async def _listen(self) -> None:
        async for frame in self._audio.frames():
            voice.mark_activity()              # deploys wait for a quiet moment
            self._ring.append(frame)
            while sum(map(len, self._ring)) - len(self._ring[0]) > PREROLL_S * RATE:
                self._ring.popleft()
            if self._stream is not None:
                self._feed(frame)
            await self._do(await self._turns.pcm(frame.tobytes(), RATE, self._speaking))
        await asyncio.sleep(0.3)               # Signal says why at about the same time
        self.over("audio_closed")

    def _feed(self, x: np.ndarray) -> None:
        s = self._stream
        s.add(to_stt(x).tobytes())
        if s.due():
            s.busy = True
            self._spawn(self._partial(s))

    async def _partial(self, s: stream_stt.StreamSession) -> None:
        try:
            async with voice._STT_SEM:
                if s.closed:
                    return
                out = await asyncio.to_thread(s.partial)
            self._stt_failures = 0
        except Exception as e:  # noqa: BLE001 — one failed pass costs nothing
            self._stt_failures += 1
            log.warning("calls: listening failed: %s", type(e).__name__)
            if self._stt_failures >= STT_FAILURES:
                self._sorry("I can't hear you properly right now. Please write to me instead.")
                self.end_soon()
            return
        finally:
            s.busy = False
        if not s.closed:
            # A short last word ("…about it.") is heard once and then left out,
            # because so little sound isn't worth another pass. Without it the
            # sentence seems to trail off, and she would wait longer.
            sid, before = self._heard_text
            if sid == s.id and out["text"] and not out["model_s"] and before.startswith(out["text"]):
                out["text"] = before
            self._heard_text = (s.id, out["text"])
            await self._do(await self._turns.ask("partial", id=s.id, msg=out))
        if s.due():
            s.busy = True
            self._spawn(self._partial(s))

    async def _final(self, s: stream_stt.StreamSession) -> None:
        try:
            with tempfile.NamedTemporaryFile(suffix=".wav", dir=_SHM, delete=False) as tmp:
                tmp.write(voice.wav_bytes(s.audio(), STT_RATE))
            path = Path(tmp.name)
            res = await voice.transcribe_file(path, ".wav", path.stat().st_size, '{"mode": "call"}')
        except Exception as e:  # noqa: BLE001
            log.warning("calls: transcription failed: %s", type(e).__name__)
            res = None
            self._sorry("Sorry, I didn't catch that.")
        await self._do(await self._turns.ask("final", id=s.id, res=res))

    async def _do(self, effects: list[dict[str, Any]]) -> None:
        """Carry out what the turn machine decided."""
        for e in effects:
            do = e["do"]
            if do == "stream_start":
                x = np.concatenate(self._ring)[-e["samples"]:]
                self._stream = stream_stt.StreamSession(e["id"], voice.engines()[0], vad.vad())
                self._feed(x)
            elif do in ("stream_final", "stream_cancel"):
                s, self._stream = self._stream, None
                if s is not None:
                    s.closed = True
                    if do == "stream_final":
                        self._active_at = time.monotonic()
                        last_word = s.words[-1][2] if s.words else s.n / STT_RATE
                        self._heard_until = now_ms() - (s.n / STT_RATE - last_word) * 1000
                        self._spawn(self._final(s))
            elif do == "send":
                self._spawn(self._send(e))
            elif do == "stop_tts" and e.get("why") != "floor":
                self._hush()
            elif do == "duck":
                self._audio.gain = DUCK_GAIN
            elif do == "unduck":
                self._audio.gain = 1.0
        self._wake.set()

    # ── the chat ──

    async def _send(self, e: dict[str, Any]) -> None:
        client_id = f"call-{uuid.uuid4().hex}"
        self._turn_of[client_id] = e["turn"]
        self._sent_at = time.monotonic()
        self._metric = {"end": self._heard_until, "send": now_ms()}
        try:
            await self._deps.post(e["text"], self.who.thread, client_id)
        except Exception as ex:  # noqa: BLE001
            log.warning("calls: the message didn't go through: %s", type(ex).__name__)
            self._sent_at = None
            self._sorry("Sorry, something is broken on my side and I can't take that in. "
                        "Please try again in a few minutes.")

    async def _read_chat(self) -> None:
        async for row in new_rows(self._deps.chat_log(self.who.thread)):
            at = str(row.get("at"))
            if row.get("from") != "alice":
                turn = self._turn_of.get(str(row.get("client_id") or ""))
                if turn is None:
                    self._others.add(at)
                    continue
                self._ours[at] = turn
                if not row.get("queued"):
                    await self._do(await self._turns.ask("sent", turn=turn))
                continue
            text, turn = self._to_say(row)
            if not text:
                continue
            fx = await self._turns.ask("reply", key=str(row.get("id") or at), kind="reply", turn=turn)
            if any(f["do"] == "reply" and f["verdict"] == "speak" for f in fx):
                self._sent_at = None
                if self._metric and "reply" not in self._metric:
                    self._metric["reply"] = now_ms()
                if text != ELSEWHERE:
                    self.said.add(str(row.get("id")))
                self.say(text)
            await self._do(fx)

    def _to_say(self, row: dict[str, Any]) -> tuple[str, int]:
        """What to read out of a message of hers, and which turn it answers.

        Only answers to what was said on this call. Everything else, such as the
        answer to a question typed in the console, may be private and stays there."""
        text = str(row.get("text") or "").strip()
        also = row.get("also_in_reply_to")
        answers = {str(a) for a in (row.get("in_reply_to"), *(also if isinstance(also, list) else ())) if a}
        ours = [self._ours[a] for a in answers if a in self._ours]
        if row.get("kind") != "reply" or not text or not ours:
            return "", 0
        # It also answers something typed, or something typed in the very same
        # second (all that tells two messages apart is their time).
        if len(ours) < len(answers) or answers & self._others:
            text = ELSEWHERE
        return text, max(ours)

    # ── speaking ──

    def say(self, text: str) -> None:
        self._unsaid += 1
        self._texts.put_nowait((self._gen, text))

    _sorry = say

    def _hush(self) -> None:
        self._gen += 1
        self._ready.clear()
        if self._audio is not None:
            self._audio.gain = 1.0
            self._audio.stop()

    async def _prepare(self) -> None:
        """Texts → sentences → speech, one sentence at a time and in order."""
        while True:
            gen, text = await self._texts.get()
            try:
                backend = speakable.active_backend(voice.VOICE_BACKEND)
                async for sentence in speakable.stream(text, backend=backend):
                    sentence = voice.speech_text(sentence)
                    if gen != self._gen:
                        break
                    if not sentence:
                        continue
                    async with voice._TTS_SEM:
                        wav = await asyncio.to_thread(voice.engines()[1].synth, sentence)
                    pcm = await asyncio.to_thread(wav_to_call, wav)
                    if gen == self._gen:
                        self._ready.append(pcm)
                        self._wake.set()
            except Exception as e:  # noqa: BLE001 — the text is in the chat; the call goes on
                log.warning("calls: speaking failed: %s", type(e).__name__)
            finally:
                self._unsaid -= 1
                self._wake.set()

    async def _woken(self) -> None:
        self._wake.clear()
        await self._wake.wait()

    async def _speak(self) -> None:
        while True:
            if not self._ready or not self._turns.can_speak:
                await self._woken()
                continue
            fx = await self._turns.ask("tts_started")
            if any(f["do"] == "stop_tts" for f in fx):      # the caller was quicker
                await self._woken()
                continue
            self._speaking = True
            gen = self._gen
            await self._do(fx)
            while gen == self._gen:
                if self._ready:
                    await self._audio.play(self._ready.popleft(), self._first_sound)
                elif self._unsaid:
                    await self._woken()
                else:
                    break
            self._speaking = False
            self._active_at = time.monotonic()
            await self._do(await self._turns.ask("tts_ended", more=False))

    def _first_sound(self) -> None:
        m, now = self._metric, now_ms()
        if m is None or "reply" not in m:
            return
        self._metric = None
        out = {"total_ms": now - m["end"], "turn_end_ms": m["send"] - m["end"],
               "alice_ms": m["reply"] - m["send"], "speech_ms": now - m["reply"]}
        self.metrics.append({k: round(v) for k, v in out.items()})
        log.info("calls: delay %s", json.dumps(self.metrics[-1]))

    # ── the clock ──

    async def _mind(self) -> None:
        while True:
            await asyncio.sleep(0.25)
            now = time.monotonic()
            busy = self._speaking or self._ready or self._unsaid
            left = self._began_at + self._max_s - now
            if self._end_at is not None:
                if now >= self._end_at and (not busy or now >= self._end_at + END_MAX_S):
                    self.over("alice_hung_up")
            elif left <= 0:
                self.say("I have to hang up now. You can call me again.")
                self.end_soon()
            elif left <= min(WARN_S, self._max_s / 2) and not self._warned:
                self._warned = True
                self.say("We've been talking for a long time. I'll have to hang up soon.")
            elif self._sent_at is not None and now - self._sent_at > HOLD_S:
                self._sent_at = None
                if not busy and not self._turns.hearing and self._turns.can_speak:
                    self.say("One moment.")
            elif now - self._active_at > IDLE_S and not busy:
                self.say("I'm not done with that yet. I'll write you the answer and hang up now."
                         if self._turns.waiting else "I'll hang up now. Call me again any time.")
                self.end_soon()
