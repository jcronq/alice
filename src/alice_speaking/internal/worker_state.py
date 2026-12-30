"""``inner/state/workers.json`` — what Speaking's background workers are doing.

Speaking's ``Agent``/``Task`` dispatches run as in-process sub-kernels
(``bg-<hex>`` handles, :meth:`SpeakingDaemon._dispatch_subagent`). They
are not SM tasks and not PRs-in-flight, so the status site's Overview
(and the console's Activity tab, which reads it) never saw them. This
module keeps one small JSON file the status site reads read-only:

.. code-block:: json

    {"version": 1, "updated_at": 1766300000.0, "pid": 123,
     "workers": [
       {"handle": "bg-…", "description": "…", "status": "running",
        "started_at": 1766299000.0, "steers": 1,
        "last_active_at": 1766299900.0,
        "progress": [{"at": 1766299800.0, "text": "The tests pass."}]},
       {"handle": "bg-…", "description": "…", "status": "finished",
        "outcome": "done", "started_at": …, "finished_at": …,
        "steers": 0, "pr_urls": ["https://github.com/jcronq/alice/pull/1"],
        "commit_sha": "abc123…"}
     ]}

Descriptions, timestamps, outcome, and the PR URLs / commit SHA parsed
from the worker's final report. Never the brief or the result text.
``progress`` holds the last few sentences a worker said between its steps,
only those that passed :meth:`.activity.ActivityTracker.journal_line`.

Every write goes ``tmp`` + :func:`os.replace` (a reader never sees a
torn file) and every public method swallows its own errors: a failed
write must never break dispatch or completion. All calls come from the
daemon's event loop, so they never interleave.
"""

from __future__ import annotations

import json
import logging
import os
import pathlib
import re
import time
import uuid
from typing import Any, Optional

log = logging.getLogger(__name__)

__all__ = ["WorkerStateFile", "extract_pr_refs", "RETAIN_FINISHED_SECONDS"]

VERSION = 1
#: Finished workers older than this are dropped on the next write.
RETAIN_FINISHED_SECONDS = 24 * 60 * 60
#: Bound the file even if something dispatches in a loop.
MAX_FINISHED = 200
_DESC_MAX = 300
#: Progress lines kept per job.
MAX_PROGRESS = 8

OUTCOME_DONE = "done"
OUTCOME_FAILED = "failed"
OUTCOME_CANCELLED = "cancelled"
#: A restart of the daemon ended it, and nobody has decided that.
OUTCOME_CUT_OFF = "cut_off"

_PR_URL_RE = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/pull/\d+")
_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")


def extract_pr_refs(result_text: str) -> dict[str, Any]:
    """PR URLs + commit SHA from a worker's final text.

    Prefers the trailing REQUIRED-REPORT block (``pr_url`` /
    ``commit_sha``); falls back to any GitHub PR URLs in the text.
    Returns ``{"pr_urls": [...], "commit_sha": str|None}``.
    """
    text = result_text or ""
    urls: list[str] = []
    sha: Optional[str] = None
    try:
        from alice_speaking.worker_report import parse_worker_report

        report = parse_worker_report(text) or {}
    except Exception:  # noqa: BLE001 — parsing is best-effort
        report = {}
    raw = report.get("pr_url") if isinstance(report, dict) else None
    for cand in raw if isinstance(raw, list) else [raw]:
        if isinstance(cand, str):
            m = _PR_URL_RE.search(cand)
            if m:
                urls.append(m.group(0))
    cand_sha = report.get("commit_sha") if isinstance(report, dict) else None
    if isinstance(cand_sha, str) and _SHA_RE.match(cand_sha.strip()):
        sha = cand_sha.strip()
    if not urls:
        urls = _PR_URL_RE.findall(text)
    seen: set[str] = set()
    uniq = [u for u in urls if not (u in seen or seen.add(u))]
    return {"pr_urls": uniq[:5], "commit_sha": sha}


class WorkerStateFile:
    """Read-modify-write of ``workers.json``; never raises."""

    def __init__(self, path: pathlib.Path, *, now=time.time) -> None:
        self.path = pathlib.Path(path)
        self._now = now

    # ------------------------------------------------------------------
    # io

    def read(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"version": VERSION, "workers": []}
        if not isinstance(data, dict) or not isinstance(data.get("workers"), list):
            return {"version": VERSION, "workers": []}
        data["workers"] = [w for w in data["workers"] if isinstance(w, dict) and w.get("handle")]
        return data

    def _write(self, data: dict[str, Any]) -> None:
        now = self._now()
        cutoff = now - RETAIN_FINISHED_SECONDS
        running = [w for w in data["workers"] if w.get("status") == "running"]
        finished = [
            w for w in data["workers"]
            if w.get("status") != "running" and float(w.get("finished_at") or 0) >= cutoff
        ]
        finished.sort(key=lambda w: float(w.get("finished_at") or 0), reverse=True)
        data = {
            "version": VERSION,
            "updated_at": now,
            "pid": os.getpid(),
            "workers": running + finished[:MAX_FINISHED],
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(f".{self.path.name}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.path)
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass

    def _mutate(self, what: str, handle: str, fn) -> None:
        try:
            data = self.read()
            fn(data["workers"])
            self._write(data)
        except Exception:  # noqa: BLE001 — never break dispatch/completion
            log.exception("workers.json %s failed for %s", what, handle)

    @staticmethod
    def _find(workers: list[dict], handle: str) -> Optional[dict]:
        for w in workers:
            if w.get("handle") == handle:
                return w
        return None

    # ------------------------------------------------------------------
    # lifecycle

    def start(self, handle: str, description: str, *, started_at: Optional[float] = None) -> None:
        def fn(workers: list[dict]) -> None:
            workers[:] = [w for w in workers if w.get("handle") != handle]
            workers.append({
                "handle": handle,
                "description": " ".join((description or "").split())[:_DESC_MAX],
                "status": "running",
                "started_at": started_at if started_at is not None else self._now(),
                "steers": 0,
            })

        self._mutate("start", handle, fn)

    def steer(self, handle: str) -> None:
        def fn(workers: list[dict]) -> None:
            w = self._find(workers, handle)
            if w is not None:
                w["steers"] = int(w.get("steers") or 0) + 1
                w["last_steer_at"] = self._now()

        self._mutate("steer", handle, fn)

    def active(self, handle: str, *, line: Optional[str] = None) -> None:
        """The job just did something; ``line``: a sentence fit to show."""
        def fn(workers: list[dict]) -> None:
            w = self._find(workers, handle)
            if w is None:
                return
            now = self._now()
            w["last_active_at"] = now
            said = w.get("progress") or []
            if line and not (said and said[-1].get("text") == line):
                w["progress"] = [*said, {"at": now, "text": line}][-MAX_PROGRESS:]

        self._mutate("active", handle, fn)

    def finish(self, handle: str, *, outcome: str, result_text: str = "",
               description: str = "", started_at: Optional[float] = None) -> None:
        refs = extract_pr_refs(result_text) if result_text else {"pr_urls": [], "commit_sha": None}

        def fn(workers: list[dict]) -> None:
            w = self._find(workers, handle)
            if w is None:  # start() write failed earlier — still record it
                w = {"handle": handle, "steers": 0,
                     "description": " ".join((description or "").split())[:_DESC_MAX],
                     "started_at": started_at}
                workers.append(w)
            w.update(status="finished", outcome=outcome, finished_at=self._now(),
                     pr_urls=refs["pr_urls"])
            if refs["commit_sha"]:
                w["commit_sha"] = refs["commit_sha"]

        self._mutate("finish", handle, fn)

    def mark_running_cut_off(self) -> None:
        """At daemon startup (before any dispatch): every ``running`` row
        died with the previous daemon — in-process workers can't outlive
        it. Close them as ``cut_off``. Not keyed on pid: container
        restarts reuse pids."""

        def fn(workers: list[dict]) -> None:
            for w in workers:
                if w.get("status") == "running":
                    w.update(status="finished", outcome=OUTCOME_CUT_OFF,
                             finished_at=self._now(), pr_urls=w.get("pr_urls") or [],
                             note="interrupted by a Speaking restart")

        self._mutate("startup-sweep", "*", fn)
