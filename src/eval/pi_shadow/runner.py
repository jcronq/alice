"""The process beside the daemon. It follows the event log, waits until one of
the owner's turns is over, and runs the shadow for it.

Rules when it is busy: a running shadow turn is always finished. Later ones
wait in order; nothing is lost by waiting, as each reads the session as it was.
More than ``MAX_WAITING``, or older than ``MAX_AGE_S``, and the oldest is
dropped and recorded as ``dropped``.

It stops itself, and :func:`status` says why, when the model is away, memory or
disk gets short, or too many of the last turns failed.
"""

from __future__ import annotations

import collections
import fcntl
import json
import os
import pathlib
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import asdict
from typing import Any, Optional

import httpx

from .events import Follower, Turn
from .home import EVENT_LOG, Home, Setup, prepare
from .harness import write_json

MAX_WAITING = 20
MAX_AGE_S = 3 * 3600
MODEL_AWAY_S = 600
MIN_MEMORY_GB = 4.0
MIN_DISK_GB = 10.0
RECENT, MAX_FAILED = 10, 5
_KILL_AFTER_S = 2 * 3600


class Runner:
    def __init__(self, home: Home, setup: Setup, *, log: pathlib.Path = EVENT_LOG) -> None:
        self.home, self.setup = home, setup
        self.follower = Follower(log)
        self.reader = setup.reader()
        self.waiting: collections.deque[Turn] = collections.deque()
        self.recent: collections.deque[bool] = collections.deque(maxlen=RECENT)
        self.counts: collections.Counter[str] = collections.Counter()
        self.child: Optional[subprocess.Popen[bytes]] = None
        self.current: Optional[Turn] = None
        self.child_since = 0.0
        self.model_seen = time.time()
        self.checked = 0.0
        self.started = time.time()
        self.stop_reason = ""

    # -- one round --------------------------------------------------------

    def step(self) -> None:
        for line in self.follower.lines():
            turn = self.reader.feed(line)
            if turn is not None:
                self.waiting.append(turn)
        self._drop_old()
        self._collect()
        if time.time() - self.checked >= 5:
            self.checked = time.time()
            self._look_after()
        if self.child is None and self.waiting and not self.stop_reason and self._model_there():
            self._launch(self.waiting.popleft())
        self.write_state()

    def _drop_old(self) -> None:
        while self.waiting and (
            len(self.waiting) > MAX_WAITING or time.time() - self.waiting[0].ended > MAX_AGE_S
        ):
            self._not_run(self.waiting.popleft(), "dropped", "too many or too old")

    def _not_run(self, turn: Turn, outcome: str, why: str) -> None:
        self.counts[outcome] += 1
        self.home.append(
            {
                "turn_id": turn.turn_id, "variant": "", "outcome": outcome, "error": why,
                "channel": turn.channel, "at": turn.started, "ran_at": time.time(),
            }
        )

    def _look_after(self) -> None:
        if (free := memory_gb()) < MIN_MEMORY_GB:
            self.stop_reason = f"memory is short ({free:.1f} GB left)"
        elif (disk := shutil.disk_usage(self.home.base).free / 1e9) < MIN_DISK_GB:
            self.stop_reason = f"the disk is nearly full ({disk:.0f} GB left)"
        elif time.time() - self.model_seen > MODEL_AWAY_S and not self._model_there():
            self.stop_reason = f"the model has been away for {MODEL_AWAY_S // 60} minutes"
        elif self.child is not None and time.time() - self.child_since > _KILL_AFTER_S:
            self.stop_reason = "a turn did not end"

    def _model_there(self) -> bool:
        there = model_there(self.setup.model_url)
        if there:
            self.model_seen = time.time()
        return there

    # -- the child --------------------------------------------------------

    def _launch(self, turn: Turn) -> None:
        self.current, self.child_since = turn, time.time()
        self.child = launch(self.home, turn)

    def _collect(self) -> None:
        if self.child is None:
            return
        self.model_seen = time.time()  # busy with us; asked again when it's over
        if self.child.poll() is None:
            return
        record = last_record(self.home)
        ours = record is not None and self.current is not None and (
            record["turn_id"] == self.current.turn_id and record["ran_at"] >= self.child_since - 1
        )
        if ours and record:
            outcome = record["outcome"]
            self.counts[outcome] += 1
        else:
            outcome = "crashed"
            if self.current is not None:
                self._not_run(self.current, outcome, f"exit {self.child.returncode}")
        self.recent.append(outcome == "ran")
        self.child = self.current = None
        if self.recent.count(False) >= MAX_FAILED:
            self.stop_reason = f"{self.recent.count(False)} of the last {len(self.recent)} turns failed"

    def end(self) -> None:
        if self.child is not None:
            stop_child(self.child)
        for turn in [self.current, *self.waiting]:
            if turn is not None:
                self._not_run(turn, "dropped", "the shadow was stopped")
        self.child = self.current = None
        self.waiting.clear()
        self.write_state()

    # -- state ------------------------------------------------------------

    def write_state(self) -> None:
        tmp = self.home.state.with_suffix(".tmp")
        write_json(
            tmp,
            {
                "pid": os.getpid(),
                "running": not self.stop_reason,
                "stop_reason": self.stop_reason,
                "started": self.started,
                "seen": time.time(),
                "waiting": len(self.waiting),
                "current": self.current.turn_id if self.current else None,
                "current_since": self.child_since if self.current else None,
                "counts": dict(self.counts),
                "versions": self.setup.versions,
            },
        )
        os.replace(tmp, self.home.state)


def launch(home: Home, turn: Turn, **options: Any) -> subprocess.Popen[bytes]:
    shutil.rmtree(home.run, ignore_errors=True)  # what a killed turn left
    home.make()
    job = home.run / "job.json"
    places = {"home": str(home.base), "sessions": str(home.sessions)}
    write_json(job, {**places, "turn": asdict(turn), **options})
    with home.log.open("ab") as log:
        home.log.chmod(0o600)
        return subprocess.Popen(
            [sys.executable, "-m", "eval.pi_shadow.turn", str(job)],
            cwd=home.base,
            env=home.environment(),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,
        )


def stop_child(child: subprocess.Popen[bytes]) -> None:
    """With pi, which is in the same process group; that ends its request."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(child.pid, sig)
            child.wait(timeout=5)
        except ProcessLookupError:
            return
        except subprocess.TimeoutExpired:
            continue


def last_record(home: Home) -> Optional[dict[str, Any]]:
    files = sorted(home.turns.glob("*.jsonl"))
    if not files:
        return None
    line = b""
    with files[-1].open("rb") as fh:
        for line in fh:
            pass
    return json.loads(line) if line else None


def memory_gb() -> float:
    for line in pathlib.Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) / 1e6
    return 0.0


def model_there(url: str) -> bool:
    """Asks the proxy whether llama-server answers. Costs the model nothing."""
    try:
        reply = httpx.get(f"{url.removesuffix('/v1')}/api/v1/slots", timeout=5).json()
        return all(b["llama_ok"] for n, b in reply["backends"].items() if n == "swift")
    except Exception:  # noqa: BLE001 — no answer is a no
        return False


# -- start, stop, status -----------------------------------------------------


def serve(home: Home) -> int:
    lock = home.lock.open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("already running", file=sys.stderr)
        return 1
    runner = Runner(home, Setup.load(home))

    def end(*_: Any) -> None:
        runner.stop_reason = runner.stop_reason or "stopped by hand"

    signal.signal(signal.SIGTERM, end)
    signal.signal(signal.SIGINT, end)
    try:
        while not runner.stop_reason:
            runner.step()
            time.sleep(1)
    except Exception as exc:  # noqa: BLE001
        runner.stop_reason = f"the runner failed: {type(exc).__name__}"
        raise
    finally:
        runner.end()
    return 0


def is_running(home: Home) -> bool:
    if not home.lock.exists():
        return False
    with home.lock.open("r+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
    return False


def start(home: Home) -> str:
    if is_running(home):
        return "already running"
    setup = prepare(home)
    if not model_there(setup.model_url):
        return "not started: the model doesn't answer"
    home.state.unlink(missing_ok=True)
    with home.log.open("ab") as log:
        home.log.chmod(0o600)
        subprocess.Popen(
            [sys.executable, "-m", "eval.pi_shadow", "serve"],
            cwd=home.base,
            env=home.environment(),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,
        )
    for _ in range(50):
        if home.state.exists():
            return "started"
        time.sleep(0.2)
    return f"it did not start; see {home.log}"


def stop(home: Home) -> str:
    if not is_running(home):
        return "not running"
    os.kill(json.loads(home.state.read_text())["pid"], signal.SIGTERM)
    for _ in range(100):
        if not is_running(home):
            return "stopped"
        time.sleep(0.2)
    return "it is still running"
