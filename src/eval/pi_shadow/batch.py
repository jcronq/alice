"""Claude Code with pi's model on the turns pi has had, one after another.

It has the shadow's lock while it runs, so the live shadow can't start: the two
would push each other's session out of the model's memory. What is done has a
record, so it can be stopped at any time (``alice-shadow stop``, Ctrl-C, or a
kill) and goes on from there; a turn that was cut off is done again.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import pathlib
import shutil
import signal
import subprocess
import sys
import time
from typing import Any, Iterator, Optional

from . import claude, runner
from .compare import latest
from .events import Turn, read_since
from .harness import write_json
from .home import EVENT_LOG, Home, Setup, prepare

MAX_FAILED = 3  # in a row
_EARLIER_S = 6 * 3600  # a turn may have begun long before its record says


def left(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """pi's turns without an answer of Claude Code's, session by session: the
    next turn of the same session finds most of it in the model's cache."""
    last = latest(records)
    done = {r["turn_id"] for r in last if r.get("variant") == claude.VARIANT and r["outcome"] == "ran"}
    turns = [r for r in last if not r.get("variant") and r["outcome"] == "ran" and r["turn_id"] not in done]
    began: dict[str, float] = {}
    for r in turns:
        began[r["session_id"]] = min(r["at"], began.get(r["session_id"], r["at"]))
    return sorted(turns, key=lambda r: (began[r["session_id"]], r["at"]))


def why_not(home: Home, setup: Setup) -> str:
    """What would make the live shadow stop as well."""
    if runner.memory_gb() < runner.MIN_MEMORY_GB:
        return "memory is short"
    if shutil.disk_usage(home.base).free / 1e9 < runner.MIN_DISK_GB:
        return "the disk is nearly full"
    return "" if runner.model_there(setup.model_url) else "the model doesn't answer"


@contextlib.contextmanager
def holding(home: Home) -> Iterator[bool]:
    """The shadow's lock, and a note for ``stop`` and ``status``."""
    home.make()
    with home.lock.open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            home.batch.unlink(missing_ok=True)


def run(home: Home, *, last: Optional[int] = None, log: pathlib.Path = EVENT_LOG, setup: Optional[Setup] = None) -> int:
    with holding(home) as ours:
        if not ours:
            print("something else is running: alice-shadow stop", file=sys.stderr)
            return 1
        return _run(home, last, log, setup or prepare(home))


def _run(home: Home, last: Optional[int], log: pathlib.Path, setup: Setup) -> int:
    todo = left(list(home.records()))
    todo = todo[-last:] if last else todo
    if not todo:
        print("nothing left to do")
        return 0
    since = min(r["at"] for r in todo) - _EARLIER_S
    turns = {j.turn_id: j for j in read_since(log, setup.reader(), since) if isinstance(j, Turn)}
    claude.freeze(home, setup)
    child = None

    def stop(*_: Any) -> None:
        raise KeyboardInterrupt

    before = {s: signal.signal(s, stop) for s in (signal.SIGTERM, signal.SIGINT)}
    began, failed, n = time.time(), 0, 0
    try:
        for n, old in enumerate(todo, 1):
            write_json(home.batch, {"pid": os.getpid(), "turn": old["turn_id"], "number": n, "of": len(todo), "began": began})
            if why := why_not(home, setup):
                print(f"stopped: {why}; {len(todo) - n + 1} turns left")
                return 1
            turn = turns.get(old["turn_id"])
            if turn is None:
                print(f"{n}/{len(todo)} {old['turn_id']} is not in the event log any more", flush=True)
                continue
            child = runner.launch(home, turn, harness=claude.VARIANT, variant=claude.VARIANT)
            child.wait(timeout=runner.KILL_AFTER_S)
            record = runner.last_record(home)
            ours = record is not None and record["turn_id"] == turn.turn_id and record["variant"] == claude.VARIANT
            outcome = f"{record['outcome']} {record['error'][:100]}" if ours and record else "crashed"
            child = None
            print(f"{n}/{len(todo)} {turn.turn_id} {outcome.strip()}, {(time.time() - began) / 60:.0f} min in all", flush=True)
            failed = 0 if outcome.startswith("ran") else failed + 1
            if failed >= MAX_FAILED:
                print(f"stopped: {failed} turns in a row failed; see {home.log}")
                return 1
    except (KeyboardInterrupt, subprocess.TimeoutExpired) as exc:
        why = "a turn did not end" if isinstance(exc, subprocess.TimeoutExpired) else "by hand"
        print(f"stopped: {why}; the same command goes on from here")
        return 1
    finally:
        if child is not None:
            runner.stop_child(child)
        for s, handler in before.items():
            signal.signal(s, handler)
        shutil.rmtree(home.run, ignore_errors=True)
    print("done; see alice-shadow compare")
    return 0
