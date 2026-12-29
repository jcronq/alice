"""What the owner asked for, for the top of the console's Activity page.

A request is a task tagged ``asked-by-jason`` in the store Alice already keeps
(``task request add / move / note``, :mod:`alice_forge.task_cli`). Its status
says where it stands; ``request.jsonl`` beside its ``task.yaml`` holds his
words, what he will have, what is left, and one line per step.

* draft, selected → ``not_started``
* building → ``working`` while one of its jobs runs, else ``paused``
* blocked → ``paused``
* reviewing, validating → ``written`` (exists, isn't in use yet)
* done → ``live``, shown for a day; rejected → not shown

Times are epoch seconds and nothing here is an age, so the payload only changes
when something happened. Stdlib only.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

TAG = "asked-by-jason"
SHOW_LIVE_S = 24 * 3600
MAX_STEPS = 8

_ORDER = {"working": 0, "paused": 1, "written": 2, "not_started": 3, "live": 4}
_STATE = {
    "draft": "not_started", "selected": "not_started", "building": "working",
    "blocked": "paused", "reviewing": "written", "review": "written",
    "validating": "written", "done": "live",
}
_JOB = re.compile(r"\bbg-[0-9a-f]{6,}\b")
_OFFSET = re.compile(r"([+-]\d{2})(\d{2})$")


def epoch(value: Any) -> float | None:
    """ISO time → epoch. Python 3.10 takes neither ``Z`` nor ``-0500``."""
    text = str(value or "").strip().replace("Z", "+00:00")
    try:
        at = datetime.fromisoformat(_OFFSET.sub(r"\1:\2", text))
    except ValueError:
        return None
    return (at if at.tzinfo else at.replace(tzinfo=timezone.utc)).timestamp()


def _rows(path: Path) -> list[dict[str, Any]]:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def _moves(transitions: list[dict]) -> list[dict[str, Any]]:
    """The store's transitions in his words. Their reasons are Alice's own
    notes and stay out."""
    out: list[dict[str, Any]] = []
    began = False
    for t in transitions:
        to = t.get("to")
        if to == "building":
            text = "Work went on" if began else "Work began"
            began = True
        else:
            text = {"draft": "You asked for it", "blocked": "Put on hold",
                    "reviewing": "Written, not live yet", "done": "Live"}.get(str(to), "")
        at = epoch(t.get("ts"))
        if text and at is not None:
            out.append({"at": at, "text": text})
    return out


def _request(entry: dict, task_dir: Path, running: set[str]) -> dict[str, Any]:
    notes = _rows(task_dir / "request.jsonl")
    transitions = _rows(task_dir / "transitions.jsonl")
    latest: dict[str, str] = {}
    jobs: list[str] = []
    links: list[str] = []
    steps = _moves(transitions)
    for t in transitions:
        jobs += _JOB.findall(str(t.get("reason") or ""))
    for n in notes:
        for key in ("words", "will_have", "left", "waits_for"):
            if isinstance(n.get(key), str):
                latest[key] = n[key].strip()
        if n.get("job"):
            jobs.append(str(n["job"]))
        link = n.get("link")
        if isinstance(link, str) and link.startswith("https://") and link not in links:
            links.append(link)
        at = epoch(n.get("ts"))
        if n.get("line") and at is not None:
            steps.append({"at": at, "text": str(n["line"])})
    jobs = list(dict.fromkeys(jobs))
    state = _STATE.get(str(entry.get("status")), "not_started")
    if state == "working" and not running.intersection(jobs):
        state = "paused"
    # Newest first; of two in the same second the later one written leads.
    steps = [s for _, s in sorted(enumerate(steps), key=lambda p: (p[1]["at"], p[0]), reverse=True)]
    began = [s["at"] for s in steps if s["text"] == "Work began"]
    return {
        "id": str(entry["id"]), "title": str(entry.get("title") or "").strip() or "A request",
        "state": state, "asked_at": epoch(entry.get("created")),
        "started_at": began[0] if began else None, "changed_at": epoch(entry.get("updated")),
        **{k: latest.get(k, "") for k in ("words", "will_have", "left", "waits_for")},
        "steps": steps[:MAX_STEPS], "links": links, "jobs": jobs,
    }


def collect(tasks_dir: Path, workers: Iterable[dict], *, now: float) -> list[dict[str, Any]]:
    """``workers``: rows of ``workers.json``, to tell which jobs run."""
    running = {str(w.get("handle")) for w in workers if w.get("status") == "running"}
    entries: dict[str, dict] = {}
    for e in _rows(tasks_dir / "index.jsonl"):
        if e.get("id"):
            entries[str(e["id"])] = e  # the last line of a task counts
    out = []
    for tid, e in entries.items():
        status = str(e.get("status"))
        if TAG not in (e.get("tags") or []) or status == "rejected":
            continue
        if status == "done" and now - (epoch(e.get("updated")) or 0) >= SHOW_LIVE_S:
            continue
        out.append(_request(e, tasks_dir / tid, running))
    out.sort(key=lambda r: (_ORDER[r["state"]], -(r["changed_at"] or 0), r["id"]))
    return out
