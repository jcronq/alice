"""The process beside the daemon. It follows the event log, waits until one of
the owner's turns is over, and runs the shadow for it.

Rules when it is busy: a running shadow turn is always finished. Later ones
wait in order; nothing is lost by waiting, as each reads the session as it was.
More than ``MAX_WAITING``, or older than ``MAX_AGE_S``, and the oldest is
dropped and recorded as ``dropped``.

When Speaking has condensed her session, :mod:`.condense` takes its place in the
same queue. The owner's first turn in the new session then runs three times, once
from each summary (:mod:`.starts`). These jobs don't count as too many.

At the start it looks up what it missed while it was stopped, and does that first.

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
from dataclasses import asdict, replace
from typing import Any, Optional

import httpx

from .compare import latest
from .events import Compaction, Follower, Job, read_since
from .home import EVENT_LOG, Home, Setup, prepare
from .harness import write_json
from .loops import OUTCOME as LOOP
from .starts import PI_OWN, PI_PROMPT

MAX_WAITING = 100
MAX_AGE_S = 12 * 3600
MODEL_AWAY_S = 600
MIN_MEMORY_GB = 4.0
MIN_DISK_GB = 10.0
RECENT, MAX_FAILED = 10, 5
STOPPED = "the shadow was stopped"
KILL_AFTER_S = 2 * 3600
_KILL_CONDENSING_AFTER_S = 5 * 3600


class Runner:
    def __init__(self, home: Home, setup: Setup, *, log: pathlib.Path = EVENT_LOG) -> None:
        self.home, self.setup = home, setup
        self.follower = Follower(log)
        self.reader = setup.reader()
        self.waiting: collections.deque[Job] = collections.deque()
        self.rolled = 0.0  # when Speaking condensed, until the first turn after it
        self.first_after = ""  # that turn
        self.recent: collections.deque[bool] = collections.deque(maxlen=RECENT)
        self.counts: collections.Counter[str] = collections.Counter()
        self.child: Optional[subprocess.Popen[bytes]] = None
        self.current: Optional[Job] = None
        self.child_since = 0.0
        self.model_seen = time.time()
        self.checked = 0.0
        self.started = time.time()
        self.stop_reason = ""

    # -- one round --------------------------------------------------------

    def step(self) -> None:
        for line in self.follower.lines():
            for job in self.reader.feed(line):
                self._queue(job)
        self._drop_old()
        self._collect()
        if time.time() - self.checked >= 5:
            self.checked = time.time()
            self._look_after()
        if self.child is None and self.waiting and not self.stop_reason and self._model_there():
            self._launch(self.waiting.popleft())
        self.write_state()

    def catch_up(self) -> None:
        """Queue what has no record since the shadow last ran. The follower
        stands at the end of the log already, so nothing is read twice."""
        records = latest(self.home.records())
        done = {(r["turn_id"], r.get("variant", "")): r["at"] for r in records if r["error"] != STOPPED}
        if not done:
            return  # it never ran
        # Not before its first turn ever, or it would begin with old ones.
        oldest = time.time() - MAX_AGE_S
        since = max(oldest, min((at for at in done.values() if at >= oldest), default=oldest))
        for job in read_since(self.follower.path, self.reader, since, self.follower.position()):
            self._queue(job)
        self.waiting = collections.deque(j for j in self.waiting if (j.turn_id, j.variant) not in done)

    def _drop_old(self) -> None:
        old = [j for j in self.waiting if time.time() - j.ended > MAX_AGE_S]
        turns = [j for j in self.waiting if j not in old and not self._part_of_condensing(j)]
        for job in [*old, *turns[: max(0, len(turns) - MAX_WAITING)]]:
            self.waiting.remove(job)
            self._not_run(job, "dropped", "too many or too old")

    def _part_of_condensing(self, job: Job) -> bool:
        return isinstance(job, Compaction) or job.turn_id == self.first_after

    def _queue(self, job: Job) -> None:
        self.waiting.append(job)
        if isinstance(job, Compaction):
            self.rolled = job.ended
        elif self.rolled and job.started >= self.rolled:
            self.rolled, self.first_after = 0.0, job.turn_id
            self.waiting.extend(replace(job, start=s) for s in (PI_PROMPT, PI_OWN))

    def _count(self, job: Job, outcome: str) -> None:
        self.counts[f"{job.variant} {outcome}".strip()] += 1

    def _not_run(self, turn: Job, outcome: str, why: str) -> None:
        self._count(turn, outcome)
        self.home.append(
            {
                "turn_id": turn.turn_id, "variant": turn.variant, "outcome": outcome, "error": why,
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
        elif self.child is not None and time.time() - self.child_since > (
            _KILL_CONDENSING_AFTER_S if isinstance(self.current, Compaction) else KILL_AFTER_S
        ):
            self.stop_reason = "a turn did not end"

    def _model_there(self) -> bool:
        there = model_there(self.setup.model_url)
        if there:
            self.model_seen = time.time()
        return there

    # -- the child --------------------------------------------------------

    def _launch(self, turn: Job) -> None:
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
            if self.current is not None:
                self._count(self.current, outcome)
        else:
            outcome = "crashed"
            if self.current is not None:
                self._not_run(self.current, outcome, f"exit {self.child.returncode}")
        if self.current is not None and not self.current.variant:
            self.recent.append(outcome in ("ran", LOOP))  # a loop is the model's doing
        self.child = self.current = None
        if self.recent.count(False) >= MAX_FAILED:
            self.stop_reason = f"{self.recent.count(False)} of the last {len(self.recent)} turns failed"

    def end(self) -> None:
        if self.child is not None:
            stop_child(self.child)
        for turn in [self.current, *self.waiting]:
            if turn is not None:
                self._not_run(turn, "dropped", STOPPED)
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
                "waiting_ids": [j.turn_id for j in self.waiting if not j.variant],
                "current": self.current.turn_id if self.current else None,
                "current_since": self.child_since if self.current else None,
                "counts": dict(self.counts),
                "versions": self.setup.versions,
            },
        )
        os.replace(tmp, self.home.state)


def launch(home: Home, turn: Job, **options: Any) -> subprocess.Popen[bytes]:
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
        runner.catch_up()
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
        return "a batch is running; stop it first" if home.batch.exists() else "already running"
    home.batch.unlink(missing_ok=True)  # of one that was killed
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
    pid_file = home.batch if home.batch.exists() else home.state
    os.kill(json.loads(pid_file.read_text())["pid"], signal.SIGTERM)
    for _ in range(100):
        if not is_running(home):
            return "stopped"
        time.sleep(0.2)
    return "it is still running"
