"""End the tasks that only mirror a background job when the job is over.

Every job Speaking starts is written down twice: the daemon logs its own start
row (``bg-…`` handle) and the PreToolUse hook registers a task, tagged
``auto-registered``, with a second row that carries the task id. Both rows land
in ``alice-task-dispatch.jsonl``; the daemon's row names the tool call
(``tool_use_id``) that the hook's row is keyed by, and that ties them together.

* :func:`close_ended` is what the daemon runs when a job ends and when it
  starts. It never touches a task from before the exact link existed.
* ``python -m alice_forge.job_tasks`` (``bin/task-close-ended-jobs``) goes over
  the older ones too. It changes nothing without ``--apply``.

``done``: the job finished, with or without a pull request. ``rejected``: it
failed, was stopped, or nothing says how it ended.
"""

from __future__ import annotations

import argparse
import json
import logging
import pathlib
import sys
from dataclasses import dataclass
from typing import Any, Iterable, Optional, Sequence

from .task_store import (
    JOB_OPEN_STATES,
    JOB_TAG,
    REQUEST_TAG,
    TaskStore,
    TaskStoreError,
    default_root,
)

log = logging.getLogger(__name__)

START_LOG = pathlib.Path("/state/worker/alice-task-dispatch.jsonl")
STOP_LOG = pathlib.Path("/state/worker/alice-subagent-stop.jsonl")

#: The hook and the daemon handle the same tool call at the same moment (at
#: most a second apart in the logs so far). Older rows have no other link.
TWIN_SECONDS = 5.0

_ENDINGS = {
    "done": ("done", "Job finished"),
    "failed": ("rejected", "Job failed"),
    "cancelled": ("rejected", "Job was stopped"),
    "cut_off": ("rejected", "A restart cut the job off"),
    None: ("rejected", "Job is over; how it ended was not recorded"),
}


@dataclass(frozen=True)
class Ended:
    """A task to close, with why its job counts as over."""

    task_id: str
    outcome: Optional[str]  # done | failed | cancelled | None: not recorded
    evidence: str
    pr_url: Optional[str] = None


def read_rows(path: pathlib.Path) -> list[dict[str, Any]]:
    """A jsonl log with its ``.1`` rotation, oldest first; bad lines skipped."""
    out: list[dict[str, Any]] = []
    for p in (path.with_suffix(path.suffix + ".1"), path):
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                out.append(row)
    return out


def _ts(row: dict[str, Any]) -> float:
    try:
        return float(row.get("ts") or 0)
    except (TypeError, ValueError):
        return 0.0


def link_jobs(rows: Iterable[dict[str, Any]], *, guess: bool) -> dict[str, str]:
    """``{hook row's tool_call_id: job handle}``.

    ``guess``: where the exact link is missing, take the daemon's row with
    the same description written within :data:`TWIN_SECONDS`, if only one is.
    """
    rows = list(rows)
    jobs = [r for r in rows if r.get("handle")]
    links = {str(r["tool_use_id"]): str(r["handle"]) for r in jobs if r.get("tool_use_id")}
    if guess:
        for r in rows:
            call = str(r.get("tool_call_id") or "")
            if r.get("handle") or not call or call in links:
                continue
            twins = {
                str(j["handle"]) for j in jobs
                if not j.get("tool_use_id")
                and j.get("description") == r.get("description")
                and abs(_ts(j) - _ts(r)) <= TWIN_SECONDS
            }
            if len(twins) == 1:
                links[call] = twins.pop()
    return links


def make_neutral(tasks_root: pathlib.Path, tool_use_id: str, name: str, *, start_log: pathlib.Path = START_LOG) -> bool:
    """The hook's task for this tool call, and its row in the log, get ``name`` instead of what the job
    was called: it was begun in a private conversation. ``False``: the hook hasn't written its row yet."""
    try:
        with start_log.open("r+b") as fh:
            at, found = 0, None
            for line in fh:
                if tool_use_id.encode() in line:
                    try:
                        row = json.loads(line)
                    except ValueError:
                        row = {}
                    if row.get("tool_call_id") == tool_use_id and row.get("task_id") and not row.get("handle"):
                        found = at, len(line), row
                at += len(line)
            if found is None:
                return False
            at, size, row = found
            row |= {"tags": [JOB_TAG], "description": name, "title": name}
            new = json.dumps(row).encode()
            if len(new) >= size:                 # it had a shorter name than that
                new = json.dumps(row | {"tags": [], "description": "", "title": ""}).encode()
            # In place and of the same length: others append to this file meanwhile.
            if len(new) < size:                  # else there was no name to take out
                fh.seek(at)
                fh.write(new.ljust(size - 1) + b"\n")
    except FileNotFoundError:
        return False
    TaskStore(tasks_root).rename(str(row["task_id"]), name, tags=[JOB_TAG])
    return True


def open_job_tasks(store: TaskStore) -> list[dict[str, Any]]:
    return [
        t for t in store.list(tag=JOB_TAG)
        if t.get("status") in JOB_OPEN_STATES and REQUEST_TAG not in (t.get("tags") or [])
    ]


def _by_stop_row(task_id: str, stop: dict[str, Any]) -> Ended:
    outcome = {"ok": "done", "error": "failed", "timeout": "failed", "cut_off": "cut_off"}.get(str(stop.get("exit_status")))
    return Ended(task_id, outcome, "the job wrote that it ended")


def _of_job(task_id: str, handle: str, workers: dict[str, dict], stops: dict[str, dict]) -> Optional[Ended]:
    """How ``handle`` ended; ``None`` while it runs."""
    w = workers.get(handle)
    if w is not None:
        if w.get("status") == "running":
            return None
        outcome = w.get("outcome") if w.get("outcome") in _ENDINGS else None
        pr = next((u for u in w.get("pr_urls") or [] if isinstance(u, str)), None)
        return Ended(task_id, outcome, "the job list says it ended", pr)
    stop = stops.get(handle)
    if stop is not None:
        return _by_stop_row(task_id, stop)
    return Ended(task_id, None, "not among the running jobs, and no end was written")


def find_ended(
    tasks: Iterable[dict[str, Any]],
    *,
    starts: Sequence[dict[str, Any]],
    stops: Iterable[dict[str, Any]],
    workers: Iterable[dict[str, Any]],
    guess: bool = False,
) -> tuple[list[Ended], list[tuple[str, str]]]:
    """``(tasks whose job is over, [(task id, why it stays open)])``.

    ``workers`` is the job list of the running daemon (``workers.json``): a job
    missing there isn't running, because jobs live inside the daemon.
    """
    links = link_jobs(starts, guess=guess)
    by_handle = {str(w.get("handle")): w for w in workers}
    by_call = {str(s.get("tool_call_id")): s for s in stops}
    calls = {str(r["task_id"]): r for r in starts if r.get("task_id") and not r.get("handle")}
    # Without guessing, nothing from before the first exact link is judged.
    since = 0.0 if guess else min((_ts(r) for r in starts if r.get("tool_use_id")), default=float("inf"))
    ended: list[Ended] = []
    kept: list[tuple[str, str]] = []
    for t in tasks:
        tid = str(t.get("id"))
        row = calls.get(tid)
        if row is None:
            kept.append((tid, "no start written down for it"))
            continue
        call = str(row.get("tool_call_id") or "")
        handle = links.get(call)
        if handle is None and _ts(row) < since:
            kept.append((tid, "from before jobs and tasks were tied together"))
            continue
        if handle is not None:
            end = _of_job(tid, handle, by_handle, by_call)
            if end is None:
                kept.append((tid, "its job is running"))
            else:
                ended.append(end)
        elif (by_call.get(call) or {}).get("event") == "subagent_stop":
            # Not one of the daemon's jobs: a helper that ran inside a session.
            ended.append(_by_stop_row(tid, by_call[call]))
        elif guess and (by_call.get(call) or {}).get("reaped_reason") == "host_reboot":
            ended.append(Ended(tid, None, "the machine restarted since it began"))
        else:
            # A session_end row proves nothing: it is written at the end of the
            # turn that started the job, while the job goes on.
            kept.append((tid, "can't tell which job it belongs to"))
    return ended, kept


def close(store: TaskStore, ended: Iterable[Ended]) -> list[str]:
    closed = []
    for e in ended:
        status, reason = _ENDINGS[e.outcome]
        if status == "done" and not e.pr_url:
            reason += ", no pull request"
        try:
            if store.job_close(e.task_id, outcome=status, reason=reason, merge_ref=e.pr_url):
                closed.append(e.task_id)
        except (TaskStoreError, OSError):
            log.exception("closing the task of an ended job failed: %s", e.task_id)
    return closed


def close_ended(
    tasks_root: pathlib.Path,
    workers: Iterable[dict[str, Any]],
    *,
    start_log: pathlib.Path = START_LOG,
    stop_log: pathlib.Path = STOP_LOG,
) -> list[str]:
    """Close every open job task whose job is over, by exact link only."""
    store = TaskStore(tasks_root)
    if not store.index_path.is_file():
        return []
    tasks = open_job_tasks(store)
    if not tasks:
        return []
    ended, _ = find_ended(
        tasks, starts=read_rows(start_log), stops=read_rows(stop_log), workers=workers
    )
    return close(store, ended)


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(
        prog="task-close-ended-jobs",
        description="List (or with --apply close) automatically registered "
        "tasks whose background job is over. Other tasks are never touched.",
    )
    p.add_argument("--apply", action="store_true", help="Really close them. Default: only list.")
    p.add_argument("--root", type=pathlib.Path, default=None, help="Task store (default: the usual one).")
    p.add_argument("--workers", type=pathlib.Path, default=None, help="Job list (default: <mind>/inner/state/workers.json).")
    p.add_argument("--start-log", type=pathlib.Path, default=START_LOG)
    p.add_argument("--stop-log", type=pathlib.Path, default=STOP_LOG)
    args = p.parse_args(argv)
    root = args.root or default_root()
    workers_file = args.workers or root.parent / "state" / "workers.json"
    try:
        workers = json.loads(workers_file.read_text(encoding="utf-8"))["workers"]
    except (OSError, ValueError, KeyError, TypeError):
        print(f"can't read the job list {workers_file}: without it a running job looks ended", file=sys.stderr)
        return 2
    store = TaskStore(root)
    tasks = open_job_tasks(store)
    ended, kept = find_ended(
        tasks, starts=read_rows(args.start_log), stops=read_rows(args.stop_log),
        workers=workers, guess=True,
    )
    by_id = {t["id"]: t for t in tasks}

    def show(tid: str, note: str) -> None:
        t = by_id[tid]
        print(f"  {tid}  {str(t.get('updated'))[:10]}  {t.get('title', '')}  ({note})")

    print(f"{'Closing' if args.apply else 'Would close'}: {len(ended)}")
    for e in ended:
        show(e.task_id, f"{_ENDINGS[e.outcome][0]}: {e.evidence}")
    print(f"Stay open: {len(kept)}")
    for tid, why in kept:
        show(tid, why)
    others = [t for t in store.list(status="building") if t["id"] not in by_id]
    print(f"Not registered automatically, still \"building\" (never touched here): {len(others)}")
    for t in others:
        print(f"  {t['id']}  {str(t.get('updated'))[:10]}  {t.get('title', '')}  [{', '.join(t.get('tags') or [])}]")
    if args.apply:
        print(f"Closed: {len(close(store, ended))}")
    else:
        print("Nothing was changed. --apply closes the first list.")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
