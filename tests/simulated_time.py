"""Time that passes only while nothing is going on, for simulated phone calls.

A call of ten seconds is mostly silence and waiting. ``run(coro)`` is
``asyncio.run`` with a clock of its own behind the ``time`` module and the loop's
timers. As long as anything is at work (a callback,
data on a socket, a thread, the turn driver in Node, the reading of a book or a sound
that is played), the clock stands still; when
everything waits, it jumps to the next timer. All that is said, and when, is as in
real time on an endlessly fast machine: a busy one can't make her late, either.

So a test under it does judge every pause and time limit the code sets itself, and
doesn't judge how long the computing takes.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import datetime
import functools
import selectors
import sys
import threading
import time

_real_monotonic, _real_time, _real_sleep = time.monotonic, time.time, time.sleep
# Before a jump, so long in real time for a thread that has just been given something.
GRACE_S = 0.0002


class _Selector:
    """The loop's selector; instead of waiting for a timer it moves the clock."""

    def __init__(self, loop: "Loop") -> None:
        self._loop, self._real = loop, selectors.DefaultSelector()

    def __getattr__(self, name):
        return getattr(self._real, name)

    def select(self, timeout=None):
        if events := self._real.select(0):
            return events
        if timeout is not None and timeout <= 0:
            return []
        if self._loop.busy() or timeout is None:
            return self._real.select(1.0)
        if events := self._real.select(GRACE_S):
            return events
        if not self._loop.busy():
            self._loop.now += timeout
        return []


class Loop(asyncio.SelectorEventLoop):
    _last = 0.0                     # a clock never goes back, from one test to the next either

    def __init__(self) -> None:
        self.now = max(_real_monotonic(), Loop._last + 1)
        self._ahead = _real_time() - _real_monotonic()
        self.at_work = 0            # threads and children that owe an answer
        self._workers: dict[int, dict] = {}     # those threads
        self.reading: set[int] = set()          # tapes whose own thread has something to do
        super().__init__(_Selector(self))
        self._thread = threading.get_ident()

    def time(self) -> float:
        return self.now

    def busy(self) -> bool:
        return self.at_work > 0 or bool(self.reading)

    def wall(self) -> float:
        return self.now + self._ahead

    def run_in_executor(self, executor, func, *args):
        """At work until its result has arrived; if nobody waits for that any more,
        until it has come to its end."""
        job = {"counts": True, "ended": False}

        def over() -> None:
            if job["counts"]:
                job["counts"] = False
                self.at_work -= 1

        def arrived(f) -> None:
            if job["ended"] or not f.cancelled() or not job.get("begun"):
                over()

        def work():
            job["begun"] = True
            self._workers[threading.get_ident()] = job
            try:
                return func(*args)
            finally:
                del self._workers[threading.get_ident()]
                job["ended"] = True
                if f.cancelled():
                    with contextlib.suppress(RuntimeError):     # the loop is gone
                        self.call_soon_threadsafe(over)

        self.at_work += 1
        ready = threading.Event()
        f = super().run_in_executor(executor, lambda: (ready.wait(), work())[1])
        ready.set()
        f.add_done_callback(arrived)
        return f

    def sleep(self, secs: float) -> None:
        """time.sleep: of the loop itself, of a thread at work for it, or of one that has
        nothing to do with it and was there before."""
        if threading.get_ident() == self._thread:
            self.now += max(0.0, secs)
            return
        job = self._workers.get(threading.get_ident())
        if job is None:
            return _real_sleep(secs)
        woken = threading.Event()

        def wake() -> None:
            self.at_work += job["counts"]
            woken.set()

        def begin() -> None:
            self.at_work -= job["counts"]
            self.call_later(secs, wake)
        try:
            self.call_soon_threadsafe(begin)
        except RuntimeError:        # the loop is gone
            return
        while not woken.wait(1.0) and not self.is_closed():
            pass


class _AnyDatetime(type(datetime.datetime)):
    def __instancecheck__(cls, x) -> bool:
        return isinstance(x, datetime.datetime)


class _Datetime(datetime.datetime, metaclass=_AnyDatetime):
    @classmethod
    def now(cls, tz=None):
        return datetime.datetime.fromtimestamp(time.time(), tz)


def _defaults() -> list:
    """Where a dataclass of ours holds a clock itself: ``field(default_factory=time.monotonic)``."""
    return [cell for name, m in list(sys.modules.items()) if name.startswith(("backend.", "alice_speaking."))
            for cls in list(vars(m).values())
            if isinstance(cls, type) and dataclasses.is_dataclass(cls)
            for cell in getattr(cls.__init__, "__closure__", None) or ()
            if cell.cell_contents in (_real_monotonic, _real_time)]


@contextlib.contextmanager
def _clock(loop: Loop):
    # The status page's stamps in the chat: ``from datetime import datetime`` there.
    stamps = [m for name, m in list(sys.modules.items())
              if name.startswith("status_site.") and getattr(m, "datetime", None) is datetime.datetime]
    was = {n: getattr(time, n) for n in ("monotonic", "time", "sleep", "time_ns", "localtime", "gmtime", "strftime")}
    now = {"monotonic": loop.time, "time": loop.wall, "sleep": loop.sleep, "time_ns": lambda: int(loop.wall() * 1e9),
           "localtime": lambda t=None: was["localtime"](loop.wall() if t is None else t),
           "gmtime": lambda t=None: was["gmtime"](loop.wall() if t is None else t),
           "strftime": lambda f, t=None: was["strftime"](f, time.localtime() if t is None else t)}
    held = [(cell, cell.cell_contents) for cell in _defaults()]
    for name, f in now.items():
        setattr(time, name, f)
    for cell, f in held:
        cell.cell_contents = loop.time if f is _real_monotonic else loop.wall
    for m in stamps:
        m.datetime = _Datetime
    try:
        yield
    finally:
        Loop._last = loop.now
        for cell, f in held:
            cell.cell_contents = f
        for m in stamps:
            m.datetime = datetime.datetime
        for name, f in was.items():
            setattr(time, name, f)


@contextlib.contextmanager
def _answers_count(cls, *names: str):
    """While one of these methods is awaited, a child process is at work."""
    was = {n: getattr(cls, n) for n in names}

    def counted(f):
        @functools.wraps(f)
        async def wrapper(*a, **k):
            loop = asyncio.get_running_loop()
            loop.at_work += 1
            try:
                return await f(*a, **k)
            finally:
                loop.at_work -= 1
        return wrapper
    for n, f in was.items():
        setattr(cls, n, counted(f))
    try:
        yield
    finally:
        for n, f in was.items():
            setattr(cls, n, f)


class _Asked(threading.Condition):
    """What a tape's thread waits on until more of it is needed: only then is it idle.
    (It waits without a limit, and holds the lock whenever it begins to.)"""

    def __init__(self, loop: Loop, tape: object) -> None:
        super().__init__()
        self._loop, self._tape = loop, id(tape)
        loop.reading.add(self._tape)

    def wait(self, timeout=None):
        self.rest()
        return super().wait(timeout)

    def notify(self, n=1):
        if self._tape is not None:
            self._loop.reading.add(self._tape)
        super().notify(n)

    def rest(self, *, over: bool = False) -> None:
        self._loop.reading.discard(self._tape)
        if over:
            self._tape = None
        with contextlib.suppress(RuntimeError):                 # the loop is gone
            self._loop.call_soon_threadsafe(lambda: None)       # it looks at the clock again


@contextlib.contextmanager
def _tapes_count(loop: Loop):
    """While a book or a sound is being read (backend/playing/tape.py), something is at work."""
    from backend.playing.tape import Tape

    opened, read = Tape.open, Tape._read

    def open_(self):
        self._cond = _Asked(loop, self)
        try:
            return opened(self)
        except BaseException:
            self._cond.rest(over=True)
            raise

    def read_(self):
        try:
            read(self)
        finally:
            with self._cond:
                self._cond.rest(over=True)
    Tape.open, Tape._read = open_, read_
    try:
        yield
    finally:
        Tape.open, Tape._read = opened, read


def run(coro, limit: float = 60):
    """``coro``, for at most ``limit`` simulated seconds."""
    from backend.calls.turns import Turns

    with asyncio.Runner(loop_factory=Loop) as runner:
        loop = runner.get_loop()
        with _clock(loop), _answers_count(Turns, "_ask", "close"), _tapes_count(loop):
            return runner.run(asyncio.wait_for(coro, limit))
