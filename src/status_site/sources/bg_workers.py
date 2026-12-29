"""Speaking's in-process background workers (``bg-<hex>`` handles).

Speaking writes ``~/alice-mind/inner/state/workers.json``
(:mod:`alice_speaking.internal.worker_state`); this container mounts
``inner/state`` read-only at ``/srv/state`` (the same mount the DB
readers use), so the file is found next to ``ALICE_STATE_DB_PATH``.

* :func:`running` → ``in_flight.workers``
* :func:`finished_today` → ``done_today.workers``

Description, timestamps, outcome, PR links, and what the job last said in
plain words (``progress``, filtered by the writer). Stdlib only.
"""

from __future__ import annotations

import json
import os
from datetime import date, datetime
from pathlib import Path
from typing import Any

FILE_NAME = "workers.json"


def default_path() -> Path:
    explicit = os.environ.get("ALICE_WORKERS_FILE")
    if explicit:
        return Path(explicit)
    db = os.environ.get("ALICE_STATE_DB_PATH")
    if db:
        return Path(db).parent / FILE_NAME
    mind = os.environ.get("ALICE_MIND", os.path.expanduser("~/alice-mind"))
    return Path(mind) / "inner" / "state" / FILE_NAME


def read(path: Path | None = None) -> list[dict[str, Any]]:
    try:
        data = json.loads((path or default_path()).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    rows = data.get("workers") if isinstance(data, dict) else None
    return [w for w in rows or [] if isinstance(w, dict) and w.get("handle")]


def _num(v: Any) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _pr_links(w: dict) -> list[dict[str, str]]:
    out = []
    for url in w.get("pr_urls") or []:
        if not isinstance(url, str) or not url.startswith("https://github.com/"):
            continue
        parts = url.rstrip("/").split("/")
        # https://github.com/<owner>/<repo>/pull/<n>
        label = f"{parts[4]}#{parts[6]}" if len(parts) >= 7 else url
        out.append({"url": url, "label": label, "repo": "/".join(parts[3:5])})
    return out


def _trace(w: dict) -> dict[str, Any]:
    """The readable trace of a job, newest first."""
    said = []
    for p in w.get("progress") or []:
        at = _num(p.get("at")) if isinstance(p, dict) else None
        if at is not None and p.get("text"):
            said.append({"at": at, "text": str(p["text"])})
    return {"progress": said[::-1], "last_active_at": _num(w.get("last_active_at"))}


def running(rows: list[dict]) -> list[dict[str, Any]]:
    """Running rows. No age field on purpose: the section payload must be
    stable between ticks or the SSE broadcaster re-sends it every second;
    readers compute age from ``started_at``."""
    out = []
    for w in rows:
        if w.get("status") != "running":
            continue
        started = _num(w.get("started_at"))
        out.append({
            "handle": str(w["handle"]),
            "title": str(w.get("description") or "").strip() or "Background task",
            "started_at": started,
            "steers": int(w.get("steers") or 0),
            **_trace(w),
        })
    out.sort(key=lambda r: r["started_at"] or 0)
    return out


def finished_today(rows: list[dict], *, today: date) -> list[dict[str, Any]]:
    out = []
    for w in rows:
        if w.get("status") == "running":
            continue
        fin = _num(w.get("finished_at"))
        if fin is None or datetime.fromtimestamp(fin).astimezone().date() != today:
            continue
        started = _num(w.get("started_at"))
        out.append({
            "handle": str(w["handle"]),
            "title": str(w.get("description") or "").strip() or "Background task",
            "outcome": str(w.get("outcome") or "done"),
            "started_at": started,
            "finished_at": fin,
            "duration_seconds": int(fin - started) if started else None,
            "prs": _pr_links(w),
            "commit_sha": str(w.get("commit_sha") or ""),
            **_trace(w),
        })
    out.sort(key=lambda r: r["finished_at"], reverse=True)
    return out
