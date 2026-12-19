"""Thinking + tool-call trace sidecar for Chat-tab turns (owner only).

The owner's alice-console renders a collapsible "Thinking · N steps"
block per turn (jcronq/alice#992). On the CLI transport the daemon
streams the trace straight down the socket; status-chat surface turns
(the Chat tab, and alice-console in ``statussite`` mode) have no socket,
so the speaking daemon appends the same redacted, truncated steps to
``$STATUS_DIR/.chat-trace.jsonl`` instead and the console tails it.

Why a separate sidecar: ``.chat.jsonl`` feeds the next surface prompt's
"recent chat" tail and context rewind/edit; ``.chat-status.jsonl`` is
served by status-site's (LAN-open) page. Thinking text must reach
neither the model nor any other viewer, so it gets its own file that
status-site never reads. Off unless ``speaking.status_chat_trace`` is
true in alice.config.json.

Row shapes (one JSON object per line, all carry ``turn_id``):

``{"kind": "begin", "turn_id", "at", "message_at"}``
    turn started; ``message_at`` is the Chat-tab message it answers
    (the console anchors the block right below it).
``{"kind": "step", "turn_id", "step": {id, kind, state, ...}}``
    whole state of one step (upsert by ``step.id``), as emitted by
    :class:`alice_speaking.pipeline.drafts.DraftStreamer` trace mode.
``{"kind": "append", "turn_id", "id", "text"}``
    a thinking step grew: append ``text`` to its ``text`` (keeps the
    file small while reasoning streams; everything else unchanged).
``{"kind": "end", "turn_id", "at", "outcome"}``
    turn over (``ok`` / ``error``).

Stdlib only: imported by the daemon, mirrored by the console reader.
Never raises on the write side.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any

TRACE_FILE = ".chat-trace.jsonl"
# Compact once the file grows past this; keep the newest turns.
MAX_BYTES = 4 * 1024 * 1024
KEEP_TURNS = 300
# An unfinished turn (daemon died mid-turn) stops counting as live.
STALE_AFTER_SECONDS = 3600


def trace_path(status_dir: Path) -> Path:
    return Path(status_dir) / TRACE_FILE


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


# ─── read side (fold) ────────────────────────────────────────────────


def parse_rows(text: str) -> list[dict]:
    rows = []
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("turn_id"):
            rows.append(row)
    return rows


def fold(rows: list[dict], turns: dict[str, dict] | None = None) -> dict[str, dict]:
    """Fold sidecar rows into ``turn_id -> turn``; ``turns`` is updated
    in place when given (incremental tailing)."""
    turns = {} if turns is None else turns
    for r in rows:
        tid = str(r["turn_id"])
        t = turns.setdefault(
            tid, {"turn_id": tid, "at": r.get("at") or "", "message_at": "",
                  "steps": {}, "done": False, "outcome": None, "ended_at": None},
        )
        kind = r.get("kind")
        if kind == "begin":
            t["at"] = r.get("at") or t["at"]
            t["message_at"] = str(r.get("message_at") or "")
        elif kind == "step":
            step = r.get("step")
            if isinstance(step, dict) and step.get("id"):
                t["steps"][str(step["id"])] = dict(step)
        elif kind == "append":
            step = t["steps"].get(str(r.get("id")))
            if step is not None:
                step["text"] = str(step.get("text") or "") + str(r.get("text") or "")
        elif kind == "end":
            t["done"] = True
            t["outcome"] = r.get("outcome") or "ok"
            t["ended_at"] = r.get("at")
    return turns


def read_turns(status_dir: Path) -> dict[str, dict]:
    p = trace_path(status_dir)
    try:
        return fold(parse_rows(p.read_text(encoding="utf-8", errors="replace")))
    except OSError:
        return {}


# ─── write side (speaking daemon) ────────────────────────────────────


class ChatTraceWriter:
    """Appends one status-chat turn's trace steps. Never raises.

    Its :meth:`push` has the ``(channel, event)`` signature of a
    transport's ``push_lifecycle_event`` so a trace-mode
    :class:`DraftStreamer` can drive it directly; only ``trace`` events
    are kept (drafts / activity have nowhere to go on this path).
    """

    def __init__(self, status_dir: Path, turn_id: str, message_at: str = "") -> None:
        self._path = trace_path(status_dir)
        self.turn_id = turn_id
        self.message_at = message_at
        self._last: dict[str, dict] = {}

    def _write(self, kind: str, **fields: Any) -> None:
        row = {"kind": kind, "turn_id": self.turn_id, **fields}
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with open(self._path, "a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        except OSError:
            pass  # observability only; never break the turn

    def begin(self) -> None:
        self._write("begin", at=now_iso(), message_at=self.message_at)

    async def push(self, _channel: Any, event: dict) -> None:
        if not isinstance(event, dict) or event.get("type") != "trace":
            return
        step = event.get("step")
        if not isinstance(step, dict) or not step.get("id"):
            return
        sid = str(step["id"])
        prev = self._last.get(sid)
        self._last[sid] = dict(step)
        if prev is not None:
            old, new = str(prev.get("text") or ""), str(step.get("text") or "")
            same_rest = {k: v for k, v in prev.items() if k != "text"} == {
                k: v for k, v in step.items() if k != "text"
            }
            if same_rest and new.startswith(old):
                if len(new) > len(old):
                    self._write("append", id=sid, text=new[len(old):])
                return
        self._write("step", step=dict(step))

    def end(self, error: str | None = None) -> None:
        self._write("end", at=now_iso(), outcome="error" if error else "ok")
        compact(self._path)


def compact(path: Path, max_bytes: int = MAX_BYTES, keep: int = KEEP_TURNS) -> bool:
    """Rewrite the sidecar as one ``step`` row per step for the newest
    ``keep`` turns once it is larger than ``max_bytes``. Atomic
    (tmp + rename); readers detect the new inode and re-read."""
    try:
        if path.stat().st_size <= max_bytes:
            return False
        turns = fold(parse_rows(path.read_text(encoding="utf-8", errors="replace")))
        lines = []
        for t in list(turns.values())[-keep:]:
            tid = t["turn_id"]
            lines.append({"kind": "begin", "turn_id": tid, "at": t["at"],
                          "message_at": t["message_at"]})
            lines += [{"kind": "step", "turn_id": tid, "step": s} for s in t["steps"].values()]
            if t["done"]:
                lines.append({"kind": "end", "turn_id": tid, "at": t["ended_at"],
                              "outcome": t["outcome"]})
        tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
        tmp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in lines),
                       encoding="utf-8")
        tmp.replace(path)
        return True
    except OSError:
        return False
