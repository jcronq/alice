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
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable

import numpy as np

from .. import speakable, stream_stt, vad, voice
from .audio import DUCK_GAIN, RATE, STT_RATE, CallAudio, to_stt, wav_to_call
from .phrases import CHECKS, FILLERS, Phrases, greeting
from .turns import Turns, now_ms

log = logging.getLogger("alice-console.calls")

ANSWER_TIMEOUT_S = 75.0      # signal-cli gives up ringing after 60
# relay: through Signal's servers. direct_first: straight if possible. direct: never through a server.
PATHS = ("relay", "direct_first", "direct")
PATH_CHECK_S = 2.0           # signal-call-tunnel says how the sound may go, or is too old to know
CONNECT_S = 8.0              # they called and we accepted: the line is up within a second, or not at all
GREET_AFTER_S = 0.2          # their phone needs a moment too, and would swallow the first word
FILL_AFTER_S = (2.5, 9.0)    # no answer this long after their turn: say something short, twice at most
ONSET_HOLD_S = 1.5           # an answer waits this long at most for a sound that may be the caller
IDLE_S = 300.0               # nobody has said anything for this long: hang up
WARN_S = 120.0               # this long before a call has lasted as long as it may, she says so
END_GRACE_S = 2.5            # Alice hangs up: let the goodbye she just wrote arrive and be said
END_MAX_S = 30.0             # …but not for longer than this
TAIL_S = 0.05                # how often the chat log is looked at
PREROLL_S = 1.0
STT_FAILURES = 3
ELSEWHERE = "I've written the answer in the chat."
# What Signal says when it couldn't connect the two, as opposed to somebody hanging up.
NO_LINE = frozenset({"no_line", "signal:connectionfailure", "signal:timeout", "signal:signalingfailure",
                     "signal:internalfailure", "signal:tunnel_exit", "signal:tunnel_error",
                     "signal:tunnel_spawn_error"})
FIRST_PIECE = 70             # characters
_CLAUSE = re.compile(r"[,;:]\s")
_SOCKET_NAME = re.compile(r"call-\d{1,20}\.sock")
_SHM = "/dev/shm" if os.access("/dev/shm", os.W_OK) else None   # a clip is never written to disk


@dataclass(frozen=True)
class Caller:
    id: str
    name: str
    thread: str | None                 # their console chat; None = the owner's
    signal: tuple[str, ...]            # numbers and account ids
    path: str = "relay"                # how the sound may go: PATHS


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


@dataclass(eq=False)
class Speech:
    """Something she says."""

    text: str
    kind: str = "notice"               # notice | answer | greeting | filler
    turn: int = 0                      # the turn it answers
    sound: deque[np.ndarray] = field(default_factory=deque)    # sentence by sentence
    made: bool = False                 # nothing more to come
    dropped: bool = False
    ready_at: float = 0.0              # its first sentence could be heard
    begun: bool = False

    @property
    def over(self) -> bool:
        return self.dropped or (self.made and not self.sound)


def sentences(text: str) -> list[str]:
    """What to say, a piece at a time. She is told to write for the ear; what
    isn't gets the quick clean-up, not the console's rewriting by a model, which
    may take more than a second. A long first sentence begins with a part of it:
    making speech takes a fifth of the time it lasts."""
    out = (speakable.fallback_sentences if speakable.needs_rewrite(text) else speakable.split_sentences)(text)
    out = [s for s in (voice.speech_text(x) for x in out) if s]
    if out and len(out[0]) > FIRST_PIECE and (m := _CLAUSE.search(out[0], 25, len(out[0]) - 15)):
        out[:1] = [out[0][:m.end()].rstrip(), out[0][m.end():].lstrip()]
    return out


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
                 call_id: int | None = None, opening: str = "", max_s: float = 3600.0,
                 answer_s: float = ANSWER_TIMEOUT_S, phrases: Phrases | None = None,
                 tell: Callable[..., bool] = lambda **_d: False) -> None:
        self.who, self.call_id = who, call_id
        self._max_s = max_s
        self._warned = False
        self.outgoing = call_id is None
        self._deps, self._folder, self._signal = deps, folder, signal
        self._opening = opening
        self._answer_s = answer_s
        self._phrases = phrases or Phrases()
        self._tell = tell              # a word to Alice's daemon
        self._t0 = time.monotonic()
        self._connected: asyncio.Future = asyncio.get_running_loop().create_future()
        self._over = asyncio.Event()
        self.reason = ""
        self._accepted = False
        self._path_allowed: asyncio.Future = asyncio.get_running_loop().create_future()
        self.ring_back = False         # she calls because their own call didn't connect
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
        self._to_make: asyncio.Queue[Speech] = asyncio.Queue()
        self._speech: deque[Speech] = deque()    # what she still has to say, in order
        self._now: Speech | None = None          # what she is saying
        self._gen = 0                  # goes up when she is interrupted
        self._speaking = False
        self._wake = asyncio.Event()
        self._end_at: float | None = None
        # the chat
        self._turn_of: dict[str, int] = {}      # client id of what was said here → turn
        self._ours: dict[str, int] = {}         # the time of its row in the chat → turn
        self._others: set[str] = set()          # the times of messages from elsewhere
        self.said: set[str] = set()             # ids of the answers that were read out
        self._owed: set[int] = set()            # turns without an answer
        self._quiet_since = 0.0        # the line has been quiet since (their turn, or an answer, ended)
        self._filled = 0               # fillers said since then
        self._active_at = time.monotonic()
        # times (ms), never words
        self._heard_until = 0.0        # the caller's last word
        self._cut_at = 0.0             # their turn was over
        self._began: dict[str, float] = {}      # message → Alice's turn on it began
        self._times: dict[int, dict[str, float]] = {}
        self.metrics: list[dict[str, int]] = []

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

    @property
    def no_line(self) -> bool:
        """They called and she accepted, but the two phones never got connected."""
        return (not self.outgoing and not self._connected.done()
                and (self.reason == "no_relays" or (self._accepted and self.reason.lower() in NO_LINE)))

    @property
    def answered(self) -> bool:
        return self._connected.done()

    def path_news(self, news: str) -> None:
        """What signal-call-tunnel says about the way the sound goes."""
        what, _, path = news.partition(":")
        if what == "path_allowed" and not self._path_allowed.done():
            self._path_allowed.set_result(path)
        elif what == "no_relays":              # nothing can connect: don't wait for it
            self.over("no_relays")
        elif what == "path" and path == "relay" and self.who.path == "direct":
            self.over("went_over_a_relay")     # the tunnel has hung up as well

    async def _path_is_right(self) -> bool:
        """An older signal-call-tunnel knows nothing of paths and would use a
        relay for somebody who wants none."""
        if self.who.path != "direct":
            return True
        done, _ = await asyncio.wait({self._path_allowed}, timeout=PATH_CHECK_S)
        return bool(done) and self._path_allowed.result() == "direct"

    def step(self, what: str) -> None:
        log.info("calls: %s after %d ms", what, (time.monotonic() - self._t0) * 1000)

    def began(self, at: str) -> None:
        """Alice's turn on the message from ``at`` has begun."""
        self._began.setdefault(at, now_ms())

    def end_soon(self) -> None:
        """Alice hangs up, once she has said what she still has to say."""
        self._end_at = time.monotonic() + END_GRACE_S

    # ── life of a call ──

    async def run(self) -> None:
        try:
            self._turns = await Turns.start()
            self._spawn(self._prepare())
            # Ready by the time they can hear it.
            first = self._opening or greeting(self.who.name)
            self.say(first, "notice" if self._opening else "greeting")
            if self.outgoing:
                self._spawn(self._check_path())
            else:
                if not await self._check_path():
                    return
                await self._signal.request("acceptCall", callId=self.call_id)
                self._accepted = True
                self.step("accepted")
            over = asyncio.create_task(self._over.wait())
            self._tasks.add(over)
            await asyncio.wait({self._connected, over}, return_when=asyncio.FIRST_COMPLETED,
                               timeout=self._answer_s if self.outgoing else CONNECT_S)
            if self._over.is_set() or not self._connected.done():
                self.over("not_answered" if self.outgoing else "no_line")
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

    async def _check_path(self) -> bool:
        if self.outgoing and self.who.path == "direct":        # nothing to ask before it is dialled
            while self.call_id is None:
                await asyncio.sleep(0.05)
        if not await self._path_is_right():
            log.warning("calls: %s wants direct calls only, but signal-call-tunnel can't do that: "
                        "build it again with bin/alice-call-tunnel", self.who.id)
            self.over("no_direct_program")
        return not self.ended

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
        self._speech.clear()
        for turn in list(self._times):
            self._log_times(turn, "unanswered")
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
                self.say("I can't hear you properly right now. Please write to me instead.")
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
            self.say("Sorry, I didn't catch that.")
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
                        self._cut_at = now_ms()
                        last_word = s.words[-1][2] if s.words else s.n / STT_RATE
                        self._heard_until = now_ms() - (s.n / STT_RATE - last_word) * 1000
                        self._spawn(self._final(s))
            elif do == "send":
                self._spawn(self._send(e))
            elif do == "check":                    # "can you hear me?", with an answer on its way
                if not self._busy:
                    self._quiet_since, self._filled = time.monotonic(), 1
                    self._fill(CHECKS)
            elif do == "drop_before":              # they changed the matter
                for sp in self._speech:
                    sp.dropped |= sp.kind == "answer" and sp.turn < e["turn"]
                self._owed = {t for t in self._owed if t >= e["turn"]}
                for turn in [t for t in self._times if t < e["turn"]]:
                    self._log_times(turn, "overtaken")
            elif do == "stop_tts" and e.get("why") != "floor":
                self._hush()
            elif do == "duck":
                self._audio.gain = DUCK_GAIN
            elif do == "unduck":
                self._audio.gain = 1.0
        self._wake.set()

    # ── the chat ──

    async def _send(self, e: dict[str, Any]) -> None:
        client_id, turn = f"call-{uuid.uuid4().hex}", e["turn"]
        self._turn_of[client_id] = turn
        self._owed.add(turn)
        self._quiet_since, self._filled = time.monotonic(), 0
        for sp in self._speech:                    # too late to say hello
            sp.dropped |= sp.kind == "greeting" and not sp.begun
        times = self._times[turn] = {"end": self._heard_until, "cut": self._cut_at, "send": now_ms()}
        try:
            await self._deps.post(e["text"], self.who.thread, client_id)
        except Exception as ex:  # noqa: BLE001
            log.warning("calls: the message didn't go through: %s", type(ex).__name__)
            self._owed.discard(turn)
            self._times.pop(turn, None)
            self.say("Sorry, something is broken on my side and I can't take that in. "
                     "Please try again in a few minutes.")
            return
        times["posted"] = now_ms()
        self._tell(op="wake")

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
            text, turns = self._to_say(row)
            if not text:
                continue
            turn = max(turns)
            fx = await self._turns.ask("reply", key=str(row.get("id") or at), kind="reply", turn=turn,
                                       also=[t for t in turns if t != turn])
            self._owed.difference_update(turns)
            for t in turns:
                if t != turn:
                    self._times.pop(t, None)
            times = self._times.get(turn, {})
            began = [self._began[a] for a, t in self._ours.items() if t == turn and a in self._began]
            if began:
                times.setdefault("began", began[0])
            times.setdefault("answer", now_ms())
            if any(f["do"] == "reply" and f["verdict"] == "speak" for f in fx):
                if text != ELSEWHERE:
                    self.said.add(str(row.get("id")))
                self.say(text, "answer", turn)
            else:
                self._log_times(turn, "overtaken")
            await self._do(fx)

    def _to_say(self, row: dict[str, Any]) -> tuple[str, list[int]]:
        """What to read out of a message of hers, and which turns it answers.

        Only answers to what was said on this call. Everything else, such as the
        answer to a question typed in the console, may be private and stays there."""
        text = str(row.get("text") or "").strip()
        also = row.get("also_in_reply_to")
        answers = {str(a) for a in (row.get("in_reply_to"), *(also if isinstance(also, list) else ())) if a}
        ours = [self._ours[a] for a in answers if a in self._ours]
        if row.get("kind") != "reply" or not text or not ours:
            return "", []
        # It also answers something typed, or something typed in the very same
        # second (all that tells two messages apart is their time).
        if len(ours) < len(answers) or answers & self._others:
            text = ELSEWHERE
        return text, ours

    # ── speaking ──

    def say(self, text: str, kind: str = "notice", turn: int = 0) -> None:
        sp = Speech(text, kind, turn)
        self._speech.append(sp)
        sound = self._phrases.sound(text)
        if sound is not None:                      # made beforehand
            self._add_sound(sp, sound)
            sp.made = True
        else:
            self._to_make.put_nowait(sp)
        self._wake.set()

    @property
    def _busy(self) -> bool:
        return self._speaking or any(not sp.over for sp in self._speech)

    def _fill(self, phrases: tuple[str, ...]) -> None:
        self.say(self._phrases.pick(phrases), "filler")

    def _hush(self) -> None:
        """They talk over her: what she is saying is over. An answer she hasn't
        begun yet is not; she gives it when they are done."""
        self._gen += 1
        for sp in self._speech:
            sp.dropped |= sp is self._now or sp.kind in ("greeting", "filler")
        if self._audio is not None:
            self._audio.gain = 1.0
            self._audio.stop()

    def _add_sound(self, sp: Speech, pcm: np.ndarray) -> None:
        if not sp.ready_at:
            sp.ready_at = time.monotonic()
            if sp.kind == "answer" and sp.turn in self._times:
                self._times[sp.turn]["made"] = now_ms()
        sp.sound.append(pcm)
        self._wake.set()

    async def _prepare(self) -> None:
        """Texts → sentences → speech, one sentence at a time and in order."""
        while True:
            sp = await self._to_make.get()
            try:
                for sentence in sentences(sp.text):
                    if sp.dropped:
                        break
                    pcm = await self._phrases.make(sentence)
                    if not sp.dropped:
                        self._add_sound(sp, pcm)
            except Exception as e:  # noqa: BLE001 — the text is in the chat; the call goes on
                log.warning("calls: speaking failed: %s", type(e).__name__)
            finally:
                sp.made = True
                self._wake.set()

    async def _woken(self) -> None:
        self._wake.clear()
        await self._wake.wait()

    def _next(self) -> Speech | None:
        """What comes next, if its sound is there."""
        while self._speech and self._speech[0].over:
            self._speech.popleft()
        return self._speech[0] if self._speech and self._speech[0].sound else None

    def _may_say(self, sp: Speech) -> bool:
        if not self._turns.can_speak:
            return False
        # A sound that has just begun may be them. If she started now, they would
        # stop her and never hear it. Any noise will do for that, so not for long.
        return (not self._turns.onset or sp.kind == "greeting"
                or time.monotonic() - sp.ready_at > ONSET_HOLD_S)

    async def _speak(self) -> None:
        await asyncio.sleep(GREET_AFTER_S)
        while True:
            sp = self._next()
            if sp is None or not self._may_say(sp):
                await self._woken()
                continue
            fx = await self._turns.ask("tts_started")
            if any(f["do"] == "stop_tts" for f in fx):      # the caller was quicker
                await self._woken()
                continue
            self._speaking = True
            gen, answered = self._gen, False
            await self._do(fx)
            while gen == self._gen and (sp := self._next()) is not None:
                self._now = sp
                answered |= sp.kind == "answer"
                await self._audio.play(sp.sound.popleft(), lambda sp=sp: self._first_sound(sp))
                while gen == self._gen and not sp.sound and not sp.over:      # the next sentence
                    await self._woken()
            self._now = None
            self._speaking = False
            self._active_at = time.monotonic()
            if answered:                           # and another one may still be due
                self._quiet_since, self._filled = self._active_at, 0
            await self._do(await self._turns.ask("tts_ended", more=False))

    # ── times ──

    def _first_sound(self, sp: Speech) -> None:
        if sp.begun:
            return
        sp.begun = True
        if sp.kind == "greeting":
            log.info("calls: greeting %d ms after connecting", (time.monotonic() - self._began_at) * 1000)
        elif sp.kind == "filler" and self._times:
            self._times[max(self._times)].setdefault("filler", now_ms())
        elif sp.kind == "answer" and sp.turn in self._times:
            self._times[sp.turn]["sound"] = now_ms()
            self._log_times(sp.turn)

    def _log_times(self, turn: int, instead: str = "") -> None:
        """Every step from the caller's last word to the first sound of her answer."""
        t = self._times.pop(turn, None)
        if t is None:
            return
        out: dict[str, Any] = {"turn": turn}
        last = t["end"]
        for name, key in (("pause", "cut"), ("words", "send"), ("post", "posted"), ("wake", "began"),
                          ("think", "answer"), ("voice", "made"), ("floor", "sound")):
            if key in t:
                out[f"{name}_ms"], last = round(t[key] - last), t[key]
        if "filler" in t:
            out["filler_after_ms"] = round(t["filler"] - t["end"])
        if instead:
            out["not_said"] = instead
        else:
            out["total_ms"] = round(t["sound"] - t["end"])
            self.metrics.append(out)
        log.info("calls: times %s", json.dumps(out))

    # ── the clock ──

    async def _mind(self) -> None:
        while True:
            await asyncio.sleep(0.1)
            now = time.monotonic()
            busy = self._busy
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
            elif (self._owed and not busy and self._filled < len(FILL_AFTER_S)
                  and now - self._quiet_since > FILL_AFTER_S[self._filled]):
                # Not said and not used up either while they are talking.
                if self._turns.can_speak and not self._turns.hearing and not self._turns.onset:
                    self._fill(FILLERS[self._filled])
                    self._filled += 1
            elif now - self._active_at > IDLE_S and not busy:
                self.say("I'm not done with that yet. I'll write you the answer and hang up now."
                         if self._turns.waiting else "I'll hang up now. Call me again any time.")
                self.end_soon()
