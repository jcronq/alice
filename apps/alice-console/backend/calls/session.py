"""One call, from the first ring to the last bit cleaned up."""
from __future__ import annotations

import asyncio
import contextlib
import functools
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

from .. import kept_audio, listening, stream_stt, vad, voice
from ..playing.library import Library
from ..playing.player import Player
from .answer import Answer, Speech, Words, as_written, heard, sentences, words
from .audio import DUCK_GAIN, FRAMES, RATE, STT_RATE, CallAudio, to_stt, wav_to_call, without_lead
from .delay import Clock, Echo, Way, voice_end
from .duo import Duo, Line
from .ear import Ear, without_hers
from .journal import Talk
from .keep import Keep
from .kept import Kept
from .live import Draft
from .names import her_name
from .phrases import CHECKS, ELSEWHERE, FILLERS, THERE, Phrases, is_goodbye, is_hello
from .private import NEUTRAL, SAID, Texts, said, somebody_else, surely_not
from .turns import Turns, now_ms
from .quick import model as quick_model
from .voices import Voices

log = logging.getLogger("alice-console.calls")

ANSWER_TIMEOUT_S = 75.0      # signal-cli gives up ringing after 60
# relay: through Signal's servers. direct_first: straight if possible. direct: never through a server.
PATHS = ("relay", "direct_first", "direct")
PATH_CHECK_S = 2.0           # signal-call-tunnel says how the sound may go, or is too old to know
CONNECT_S = 8.0              # they called and we accepted: the line is up within a second, or not at all
GREET_AFTER_S = 0.2          # their phone needs a moment too, and would swallow the first word
HELLO_PAUSE_S = 0.4          # she has called: so long after their "Hello?" she says why
HELLO_WAIT_S = 2.5           # …they say nothing: so long after they picked up she asks whether they are there, and after that says why
# No answer this long after their turn, or since she last said a part of one: say something short. The two
# first are for a slow answer, the rest for a tool that takes minutes; then it stays quiet, in case nothing comes.
FILL_AFTER_S = (3.5, 9.0, 29.0, 69.0, 129.0, 189.0)
ONSET_HOLD_S = 1.5           # an answer waits this long at most for a sound that may be the caller
IDLE_S = 300.0               # nobody has said anything for this long: hang up
WARN_S = 120.0               # this long before a call has lasted as long as it may, she says so
END_GRACE_S = 1.0            # Alice hangs up: let the goodbye she just wrote arrive and be said
END_MAX_S = 30.0             # …but not for longer than this
TAIL_S = 0.05                # how often the chat log is looked at
WORDS_PAUSE_S = 0.6          # …and where some voice is always there (a TV): no new word for so long
BRIEF_S = 1.0                # so little speech, and nobody can tell whose voice it is
BIG_WAIT_MS = 800            # every turn of the big one's is work she begins: so long a pause at least
PREROLL_S = 1.0
FILE_BACK_S = 0.6            # a file that has just been stopped: so long it may still come back from their phone
LATE_S = 0.1                 # what they say has waited longer than this for this process: worth noting
AHEAD_S = 4.0                # so much of an answer is made into sound before it is needed
STT_FAILURES = 3
# What Signal says when it couldn't connect the two, as opposed to somebody hanging up.
NO_LINE = frozenset({"no_line", "signal:connectionfailure", "signal:timeout", "signal:signalingfailure",
                     "signal:internalfailure", "signal:tunnel_exit", "signal:tunnel_error",
                     "signal:tunnel_spawn_error"})
LATELY_S = 15.0              # how often the last messages are looked at
NOTED_S = 0.5                # what was cut off should be in the chat before their next words
SOUND_S = 0.15               # they have hung up: sound that was still on its way
LAST_WORDS_S = 3.0           # …their last words are written down; if it takes longer, what was heard so far has to do
LAST_POST_S = 2.0            # …and are in the chat. Later than that it goes on by itself, and the next call can come
AGAIN_S = (1.0, 3.0, 10.0)   # …if the status page is just being restarted
BROKE_OFF = "Sorry, I lost my thread there. Could you say that again?"
# Said while she hangs up, these don't keep her on the line.
_BYE = re.compile(r"(?:(?:ok|okay|alright|all right|thanks|thank you|bye|bye bye|goodbye|good night|good bye|see you|"
                  r"see ya|later|talk to you|talk soon|soon|tomorrow|you too|cheers|alice|yeah|yes|great|perfect)\W*)+", re.I)
_SOCKET_NAME = re.compile(r"call-\d{1,20}\.sock")
_SHM = "/dev/shm" if os.access("/dev/shm", os.W_OK) else None   # a clip is never written to disk


@dataclass(frozen=True)
class Caller:
    id: str
    name: str
    thread: str | None                 # their console chat; None = the owner's
    signal: tuple[str, ...]            # numbers and account ids
    path: str = "relay"                # how the sound may go: PATHS
    private: bool = False              # may a text of theirs make a call private?
    audio: bool = False                # may files be played to them? (backend/playing)


@dataclass(frozen=True)
class Deps:
    """What a call needs from the console."""

    #: text, thread, client_id, context → put a voice message in the chat (raises if
    #: it can't). Context: what she has to know of an answer that was cut off, and
    #: ``who``: whose voice it is (calls/voices.py)
    post: Callable[[str, "str | None", str, dict[str, Any]], Awaitable[None]]
    #: thread → the chat log Alice's answers land in
    chat_log: Callable[["str | None"], Path]
    #: does the server that ``post`` talks to know what a call is? One that
    #: doesn't would answer with private notes, on what may be a loudspeaker
    server_ready: Callable[[], Awaitable[bool]]
    #: an answer for the browser's conversation mode begins: thread, message, id of the answer
    live: Callable[["str | None", str, str], "Draft | None"] = lambda _thread, _at, _id: None
    #: the quick one (calls/duo.py): model, instructions, the call so far → her words
    quick: Callable[[str, str, list[dict[str, str]]], AsyncIterator[str]] = quick_model
    #: does that server know what to tell the big one about her?
    quick_ready: Callable[[], Awaitable[bool]] | None = None
    #: for a private call: what the two said last, and what she is working on (calls/tail.py)
    lately: "Callable[[Caller, float], Awaitable[tuple[str, str]]] | None" = None
    #: the public soul page
    about_her: Callable[[], str] = lambda: ""
    #: …and somebody's own, for when they are alone with her
    about_us: Callable[[str], str] = lambda _person: ""
    #: what is said in private, word for word (calls/kept.py), and under whose name: thread → person
    kept: Kept = field(default_factory=lambda: Kept(None))
    whose: Callable[["str | None"], str] = lambda thread: thread or "owner"
    #: the pages of the console that can be read to them (playing/pages.py)
    pages: "Callable[[Caller], Any]" = lambda _who: None
    #: their chat looks different now: thread
    changed: Callable[["str | None"], None] = lambda _thread: None


def only_theirs(real: "dict[str, Any] | None") -> dict[str, Any]:
    """The private words of a message, without hers. Empty if none of theirs were."""
    if not real or not real.get("theirs"):
        return {}
    out = {k: v for k, v in real.items() if k not in ("said", "heard", "lines", "audio", "heard_private")}
    if "heard" in real:
        out["heard"] = SAID if real["heard"] and real.get("heard_private") else real["heard"]
    if "lines" in real:
        out["lines"] = [line if line.get("by") == "them" else {k: SAID if k in ("text", "heard") and v else v for k, v in line.items()}
                        for line in real["lines"]]
        out["said"] = SAID if real.get("said") else ""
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
                 tell: Callable[..., bool] = lambda **_d: False, quick: str = "",
                 texts: Texts | None = None, library: Library | None = None) -> None:
        self.who, self.call_id = who, call_id
        self._max_s = max_s
        self._warned = False
        self.outgoing = call_id is None        # she has begun it. Whoever answers says hello first (_first_words)
        self._deps, self._folder, self._signal = deps, folder, signal
        self._opening = opening
        self._answer_s = answer_s
        self._phrases = phrases or Phrases()
        self._tell = tell              # a word to Alice's daemon
        self._talk = Talk(folder, who.id, tell, opening=opening)      # for the minutes
        self.words = deps.kept.call(deps.whose(who.thread), self._talk.id)
        self._t0 = time.monotonic()
        self._call_began = time.time()
        self._connected: asyncio.Future = asyncio.get_running_loop().create_future()
        self._over = asyncio.Event()
        self.reason = ""
        self._accepted = False
        self._path_allowed: asyncio.Future = asyncio.get_running_loop().create_future()
        self.ring_back = False         # she calls because their own call didn't connect
        self.page = ""                 # she calls to read this to them
        self.instead: Call | None = None       # they called while their phone was to ring, and that call was taken
        self._socket: Path | None = None
        self._turns: Turns | None = None
        self._audio: CallAudio | None = None
        self._tasks: set[asyncio.Task] = set()
        # These go on when the call is over (_last_words):
        self._finals: set[asyncio.Task] = set()  # words being written down
        self._out: set[asyncio.Task] = set()     # messages on their way
        self._ears: set[asyncio.Task] = set()    # listening, and reading the chat
        self._cut_off = False          # they were in the middle of a sentence
        self._posting = asyncio.Lock()
        self._posted_at = 0.0
        # hearing
        self._ring: deque[np.ndarray] = deque()
        self._stream: stream_stt.StreamSession | None = None
        self._stt_failures = 0
        self._pausing = False          # their voice has stopped, and hasn't come back since
        self._early: tuple[list[Any], asyncio.Task] | None = None      # the words then, and their final transcript
        self._heard_text = ("", "")    # stream, what was heard in it so far
        self._voices = Voices(who.id, who.name)
        mine = who.thread is None              # the owner's own
        self._keep = Keep(kept_audio.owner(who.id) if mine else who.id, own=mine,
                          call=self.words.id, whose=self.words.person)      # their sound, for good: off by default
        self._ear: Ear | None = None
        self._likely: dict[str, str] = {}      # whose voice it probably is
        self._echoed = False           # what was heard last was her own voice
        # speaking
        self._to_make: asyncio.Queue[Speech] = asyncio.Queue()
        self._speech: deque[Speech] = deque()    # what she still has to say, in order
        self._first: Speech | None = None        # why she calls, until they have said hello
        self._there: tuple[float, Speech] | None = None      # …when she asked whether they are there
        self._hello_said = ""                    # her greeting, once it was heard, until she has answered something
        self._over_hello: set[str] = set()       # streams that began while she said it
        self._now: Speech | None = None          # what she is saying
        self._ahead: dict[str, asyncio.Task] = {}    # sentences she may say: their sound
        self._saying = ""              # …and what she said just before
        self._asked = False            # …and whether that was a question
        self._answers: dict[int, Answer] = {}    # turn → her answer, as she writes it
        self._written: dict[int, tuple[str, str]] = {}    # turn → something she also put in the chat (id, text)
        self._gen = 0                  # goes up when she is interrupted
        self._speaking = False
        self._held = False             # …but silent, until it is clear whether they said something
        self._interrupt = voice.interrupt()
        self._wait_ms = voice.call_wait_ms() if quick else max(voice.call_wait_ms(), BIG_WAIT_MS)
        self._wake = asyncio.Event()
        self._end_at: float | None = None
        self._end_for_good = False     # …whatever they say
        # the chat
        self._turn_of: dict[str, int] = {}      # client id of what was said here → turn
        self._ours: dict[str, int] = {}         # the time of its row in the chat → turn
        self._others: set[str] = set()          # the times of messages from elsewhere
        self.said: set[str] = set()             # ids of the answers that were read out
        self._owed: set[int] = set()            # turns she is still busy with
        self._words: dict[int, str] = {}        # turn → what was said, while nothing of an answer was heard
        self._cut: set[str] = set()             # the times of messages she has stopped thinking about
        self._said_by: dict[int, dict[str, str]] = {}     # turn → whose voice, as posted
        self._stopped: set[int] = set()         # their turns, until those words have gone out again
        self._over_her = False                  # they are speaking, and she has stopped for it
        self._quiet_since = 0.0        # the line has been quiet since (their turn, or an answer, ended)
        self._filled = 0               # fillers said since then
        self._active_at = time.monotonic()
        # times (ms), never words
        self._clock, self._way = Clock(), Way()
        self._late = 0.0               # what they said has waited for this process, at most (s)
        self._samples = 0              # so many have come in
        self._echo = Echo()            # is it only the book that comes back?
        self._stream_from = 0          # …and this one was the first of the stream
        self._file_until = 0           # …and up to this one a file may be heard in them
        self._waiting_since = 0.0      # the end of the first turn of theirs that got no answer yet
        self._heard_until = 0.0        # the caller's voice
        self._cut_at = 0.0             # their turn was over
        self._times: dict[int, dict[str, float]] = {}
        self.metrics: list[dict[str, int]] = []
        # Private mode (private.py). It begins only in go_private().
        self.private = False
        self.period = 0                # counts the times it was on: what belongs to another one is void
        self._was_private = False      # …it has ended, and Alice's turns don't know yet
        self._texts = texts or Texts()
        self._words_said = False       # they have said something that wasn't just a hello
        self._greeted = 0              # so many people they have greeted, and not said goodbye to
        self._last_look = ""
        self._real: dict[int, dict[str, Any]] = {}      # turn → what was private about it, for her alone
        self._unwritten: set[int] = set()      # turns of theirs that were said in private
        self._begun_private = False            # what they are saying, or have just said, was begun in private
        self._heard_some = False               # …and part of it is written down already
        self._ended_private = False            # …and so are the last words
        #: Books, music and other files, if that is on for them.
        self.player = Player(self, library if who.audio else None, deps.pages(who) if who.audio else None)
        #: Answers at once, while Alice herself thinks (``quick``: with which model).
        self.duo: Duo | None = Duo(self, quick) if quick else None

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
        elif what == "stats":
            self._way.news(path)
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

    def end_soon(self, *, for_good: bool = False) -> None:
        """Alice hangs up, once she has said what she still has to say. If they
        say more before that, she stays, unless it is ``for_good``."""
        self._end_at = time.monotonic() + END_GRACE_S
        self._end_for_good |= for_good

    # ── life of a call ──

    async def run(self) -> None:
        try:
            await self._start_turns()
            self._spawn(self._prepare())
            # Ready by the time they can hear it.
            self._first_words()
            if self.outgoing:
                self._spawn(self._check_path())
            else:
                self._keep.announce(self.say)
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
            if self._first is not None and not self.outgoing:      # after her own hello she waits once, and doesn't ask
                self._there = self._began_at, self._speech[0]
            if self._texts.use(self.who.id):
                self.go_private()
            if self.private and self._opening:
                self.words.put(f"opening-{self._talk.id}", self._opening, "alice")
            self._talk.begin(opening=SAID if self.private and self._opening else None)
            self._audio = await CallAudio.connect(self._audio_path(self._connected.result()))
            self._listening = self._spawn(self._listen(), self._ears)
            self._spawn(self._read_chat(), self._ears)
            for part in (self._speak(), self._mind(), self.player.begin()):
                self._spawn(part)
            if self.duo is not None:
                self.duo.start()
                self._spawn(self._remember())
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

    def _first_words(self) -> None:
        """Whoever answers says hello first. If they have begun it, that is she. If she has, she
        waits for theirs, and then says why (:meth:`_open`)."""
        if self.outgoing:
            self._first = self._make(Speech(self._opening or self._phrases.hello(self.who.id), "answer"))
        else:
            self.say(self._phrases.hello(self.who.id), "greeting")
            if self._opening:                  # she was calling them just then: that comes after their hello
                self._first = self._make(Speech(self._opening, "answer"))

    @property
    def opening(self) -> str:
        return self._opening

    async def _start_turns(self) -> None:
        self._turns = await Turns.start(self._interrupt, self._wait_ms, self._listening_sounds())

    def _listening_sounds(self) -> "dict[str, Any] | None":
        """Her "mm-hm" while they talk, for whom it is switched on."""
        me = self._voices.owner()
        sounds = listening.sounds_for(me)
        return {"people": [me], "sounds": sounds} if sounds else None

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
        self._talk.over(self.reason)
        self.player.close()                    # before the line is
        self._ended_private = self._said_in_private
        self.private = False
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self.forget_ahead()
        if self.duo is not None:
            self.duo.stop()
        hung_up = asyncio.create_task(self._hang_up()) if hang_up and self.call_id is not None else None
        try:
            await self._last_words()
        except Exception as e:  # noqa: BLE001 — the turn driver has died, say
            log.warning("calls: their last words are lost: %s", type(e).__name__)
        for a in self._answers.values():
            a.settle("over")                   # what they didn't hear they can read
        self._keep.close()
        if self.duo is not None:
            self._spawn(self.duo.finish(), self._out)
        if self._stopped and self._words:      # they began to say more, and then the call was over
            turn, text = self._words.popitem()
            self._spawn(self._send(text, turn, self._unanswered(), self._said_by.get(turn, {})), self._out)
        if self._out:
            await asyncio.wait(self._out, timeout=LAST_POST_S)
        for t in self._ears | self._finals:
            t.cancel()
        if self._stream is not None:
            self._stream.closed = True
        self._stream = self._early = self._ear = None      # and with them the sound
        for x in (self._audio, self._turns):
            if x is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(x.close(), 3)
        if hung_up is not None:
            await hung_up
        if self._socket is not None:
            self._socket.unlink(missing_ok=True)
        self._voices.forget()
        self._ring.clear()
        self._speech.clear()
        for turn in list(self._times):
            self._log_times(turn, "unanswered")
        if self._audio is not None:
            echo = {"echo_ms": e} if (e := self._way.echo_ms) is not None else {}
            log.info("calls: way %s", json.dumps({**echo, **self._way.stats}))
        if self._out:                          # the minutes wait for the last words
            self._spawn(self._close_late())
        else:
            self._talk.close()
        log.info("calls: call with %s is over (%s)", self.who.id, self.reason)

    async def _close_late(self) -> None:
        await asyncio.wait(set(self._out))
        self._talk.close()

    async def _hang_up(self) -> None:
        try:
            await self._signal.request("hangupCall", callId=self.call_id)
        except Exception as e:  # noqa: BLE001 — usually it is over already
            log.info("calls: hanging up: %s", e)

    async def _last_words(self) -> None:
        """Hanging up ends their sentence, like a pause. What has been heard of it is
        written down to the end and goes out, after what was on its way already."""
        if self._turns is None or self._audio is None:
            return
        await asyncio.wait({self._listening}, timeout=SOUND_S)
        self._listening.cancel()
        await asyncio.wait({self._listening})
        self._cut_off = self._ear is not None and self._ear.talking
        fx = await self._turns.ask("hang_up")
        missed, self._turns.missed = self._turns.missed, []
        await self._do(missed + fx)
        if self._finals:
            await asyncio.wait(set(self._finals), timeout=LAST_WORDS_S)
        if self._finals:
            log.warning("calls: their last words take too long to write down; what was heard so far goes out")
            self._cut_off = True
            await self._do(await self._turns.ask("hang_up", now=True))
        if self._out:
            await asyncio.wait(set(self._out), timeout=LAST_POST_S)
        # An older message can only be taken back when its row has been seen.
        until = time.monotonic() + NOTED_S
        while set(self._turn_of.values()) - set(self._ours.values()) and time.monotonic() < until:
            await asyncio.sleep(TAIL_S)

    async def _said_last(self, text: str, turn: int, tokens: list[Any], open_: bool) -> None:
        """They said this and hung up."""
        who, cut = self._voices.who(tokens, text, turn), self._cut_off or open_
        if self._said_in_private:
            self._unwritten.add(turn)
        bye = is_goodbye(text, asked=self._asked)
        if self._first is not None and is_hello(text, self.who.name):
            self._spawn(self._note_hello(text, who, private=turn in self._unwritten), self._out)
        elif self.duo is not None:
            self.duo.last(text, turn, who, bye=bye, cut=cut)
        elif bye:
            self._spawn(self._note_hello(text, who, private=turn in self._unwritten), self._out)
        else:
            self._spawn(self._send(text, turn, {**self._overtake(), **({"cut_off": True} if cut else {})}, who), self._out)
        await asyncio.sleep(0)                 # it is under way before the next one comes

    def _audio_path(self, device: str | None) -> Path:
        """The call's audio socket. The container calls the shared folder
        something else, so only the name counts, and only a proper one."""
        name = Path(str(device or "").removeprefix("unix:")).name
        if not str(device or "").startswith("unix:") or not _SOCKET_NAME.fullmatch(name):
            raise RuntimeError("the call has no audio socket (is it our signal-call-tunnel?)")
        self._socket = self._folder / name
        return self._socket

    def _spawn(self, coro: Any, among: "set[asyncio.Task] | None" = None) -> asyncio.Task:
        async def guarded() -> None:
            try:
                await coro
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.warning("calls: %s: %s", type(e).__name__, e)
                self.over(f"error:{type(e).__name__}")

        among = self._tasks if among is None else among
        t = asyncio.create_task(guarded())
        among.add(t)
        t.add_done_callback(among.discard)
        return t

    # ── is he alone? ──

    def go_private(self) -> str:
        """The call begins, or they are alone again. Returns why it can't be."""
        if self.ended or not self.who.private:
            return "not_allowed"
        self._greeted = 0
        if not self.private:
            self.private, self.period = True, self.period + 1
            if self.duo is not None:
                self.duo.go_private()
            log.info("calls: private mode is on")
        return ""

    async def _remember(self) -> None:
        """Have the last messages ready for the quick one, also those that come during the call.
        In a careful time she isn't shown them (:meth:`.duo.Duo._to`)."""
        while self._deps.lately is not None and self.who.private:
            try:
                self.duo.tail, self.duo.jobs = await self._deps.lately(self.who, self._call_began)
            except Exception as e:  # noqa: BLE001 — then she asks the big one
                log.warning("calls: the last messages can't be read: %s", type(e).__name__)
            await asyncio.sleep(LATELY_S)

    def careful(self, why: str, *, silent: bool = False) -> None:
        """Private mode ends, now. What was private is neither said any more nor known to
        the quick one. If they are waiting for something that doesn't come any more, she says
        that she has lost her thread, unless it is to be ``silent``."""
        if not self.private:
            return
        self.private, self._was_private = False, True
        self._begun_private |= bool(self._stream is not None or self._finals or self._turns is not None and self._turns.hearing)
        log.info("calls: private mode is off (%s)", why)
        broken_off = [a for a in self._answers.values() if a.private and not a.settled and not a.said]
        if any(self._now in a.parts for a in broken_off):
            self._hush()
        for a in broken_off:
            self._settle(a, "cut")
            if self.duo is None or a.turn in self.duo.plain:
                self._stop(a.turn)             # what she still writes is for nobody
            self._owed.discard(a.turn)
        waiting = self.duo is not None and self.duo.careful()
        self.forget_ahead()
        self._tell(op="careful")
        self.player.forget()
        if (waiting or broken_off) and not silent:
            self._say_and_know(NEUTRAL)

    def _who_is_there(self, text: str, who: "dict[str, str] | None" = None) -> None:
        """What they say about it (:func:`.private.said`). ``who``: whose voice, once the sentence is
        over. Before that it can only end: she breaks off in the middle of a word."""
        if not self.who.private:
            return
        what = said(text, first=who is None or not self._words_said)      # "Hi" may become "Hi Alice"
        if who is None:                        # a last word may still change, a second look decides
            again, self._last_look = text == self._last_look, text
            if (not self.private or what not in ("off", "greets")
                    or not (again or said(text.rpartition(" ")[0], first=True) == what)):
                return
        if what == "greets":
            if who is not None:
                self._greeted += 1
            self.careful("they greet somebody", silent=True)
        elif what == "off":
            self._greeted = 0
            self.careful("they said so")
        elif not self.private and who is not None and not surely_not(who.get("speaker"), self._voices.owner()):
            if what == "bye" and self._greeted:
                self._greeted -= 1
                if not self._greeted:
                    self.go_private()
            elif what == "on":
                self.go_private()

    @property
    def _said_in_private(self) -> bool:
        """Is what they are saying now, or have just said, private? Also the sentence that ends it:
        nobody knows where in it the private part was over."""
        return self.private or self._ended_private or self._begun_private

    def for_her(self, turn: int, private: bool) -> dict[str, Any]:
        """What Alice's daemon is told when her turn begins: is it private, or was it a
        moment ago, and the words that aren't in the message. Of a private time that is over
        only theirs (``theirs``): she has to know what was asked."""
        real, was = self._real.get(turn), self._was_private
        if private:
            return {"private": True, "real": real or {}}
        self._was_private = False
        return {**({"was_private": True} if was else {}), **({"theirs": t} if (t := only_theirs(real)) else {})}

    def unwritten(self, a: Answer) -> bool:
        """Is that an answer to what was said in private, or one that was?"""
        return a.private or a.turn in self._unwritten

    def may_be_private(self, turn: int) -> bool:
        """May her turn on what was said then be private?"""
        return self.private

    # ── hearing ──

    async def _listen(self) -> None:
        detector = vad.vad()
        if detector is not None:
            self._ear = Ear(await asyncio.to_thread(detector.stream), sure=self._interrupt == "voice")
        ear, talking = self._ear, False
        parts: list[np.ndarray] = []
        async for part in self._audio.frames():
            parts.append(part)
            due = self._clock.due(len(part))
            self._late = max(self._late, self._clock.late)
            if self._way.hear(part, self._audio.saying(due, len(part))):
                self._way.learn()
            self._samples += len(part)
            if self._audio.rolling:            # what of it comes back is heard a little later than it is played
                self._file_until = self._samples + int((FILE_BACK_S + self._clock.late) * RATE)
            hers = self._speaking and not self._held or self._audio.rolling
            if self._audio.rolling:
                self._echo.hear(part, self.player.just_played(len(part), self._clock.late))
            else:
                self._echo.forget()
            if ear is not None:
                ear.careful = self._audio.rolling
            began = ear is not None and ear.hear(part, self._audio.level)
            if ear is not None and self.player.playing and ear.lasting and self._echo.is_all is not True:
                self.player.he_speaks("voice", **ear.sound)
            if ear is not None and talking and not ear.talking and self._audio.rolling:
                log.info("playing: goes on over a sound %s", json.dumps(ear.sound))
            talking = ear is not None and ear.talking
            if ear is not None and self._stream is not None:
                self._pause(self._stream, ear.paused)
            if len(parts) < FRAMES and not began:
                continue
            frame, parts = np.concatenate(parts), []
            voice.mark_activity()              # deploys wait for a quiet moment
            self._ring.append(frame)
            while sum(map(len, self._ring)) - len(self._ring[0]) > PREROLL_S * RATE:
                self._ring.popleft()
            if self._stream is not None:
                self._feed(frame)
            await self._do(await self._turns.pcm(
                frame.tobytes(), RATE, hers, self._answering,
                began if ear is not None and hers else began or None,
                talking, self._interrupt != "voice"))
        await asyncio.sleep(0.3)               # Signal says why at about the same time
        self.over("audio_closed")

    def _pause(self, s: stream_stt.StreamSession, now: bool) -> None:
        """Once they stop, hear it through; when their turn is over nothing is
        left to do. If they go on, that was for nothing."""
        if now and not self._pausing:
            s.settle = True
            self._look(s)
        elif not now:
            self._early = None
        self._pausing = now

    def _feed(self, x: np.ndarray) -> None:
        self._stream.add(to_stt(x).tobytes())
        self._look(self._stream)

    def _look(self, s: stream_stt.StreamSession) -> None:
        # Just before a pause is known, no pass is begun: the one that then matters would have to wait.
        if s.due() and (s.settle or self._ear is None or not self._ear.pausing):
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
                self.end_soon(for_good=True)
            return
        finally:
            s.busy = False
        if not s.closed and not await self._hello(s, out):
            # A short last word ("…about it.") is heard once and then left out,
            # because so little sound isn't worth another pass. Without it the
            # sentence seems to trail off, and she would wait longer.
            sid, before = self._heard_text
            if sid == s.id and out["text"] and not out["model_s"] and before.startswith(out["text"]):
                out["text"] = before
            self._heard_text = (s.id, out["text"])
            if self._speaking and not self._held and out["words"]:
                self._echoed = self._without(out, self._saying)
            elif self._audio is not None and self._audio.rolling and out["words"] and (echo := self._echo.is_all) is not False:
                out |= {"words": [], "text": "", "stable": 0}      # the book's own words, or it is too soon to know
                if echo and self._ear is not None:
                    self._ear.was_hers()       # it learns how loud that comes back
            out["text"] = her_name(out["text"])
            self._who_is_there(out["text"])
            new = s.words and (self._early is None or self._early[0] != s.words)
            if out["settled"] and new and s is self._stream:
                self._early = (list(s.words), asyncio.create_task(self._through(s)))
            elif new and s.n / STT_RATE - s.words[-1][2] > WORDS_PAUSE_S:
                s.settle = True
            if s.words:
                self._likely = self._voices.guess(brief=s.words[-1][2] - s.words[0][1] < BRIEF_S)
            await self._do(await self._turns.ask("partial", id=s.id, msg=out))
        self._look(s)

    @staticmethod
    def _without(out: dict[str, Any], hers: str) -> bool:
        """Take out of what was heard what only came back of ``hers``. Was there anything?"""
        his = without_hers(out["words"], hers)
        if len(his) == len(out["words"]):
            return False
        out |= {"words": his, "text": " ".join(w for w, *_ in his), "stable": min(out["stable"], len(his))}
        return True

    async def _final(self, s: stream_stt.StreamSession, early: "asyncio.Task | None") -> None:
        res = await (early or self._transcribe(s))
        if res is None and self.ended:         # better than nothing
            res, self._cut_off = {"text": self._heard_text[1] if self._heard_text[0] == s.id else ""}, True
        elif res is None:
            self.say("Sorry, I didn't catch that.")
        self._heard_some |= bool(res and res.get("text"))
        if res is not None and s.keep and not self._voices.teaches(s.id):
            self._keep_sound(s.id, s.audio(), res, s.file_until, self._said_in_private)
        await self._do(await self._turns.ask("final", id=s.id, res=res))

    def _keep_sound(self, _sentence: str, sound: np.ndarray, res: dict[str, Any], file_until: int,
                    private: bool) -> None:
        self._keep.sentence(sound, res, self._voices.enrolled(), file_until, private)

    def _keep_hers(self, sp: Speech, sound: np.ndarray) -> None:
        self._keep.hers(sp, sound, private=self._said_in_private, skip=self._voices.learning)

    async def _through(self, s: stream_stt.StreamSession) -> "dict[str, Any] | None":
        """The final transcript, made in a pause. The quick one has begun on what the
        last pass heard, and goes on if it reads the same."""
        res = await self._transcribe(s)
        if (self.duo is not None and not self.ended and res and res.get("text") and not res.get("noise") and s is self._stream
                and self._early is not None and self._early[1] is asyncio.current_task()):
            self._likely = self._voices.likely((res.get("speaker") or {}).get("speaker"), res["text"])
            await self._do(await self._turns.ask("heard", id=s.id, text=res["text"]))
        return res

    async def _transcribe(self, s: stream_stt.StreamSession) -> "dict[str, Any] | None":
        path, so_far = None, s.n
        try:
            with tempfile.NamedTemporaryFile(suffix=".wav", dir=_SHM, delete=False) as tmp:
                path = Path(tmp.name)
                tmp.write(voice.wav_bytes(s.audio(), STT_RATE))
            res = await self._recognise(path, s.id, so_far)
            # Lines by speaker stay as they were written: only then do they count as the recogniser's.
            if res.get("text") and (res.get("speaker") or {}).get("speaker") != "multiple":
                res["text"] = her_name(res["text"])
            return res
        except Exception as e:  # noqa: BLE001
            log.warning("calls: transcription failed: %s", type(e).__name__)
            return None
        finally:                               # also if it was broken off
            if path is not None:
                for x in (path, path.with_name(f"{path.stem}-speech.wav")):
                    x.unlink(missing_ok=True)

    async def _recognise(self, path: Path, sentence: str, heard: int) -> dict[str, Any]:
        """The words, and whose voice it is. The same sentence may come again, longer."""
        judge = functools.partial(self._voices.judge, sentence=sentence, heard=heard)
        return await voice.transcribe_file(path, ".wav", path.stat().st_size, '{"mode": "call"}', judge)

    async def _do(self, effects: list[dict[str, Any]]) -> None:
        """Carry out what the turn machine decided."""
        for e in effects:
            do = e["do"]
            if do == "stream_start":
                if self.private:
                    self._begun_private = True
                elif not self._heard_some and not self._finals:
                    self._begun_private = False
                x = np.concatenate(self._ring)[-e["samples"]:]
                self._stream = stream_stt.StreamSession(e["id"], voice.engines()[0], vad.vad())
                self._stream.keep = self._keep.from_here()
                self._stream_from = self._samples - len(x)
                if self._now is not None and self._now.kind == "greeting":
                    self._over_hello.add(e["id"])
                # The first word stops her, or is their hello.
                self._stream.eager = (self._speaking or self.player.playing or bool(self._owed) or self._answering
                                      or self._first is not None)
                self._feed(x)
            elif do in ("stream_final", "stream_cancel"):
                s, self._stream = self._stream, None
                early, self._early, self._pausing = self._early, None, False
                if s is not None:
                    s.closed = True
                    s.file_until = max(0, self._file_until - self._stream_from) * STT_RATE // RATE
                    if do == "stream_final":
                        self._active_at = time.monotonic()
                        self._cut_at = now_ms()
                        end = voice_end(s.audio(), s.words[-1][2]) if s.words else s.n / STT_RATE
                        self._heard_until = now_ms() - (self._clock.late + s.n / STT_RATE - end) * 1000
                        # Has nothing been heard since? Else it is done again.
                        self._spawn(self._final(s, early[1] if early and early[0] == s.words else None), self._finals)
            elif do == "speech":                   # somebody speaks, to her or to anybody
                self.player.voices += 1
                self.player.he_speaks("words", bool(e.get("stop")), **(self._ear.sound if self._ear is not None else {}))
            elif do == "ahead":
                if self.player.on and not somebody_else(self._likely.get("speaker"), self._voices.owner()) and self.player.ahead(e["text"]):
                    continue                   # "pause": done, and she has said so
                if self.duo is not None and self._first is None:     # else she says first why she calls
                    self.duo.ahead(e["text"], self._likely)
            elif do == "send" and self._own_hello(e):
                await self._turns.ask("unsaid", turn=e["turn"])
            elif self.ended and do in ("send", "check"):       # nobody is there to be told that she hears them
                if do == "send":
                    await self._said_last(e["text"], e["turn"], e.get("tokens") or [], bool(e.get("open")))
            elif do == "send" and e.get("agrees") and self.player.lets_pass(self._asked):
                self._begun_private = self._heard_some = self._over_her = False
                await self._turns.ask("unsaid", turn=e["turn"])
            elif do == "send":
                if self._said_in_private:      # before it is known what they say about it
                    self._unwritten.add(e["turn"])
                self._begun_private = self._heard_some = False
                self._over_her = False
                self._too_late_for_hello()
                self.player.they_said(e["turn"])
                if self._end_at is not None and _BYE.fullmatch(e["text"].strip()):
                    self._active_at = time.monotonic()     # and she hangs up
                elif self._first is not None and is_hello(e["text"], self.who.name):
                    await self._begin(e["text"], private=e["turn"] in self._unwritten)
                else:
                    who = self._voices.who(e.get("tokens") or [], e["text"], e["turn"])
                    if await self._to_the_player(e["text"], e["turn"], who):
                        continue
                    if self._turns.sounds:         # they are for one person only
                        await self._turns.ask("who", speaker=who.get("speaker", "short"))
                    self._who_is_there(e["text"], who)
                    self._words_said = True
                    if self.duo is not None:
                        self.duo.take(e["text"], e["turn"], who)
                    else:
                        self._spawn(self._send(e["text"], e["turn"], self._overtake(), who), self._out)
                    if self._first is not None:    # why she calls, and then the answer
                        self._open(asked=True)
            elif do == "check":                    # "can you hear me?"
                self._over_her = False
                self._too_late_for_hello()
                if self._first is not None:
                    await self._begin(self._heard_text[1])
                elif not self._answering:          # else they can hear her
                    self._quiet_since, self._filled = time.monotonic(), max(self._filled, 1)
                    self._fill(CHECKS)
            elif do == "cut":                      # they speak while she thinks or answers
                self._over_her = True
                if self._stream is not None:
                    self._stream.eager = False
                quick = self.duo.turns if self.duo is not None else set()
                for turn in self._owed & self._words.keys() - quick:     # nothing heard yet: she needn't go on
                    self._stop(turn)
            elif do == "sound":
                self._spawn(self._aside(e["id"]))
            elif do == "sound_stop":
                self._audio.aside_over()
            elif do == "go_on":                    # it was nothing
                self._over_her = False
                self._go_on()
            elif do == "stop_tts" and e.get("why") != "floor":
                if self._speaking:
                    log.info("calls: she stops for words %s", json.dumps(self._ear.sound if self._ear is not None else {}))
                self._hush()
            elif do == "duck" and e["silent"]:
                if self._speaking:
                    self._held = True
                    self._audio.stop()
            elif do == "duck":
                self._audio.gain = DUCK_GAIN
            elif do == "unduck":
                self._held = False
                self._audio.gain = 1.0
                if self._echoed and self._ear is not None:
                    self._ear.was_hers()
        self._wake.set()

    async def _to_the_player(self, text: str, turn: int, who: dict[str, str]) -> bool:
        """Was that only "go on" or "pause"? Then it is done, and nobody has to answer it."""
        wish = self.player.understand(text, self._saying, self._being_heard)
        if wish is None or somebody_else(who.get("speaker"), self._voices.owner()):
            return False
        if wish.more and self.duo is None:     # she answers that herself
            return False
        if self._answering:                    # "yes, yes, go on with the book"; what was promised still comes
            promised = self._owed & (self.duo.owed.keys() if self.duo is not None else set())
            self._owed -= promised
            self._overtake()
            self._owed |= promised
        if wish.more:                          # "keep. next": what they think of it is for the big one
            self.duo.pass_on(text, turn, who, self.player.news_and_next())
        else:
            hidden = turn in self._unwritten
            if self.duo is not None:
                self.duo.lines.append(Line("them", text, turn, who, posted=True, hidden=hidden))      # both of her have to know
            self._spawn(self._note_hello(text, who, private=hidden))
        await self._turns.ask("unsaid", turn=turn)
        self.player.obey(wish)
        return True

    async def _aside(self, sound: str) -> None:
        pcm = await asyncio.to_thread(lambda: wav_to_call((listening.FOLDER / f"{sound}.wav").read_bytes()))
        if not self._audio.rolling:
            await self._audio.aside(pcm)

    # ── they have begun, and she says hello ──

    def _too_late_for_hello(self) -> None:
        """They were quicker."""
        for sp in self._speech:
            sp.dropped |= sp.kind == "greeting" and not sp.begun

    def _own_hello(self, e: dict[str, Any]) -> bool:
        """Is that only her greeting, come back from their loudspeaker? It is the first sound there is,
        and an echo canceller has yet to learn."""
        return (bool(self._over_hello.intersection(e.get("ids") or ()))
                and not without_hers([[w] for w in e["text"].split()], self._hello_said))

    # ── she has called, and they speak first ──

    async def _hello(self, s: stream_stt.StreamSession, out: dict[str, Any]) -> bool:
        """Was that their hello, and is it over? Then she doesn't wait for the end of a turn."""
        text = her_name(out["text"])
        if (self._first is None or s is not self._stream or not out["words"]
                or out["audio_ms"] / 1000 - out["words"][-1][2] < HELLO_PAUSE_S or not is_hello(text, self.who.name)):
            return False
        await self._begin(text)
        return True

    async def _begin(self, hello: str, *, private: "bool | None" = None) -> None:
        """They have said hello: nothing to answer, only to be noted."""
        self._open(hello)
        self._spawn(self._note_hello(hello, private=self._said_in_private if private is None else private))
        await self._do(await self._turns.ask("forget"))

    def _open(self, hello: str = "", *, asked: bool = False) -> None:
        """She says why she calls. Like an answer: a noise only holds it up, and if
        they talk over it, it is known how much they heard."""
        first, self._first = self._first, None
        for sp in self._speech:                # she needn't ask any more whether they are there
            sp.dropped |= sp.kind == "filler" and not sp.begun
        a = self._answers[0] = Answer(0, uuid.uuid4().hex, self._turns.split, lambda _raw: first)
        a.text, a.open = first.text, False
        a.parts.append(first)
        self._keep.announce(self.say)
        self._speech.append(first)
        if self.duo is not None:
            self.duo.opened(a, hello, asked)
        log.info("calls: she begins %d ms after connecting (%s)", (time.monotonic() - self._began_at) * 1000,
                 "they said hello" if hello else "they said something" if asked else "nobody spoke")
        self._wake.set()

    async def _note_hello(self, text: str, who: "dict[str, str] | None" = None, *, private: bool = False) -> None:
        """Into the chat, for nobody to answer. An older status page would pass it on."""
        try:
            if text and self._deps.quick_ready is not None and await self._deps.quick_ready():
                await self.deliver(text, f"call-{uuid.uuid4().hex}",
                                   {"quick": {"hold": True}, **({"who": who} if who else {})}, private=private)
        except Exception as e:  # noqa: BLE001 — it was only a hello
            log.info("calls: their hello isn't in the chat: %s", type(e).__name__)

    # ── the chat ──

    async def _send(self, text: str, turn: int, about: dict[str, Any], who: dict[str, str]) -> None:
        client_id = f"call-{uuid.uuid4().hex}"
        self._turn_of[client_id] = turn
        times = self._taken(text, turn, who)
        answers = about.pop("answers", ())
        waits = [asyncio.create_task(a.noted.wait()) for a in answers]
        if self._hello_said and self.duo is None:      # else it is in the call so far
            about["greeted"] = self._hello_said
        real = self._on_paper(text, turn, about, [a for a in answers if self.unwritten(a)])
        if waits:                                  # first in the chat, what was said first
            _, late = await asyncio.wait(waits, timeout=NOTED_S)
            for t in late:
                t.cancel()
        try:
            await self.deliver(text, client_id, {**about, **({"who": who} if who else {})},
                               private=turn in self._unwritten, real=real)
        except Exception as ex:  # noqa: BLE001
            log.warning("calls: the message didn't go through: %s", type(ex).__name__)
            self._owed.discard(turn)
            self._times.pop(turn, None)
            self.say("Sorry, something is broken on my side and I can't take that in. "
                     "Please try again in a few minutes.")
            return
        times["posted"] = now_ms()
        self._tell(op="wake")

    def _on_paper(self, text: str, turn: int, about: dict[str, Any], unwritten: list[Answer]) -> "dict[str, Any] | None":
        """Take out of ``about`` what may not be written down. Returns the real words, for her,
        if there are any. ``unwritten``: the answers in ``heard`` that were private."""
        before, theirs = about.pop("before_real", None), turn in self._unwritten
        if not (before or theirs or about.get("heard") and unwritten or turn in self._real):
            return None
        real = self._real.setdefault(turn, {})
        real |= {"text": text, "theirs": bool(theirs or before or real.get("theirs")), **({"before": before} if before else {})}
        if "heard" in about:
            real["heard"] = about["heard"]
            if about["heard"] and unwritten:
                about["heard"] = SAID
                real["heard_private"] = True
        return real

    async def deliver(self, text: str, client_id: str, about: dict[str, Any], *, private: bool = False,
                      real: "dict[str, Any] | None" = None) -> None:
        """Into the chat, in order. During a call they hear that it failed; afterwards it
        is tried again. ``private``: only the marker, and the words where nobody else reads them.
        ``real``: for her, when her turn on it begins."""
        about = dict(about)
        if line := about.pop("audio", "") or self.player.news:
            if real is not None and (private or self.private):
                real["audio"] = line
            elif not private:
                about["audio"] = line
        if private:
            self.words.put(client_id, text, "them")
            text = SAID
        if real is not None:
            self.words.owe(client_id, real)
        async with self._posting:
            for wait in (*AGAIN_S, None):
                # Two messages in the chat are told apart by the second they came in.
                while int(time.time()) == int(self._posted_at):
                    await asyncio.sleep(0.02)
                try:
                    await self._deps.post(text, self.who.thread, client_id,
                                          {**about, **({"ended": True} if self.ended else {})})
                    self._posted_at = time.time()
                    return
                except Exception as e:  # noqa: BLE001
                    # After a timeout it may be there all the same.
                    if not self.ended or wait is None or "Timeout" in type(e).__name__:
                        raise
                await asyncio.sleep(wait)

    def _taken(self, text: str, turn: int, who: dict[str, str]) -> dict[str, float]:
        """A turn of theirs begins to be answered."""
        self._owed.add(turn)
        self._words[turn], self._said_by[turn] = text, who
        self._quiet_since, self._filled = time.monotonic(), 0
        times = self._times[turn] = {"end": self._heard_until, "cut": self._cut_at, "send": now_ms()}
        return times

    # ── they speak again ──

    def _overtake(self) -> dict[str, Any]:
        """They have said more, so whatever she was still thinking or saying is
        over. What she has to know about that for the one answer that follows."""
        about = self._unanswered()
        answers = [a for a in self._answers.values() if not a.settled and not a.said]
        said = [a.heard() for a in answers if a.parts]
        for a in answers:
            self._settle(a, "cut")
        for sp in self._speech:                    # written in the chat, and read out
            if sp.kind == "answer" and not sp.dropped and not sp.said:
                said.append(heard([sp]))
                sp.dropped = True
        if said:
            about["heard"] = " ".join(x for x in said if x)
        if self._now is not None and self._now.kind == "answer":
            self._hush()
        for turn in self._owed:
            self._stop(turn)
        for turn in list(self._times):
            self._log_times(turn, "overtaken")
        self._owed.clear()
        self._stopped.clear()
        if self._end_at is not None and not self._end_for_good:
            self._end_at, about["stayed"] = None, True
        return {**about, "answers": answers}

    def _unanswered(self) -> dict[str, Any]:
        by = [self._said_by.get(t, {}).get("speaker", "") for t in self._words]
        real = list(self._words.values())
        before = [SAID if t in self._unwritten else w for t, w in self._words.items()]
        return {"before": before, **({"before_real": real} if before != real else {}), **({"before_by": by} if any(by) else {})}

    def _stop(self, turn: int) -> None:
        """She needn't think about it any more: her daemon ends that turn."""
        self._stopped.add(turn)
        for at in [at for at, t in self._ours.items() if t == turn and at not in self._cut]:
            self._cut.add(at)
            self._tell(op="cut", at=at)

    def _go_on(self) -> None:
        for turn in self._stopped & self._words.keys():
            # Too late to go on thinking: the same words again.
            if (a := self._answers.pop(turn, None)) is not None:
                self._settle(a, "cut")
            text = self._words.pop(turn)
            self._stopped.discard(turn)
            self._spawn(self._send(text, turn, self._unanswered(), self._said_by.get(turn, {})), self._out)

    def learn_voice(self, at: str, stop: bool) -> dict[str, Any]:
        """Alice wants to learn the voice that asked for it in the message from ``at``."""
        turn = self._ours.get(at)
        if self.ended or turn is None or at in self._cut:
            return {"ok": False, "error": "not_now"}         # not said on this call, or they have gone on
        return self._voices.learn(turn, stop=stop)

    def _say_and_know(self, text: str) -> Speech:
        if self.duo is not None:
            self.duo.lines.append(Line("quick", text))       # nothing private; both of her have to know that it was said
        return self.say(text)

    # ── her answer, as she writes it ──

    async def answer(self, at: str, row_id: str) -> Answer | None:
        """She begins to answer the message from ``at``. ``None``: it wasn't said on this call."""
        until = time.monotonic() + 1.0             # its row in the chat may not have been read yet
        while at not in self._ours and time.monotonic() < until and not self.ended:
            await asyncio.sleep(TAIL_S)
        turn = self._ours.get(at)
        if turn is None or self.ended:
            return None
        if turn in self._times:
            self._times[turn].setdefault("began", now_ms())

        def part(raw: str) -> Speech:
            if turn in self._times:
                self._times[turn].setdefault("answer", now_ms())
            return self.say(raw, "answer", turn)

        a = Answer(turn, row_id, self._turns.split, part, private=self.may_be_private(turn))
        if at in self._cut:
            a.settle("cut")
        else:
            self._answers[turn] = a
            if self.duo is not None:
                self.duo.answers(a)
        return a

    async def written(self, a: Answer, *, failed: bool = False) -> None:
        """She has written all of it."""
        if self._answers.get(a.turn) is not a or not a.open:
            return
        await a.close()
        self._owed.discard(a.turn)
        if a.settled:
            return
        await self._do(await self._turns.ask("reply", key=a.id, kind="reply", turn=a.turn))
        if failed:
            self.say(BROKE_OFF)
        elif not a.parts and (row := self._written.pop(a.turn, None)):
            self._read_out(a.turn, *row)           # she has only written it in the chat

    def _settle(self, a: Answer, why: str) -> None:
        if any(sp.begun for sp in a.parts):
            self.said.add(a.id)
        a.settle(why)

    async def _read_chat(self) -> None:
        async for row in new_rows(self._deps.chat_log(self.who.thread)):
            at = str(row.get("at"))
            if row.get("from") != "alice":
                turn = self._turn_of.get(str(row.get("client_id") or ""))
                if turn is None:
                    self._others.add(at)
                    continue
                self._ours[at] = turn
                if self.duo is not None and turn in self.duo.turns:
                    self.duo.posted(at, turn)
                    continue
                if turn in self._stopped or turn not in self._owed:       # stopped before this was known
                    self._cut.add(at)
                    self._tell(op="cut", at=at)
                if not row.get("queued"):
                    await self._do(await self._turns.ask("sent", turn=turn))
                continue
            if self.ended:                         # nobody hears it any more
                continue
            if row.get("written") is True and (turn := self._ours.get(str(row.get("in_reply_to")))) is not None:
                # An address, a link, a file: for the eyes. If it is all there is, she says where it is.
                if self.duo is not None:
                    self.duo.wrote(turn)
                self._written[turn] = (str(row.get("id") or ""), ELSEWHERE)
                continue
            text, turns = self._to_say(row)
            if self.duo is not None and str(row.get("id")) not in self.said:
                self.duo.in_chat = True
            if not text or str(row.get("id")) in self.said:
                continue
            turn = max(turns)
            if (a := self._answers.get(turn)) is not None and (a.open or a.parts):
                # She answers by voice; what she writes besides is for reading.
                self._written[turn] = (str(row.get("id") or ""), text)
                continue
            fx = await self._turns.ask("reply", key=str(row.get("id") or at), kind="reply", turn=turn)
            self._owed.difference_update(turns)
            if any(f["do"] == "reply" and f["verdict"] == "speak" for f in fx):
                self._read_out(turn, str(row.get("id") or ""), text)
            await self._do(fx)

    def _read_out(self, turn: int, row_id: str, text: str) -> None:
        self._times.get(turn, {}).setdefault("answer", now_ms())
        if text != ELSEWHERE:
            self.said.add(row_id)
        self.say(text, "answer", turn, row_id)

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

    def say(self, text: str, kind: str = "notice", turn: int = 0, row: str = "") -> Speech:
        sp = Speech(text, kind, turn, row=row)
        self._speech.append(sp)
        self._make(sp)
        return sp

    def _make(self, sp: Speech) -> Speech:
        sound = self._phrases.sound(sp.text)
        if sound is not None:                      # made beforehand
            self._add_sound(sp, sound, sp.text, last=True)
            sp.made = True
        else:
            self._to_make.put_nowait(sp)
        self._wake.set()
        return sp

    @property
    def _busy(self) -> bool:
        return self._speaking or any(not sp.over for sp in self._speech)

    def in_turn(self, items: list[Speech], *, at_once: bool = False, first: bool = False) -> None:
        """A sound or a book, and what is said before it, takes its place in the one queue for all
        they hear: after what was asked for before it, and before what is asked for later. ``at_once``:
        they have just said so, and nothing that she is only writing comes before it.
        ``first``: nor anything that the big one still wants to say."""
        if first or self.duo is None or not self.duo.holds(items, at_once=at_once):
            self._speech.extend(items)
        self._wake.set()

    @property
    def _being_heard(self) -> bool:
        """Is she in the middle of an answer? One that is ready, but of which they have heard nothing, isn't one."""
        return (any(any(sp.begun for sp in a.parts) and not a.settled and not a.said for a in self._answers.values())
                or any(sp.kind == "answer" and sp.begun and not sp.dropped and not sp.said for sp in self._speech))

    @property
    def _answering(self) -> bool:
        """Is part of an answer still to be said?"""
        return (any(a.parts and not a.settled and not a.said for a in self._answers.values())
                or any(sp.kind == "answer" and not sp.dropped and not sp.said for sp in self._speech))

    def _fill(self, phrases: tuple[str, ...]) -> Speech:
        return self.say(self._phrases.pick(phrases), "filler")

    def _hush(self) -> None:
        """They talk over her: she is quiet. An answer is kept until it is clear
        that they really said something."""
        self._gen += 1
        self._held = False
        for sp in self._speech:
            sp.dropped |= sp.kind != "answer" and (sp is self._now or sp.kind in ("greeting", "filler"))
        if self._audio is not None:
            self._audio.stop()
            self._audio.gain = 1.0

    def _add_sound(self, sp: Speech, pcm: np.ndarray, sentence: str = "", *, last: bool = False) -> None:
        said, late = self._phrases.said(sentence, len(pcm) / RATE), 0
        if not sp.ready_at:
            sp.ready_at = time.monotonic()
            if not self._sounding:
                late = len(pcm)
                pcm = without_lead(pcm)
                late -= len(pcm)
            if sp.kind == "answer" and sp.turn in self._times:
                self._times[sp.turn]["made"] = now_ms()
        shown, sp.shown = as_written(sp.text, sp.shown, sentence, last=last)
        sp.words.append(words(shown, said, late / RATE) if shown else None)
        sp.sound.append(pcm)
        sp.length += len(pcm)
        self._wake.set()

    def sound_ahead(self, sentence: str) -> None:
        """She may say this soon."""
        if sentence not in self._ahead:
            self._ahead[sentence] = asyncio.create_task(self._phrases.make(sentence))

    def forget_ahead(self) -> None:
        for t in self._ahead.values():
            t.cancel()
        self._ahead.clear()

    async def _prepare(self) -> None:
        """Texts → sentences → speech, one sentence at a time and in order."""
        while True:
            sp = await self._to_make.get()
            try:
                for sentence in (them := sentences(sp.text)):
                    while self._enough_made and not sp.dropped:
                        await asyncio.sleep(TAIL_S)
                    if sp.dropped:
                        break
                    pcm = await (self._ahead.pop(sentence, None) or self._phrases.make(sentence))
                    if not sp.dropped:
                        self._add_sound(sp, pcm, sentence, last=sentence is them[-1])
            except Exception as e:  # noqa: BLE001 — the text is in the chat; the call goes on
                log.warning("calls: speaking failed: %s", type(e).__name__)
                if not sp.dropped and (rest := sp.text[sp.shown:].rstrip()):      # a screen shows it all the same
                    sp.shown = len(sp.text)
                    sp.words.append(Words(rest, [0] * len(rest.split()), "none", -id(sp)))
                    sp.sound.append(np.zeros(RATE // 50, "<i2"))
                    sp.length += RATE // 50
            finally:
                sp.made = True
                self._wake.set()

    @property
    def _enough_made(self) -> bool:
        """Making speech takes the cores from listening, so not while they are
        speaking over her, and not a whole answer that they may cut off."""
        ready = sum(len(x) for sp in self._speech if not sp.dropped for x in sp.sound)
        return ready > (0 if self._stream is not None and self._speaking else AHEAD_S * RATE)

    @property
    def _sounding(self) -> bool:
        return self._speaking or any(x.sound for x in self._speech if not x.dropped)

    async def _woken(self) -> None:
        self._wake.clear()
        await self._wake.wait()

    def _next(self) -> Speech | None:
        """What comes next, if its sound is there."""
        while self._speech and self._speech[0].over:
            self._speech.popleft()
        return self._speech[0] if self._speech and (self._speech[0].sound or self._speech[0].run) else None

    @property
    def _onset(self) -> bool:
        """Has a sound just begun that may be the caller speaking?"""
        return self._turns.onset if self._ear is None else self._ear.talking

    def _may_say(self, sp: Speech) -> bool:
        if sp.run is not None:                 # not in the middle of a word of theirs, nor before it is clear what they said
            return not (self._over_her or self._turns.hearing or self._finals)
        if not self._turns.can_speak:
            return False
        # A sound that has just begun may be them. If she started now, they would
        # stop her and never hear it. Any noise will do for that, so not for long. Her
        # greeting waits only for a voice: a line often opens with a noise.
        begins = self._ear is not None and self._ear.lately if sp.kind == "greeting" else self._onset
        return (not begins
                or time.monotonic() - max(sp.ready_at, self._began_at) > ONSET_HOLD_S)

    async def _speak(self) -> None:
        await asyncio.sleep(GREET_AFTER_S)
        while True:
            sp = self._next()
            if sp is None or not self._may_say(sp):
                await self._woken()
                continue
            if sp.run is not None:             # a sound: she says nothing until it is over
                try:
                    await sp.run()
                finally:
                    sp.dropped = True
                continue
            fx = await self._turns.ask("tts_started")
            if any(f["do"] == "stop_tts" for f in fx):      # the caller was quicker
                await self._woken()
                continue
            self._speaking = True
            gen, answered = self._gen, False
            self.player.hold()                 # a book stops for her
            await self._do(fx)
            while gen == self._gen and (sp := self._next()) is not None and sp.run is None:
                if sp is not self._now:
                    self._saying = f"{self._now.text if self._now else ''} {sp.text}"
                    self._asked = sp.kind == "answer" and sp.text.rstrip().endswith("?")
                self._now = sp
                answered |= sp.kind == "answer"
                pcm, shown = sp.sound.popleft(), sp.words.popleft()
                self._audio.show(self._key_of(sp), shown)
                try:
                    played = await self._audio.play(pcm, lambda sp=sp: self._first_sound(sp))
                except asyncio.CancelledError:         # the call is over
                    sp.part = self._audio.sent
                    self._keep_hers(sp, pcm[:sp.part])
                    raise
                if played:
                    sp.done, sp.part = sp.done + len(pcm), 0
                    self._keep_hers(sp, pcm)
                else:
                    sp.part = self._audio.sent
                    self._keep_hers(sp, pcm[:sp.part])
                    if self._audio.stopped:        # if she may go on after all, from the beginning of the sentence
                        sp.sound.appendleft(pcm)
                        sp.words.appendleft(shown)
                    while gen == self._gen and self._held:
                        await self._woken()
                while gen == self._gen and not sp.sound and not sp.over:      # the next sentence
                    await self._woken()
            self._now = None
            self._speaking = False
            self._active_at = time.monotonic()
            if answered:                           # she may have said that she'll look something up
                self._quiet_since, self._filled = self._active_at, 1
            await self._do(await self._turns.ask("tts_ended", more=False))

    def _key_of(self, sp: Speech) -> str:
        """What belongs to one answer has the same: the id of its message in the chat."""
        return sp.row or next((a.id for a in self._answers.values() if sp in a.parts), "") or f"say-{id(sp):x}"

    # ── times ──

    def _first_sound(self, sp: Speech) -> None:
        if sp.begun:
            return
        sp.begun = True
        if sp.kind == "answer":
            self._hello_said = ""
            self._words = {t: w for t, w in self._words.items() if t > sp.turn}
            if sp.turn:
                self._voices.answered()
        if sp.kind == "greeting":
            log.info("calls: greeting %d ms after connecting", (time.monotonic() - self._began_at) * 1000)
            self._hello_said = sp.text
            if self.duo is not None:
                self.duo.greeted(sp.text)
        elif sp.kind == "filler" and self._times:
            self._times[max(self._times)].setdefault("filler", now_ms())
        elif sp.kind == "answer" and sp.turn in self._times:
            self._times[sp.turn] |= {"sound": now_ms(), "heard": now_ms() + self._audio.silence * 1000}
            self._log_times(sp.turn)

    def _log_times(self, turn: int, instead: str = "") -> None:
        """Every step from the end of the caller's voice to the first sound of her answer, and
        what they wait at their phone (delay.py)."""
        t = self._times.pop(turn, None)
        if t is None:
            return
        out: dict[str, Any] = {"turn": turn}
        last = t["end"]
        for name, key in (("pause", "cut"), ("words", "send"), ("post", "posted"), ("wake", "began"),
                          ("think", "answer"), ("voice", "made"), ("floor", "sound"), ("quiet", "heard")):
            if key in t:
                out[f"{name}_ms"], last = round(t[key] - last), t[key]
        if "begun" in t:                       # the answer, after the end of their voice
            out["begun_ms"] = round(t["begun"] - t["end"])
        if "filler" in t:
            out["filler_after_ms"] = round(t["filler"] - t["end"])
        late, self._late = self._late, 0.0
        if late > LATE_S:
            out["late_ms"] = round(late * 1000)
        if instead:
            out["not_said"] = instead
            self._waiting_since = self._waiting_since or t["end"]
        else:
            way, known = self._way.ms()
            out |= {"total_ms": round(t["heard"] - t["end"]), "way_ms": way, "way": known}
            out["heard_ms"] = out["total_ms"] + way
            if self._waiting_since:            # they have said more, but were they answered before?
                out["since_ms"] = round(t["heard"] - self._waiting_since) + way
                self._waiting_since = 0.0
            self.metrics.append(out)
        log.info("calls: times %s", json.dumps(out))

    # ── the clock ──

    @property
    def _writing(self) -> bool:
        """Is a sentence of hers under way?"""
        return any(a.writing for a in self._answers.values())

    @property
    def _quiet_from(self) -> float:
        """She has called: since when has she been waiting for a word of theirs?"""
        return self._began_at if self._there is None else self._there[0] + self._there[1].length / RATE

    async def _mind(self) -> None:
        while True:
            await asyncio.sleep(0.1)
            now = time.monotonic()
            self._voices.mind(self._say_and_know)
            self._keep.mind(self._now)
            self.player.mind()
            for a in self._answers.values():
                if not a.settled and a.said:
                    self._settle(a, "said")
            if (self._first is not None and self._turns.can_speak and not (self._stream and self._stream.words)
                    and now - self._quiet_from > HELLO_WAIT_S + (ONSET_HOLD_S if self._turns.onset else 0)):
                if self._there is None:            # nobody says anything
                    self._there = now, self._fill(THERE)
                else:
                    self._open()
            busy = self._busy
            left = self._began_at + self._max_s - now
            if self._end_at is not None:
                quiet = not (busy or self._turns.hearing or self._over_her
                             or any(not a.settled for a in self._answers.values()))
                if now >= self._end_at and (quiet or now >= self._end_at + END_MAX_S):
                    self.over("alice_hung_up")
            elif left <= 0:
                self.say("I have to hang up now. You can call me again.")
                self.end_soon(for_good=True)
            elif left <= min(WARN_S, self._max_s / 2) and not self._warned:
                self._warned = True
                self.say("We've been talking for a long time. I'll have to hang up soon.")
            elif (self._owed and not busy and not self._writing and not self.player.playing and self._filled < len(FILL_AFTER_S)
                  and now - self._quiet_since > FILL_AFTER_S[self._filled]):
                # Not said and not used up either while they are talking.
                if self._turns.can_speak and not self._turns.hearing and not self._onset:
                    self._fill(FILLERS[min(self._filled, len(FILLERS) - 1)])
                    self._filled += 1
            elif now - self._active_at > IDLE_S and not busy:
                self._idle()

    def _idle(self) -> None:
        """Nobody has said anything for a long time."""
        self.say("I'm not done with that yet. I'll write you the answer and hang up now."
                 if self._turns.waiting else "I'll hang up now. Call me again any time.")
        self.end_soon()
