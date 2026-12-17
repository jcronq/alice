"""Display-log side of chat rewind / edit / delete.

The ``<alice-chat>`` component's history lives in a JSONL display log
owned by the host (status-site ``.chat.jsonl``; alice-console podman-exec
``chat-podman.jsonl``). The model's copy lives in the speaking daemon's
session, mutated via ``POST /api/viewer-chat/context`` (see
``src/alice_speaking/context_rewind.py``). The daemon returns a *plan*
in display-row indexes; these helpers locate the target row, build the
row window the daemon maps to turns, and apply the plan to the log.

Pure stdlib; shared by status-site and alice-console so both hosts
apply identical display semantics.
"""

from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path
from typing import Any, Optional

# Rows before the target the daemon needs to see (mid-turn steers can
# put an earlier Jason row in the target's turn).
LOOKBACK = 50
ACTIONS = ("preview", "rewind", "edit", "delete", "restore")
MAX_EDIT_CHARS = 20000


class HistoryOpError(Exception):
    def __init__(self, status: int, msg: str) -> None:
        super().__init__(msg)
        self.status = status
        self.msg = msg


def read_rows(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    out: list[dict] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def _norm_from(v: Any) -> str:
    v = str(v or "").lower()
    return "jason" if v in ("jason", "user") else "alice"


def find_target(rows: list[dict], target: Any) -> int:
    """Index of the row ``target`` names: by ``id``, else ``client_id``,
    else ``from`` + ``at`` (+ ``text`` when given; newest match wins)."""
    if not isinstance(target, dict):
        raise HistoryOpError(400, "target must be an object")
    tid = str(target.get("id") or "")
    if tid and not tid.startswith("local:"):
        for i, r in enumerate(rows):
            if str(r.get("id") or "") == tid:
                return i
    cid = str(target.get("client_id") or "")
    if cid:
        for i in range(len(rows) - 1, -1, -1):
            if str(rows[i].get("client_id") or "") == cid:
                return i
    at = str(target.get("at") or "")
    frm = _norm_from(target.get("from"))
    text = target.get("text")
    for i in range(len(rows) - 1, -1, -1):
        r = rows[i]
        if str(r.get("at") or "") != at or _norm_from(r.get("from")) != frm:
            continue
        if isinstance(text, str) and text.strip() and str(r.get("text") or "").strip() != text.strip():
            continue
        return i
    raise HistoryOpError(404, "message not found (it may already have been removed)")


def daemon_window(rows: list[dict], index: int) -> tuple[int, list[dict]]:
    """``(offset, rows)`` to send the daemon: from ``LOOKBACK`` rows
    before the target to the end, trimmed to the fields it maps on."""
    offset = max(0, index - LOOKBACK)
    return offset, [
        {"from": _norm_from(r.get("from")), "at": r.get("at") or "", "text": r.get("text") or ""}
        for r in rows[offset:]
    ]


def apply_plan(rows: list[dict], plan: dict, offset: int, text: Optional[str]) -> list[dict]:
    """New display rows after applying the daemon's ``plan``."""
    out = [dict(r) for r in rows]
    rep = plan.get("display_replace")
    if rep is not None:
        i = offset + int(rep)
        out[i]["text"] = text or ""
        out[i]["edited_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    dele = plan.get("display_delete")
    drop = plan.get("display_drop_from")
    if drop is not None:
        out = out[: offset + int(drop)]
    if dele is not None:
        i = offset + int(dele)
        if i < len(out):
            del out[i]
    return out


def write_rows(path: Path, rows: list[dict], backup: Path) -> None:
    """Atomically replace the display log, keeping a one-deep backup."""
    if path.is_file():
        shutil.copy2(path, backup)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}-{time.time_ns()}")
    tmp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    os.replace(tmp, path)


def restore_rows(path: Path, backup: Path) -> bool:
    if not backup.is_file():
        return False
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}-{time.time_ns()}")
    shutil.copy2(backup, tmp)
    os.replace(tmp, path)
    return True


def window(log_path: Path, target: Any) -> dict:
    """Locate ``target`` and return the row window the daemon maps on."""
    rows = read_rows(log_path)
    index = find_target(rows, target)
    offset, win = daemon_window(rows, index)
    return {"index": index, "offset": offset, "rows": win, "count": len(rows)}


def apply(
    log_path: Path,
    backup_path: Path,
    *,
    plan: dict,
    offset: int,
    index: int,
    count: int,
    text: Optional[str],
) -> dict:
    """Apply a daemon plan to the display log. Refuses (409) if the log
    changed since :func:`window` (row count or target row moved), so a
    row that landed in between is never silently dropped."""
    rows = read_rows(log_path)
    if len(rows) != count:
        raise HistoryOpError(409, "chat changed while rewinding; try again")
    new_rows = apply_plan(rows, plan, offset, text)
    write_rows(log_path, new_rows, backup_path)
    return {"display_rows_before": len(rows), "display_rows_after": len(new_rows)}


class LocalDisplay:
    """Display log on this host's disk (podman-exec console, status-site)."""

    def __init__(self, log_path: Path, backup_path: Path) -> None:
        self.log_path = Path(log_path)
        self.backup_path = Path(backup_path)

    def window(self, target: Any) -> dict:
        return window(self.log_path, target)

    def apply(self, **kw: Any) -> dict:
        return apply(self.log_path, self.backup_path, **kw)

    def restore(self) -> bool:
        return restore_rows(self.log_path, self.backup_path)


def run(*, display: Any, body: dict, call_daemon) -> dict:
    """Execute one mutate request end to end.

    ``display`` exposes ``window(target)`` / ``apply(**kw)`` /
    ``restore()`` (:class:`LocalDisplay` or a remote proxy);
    ``call_daemon(payload) -> (status, dict)``. Order: locate rows →
    daemon mutates the model's session (refusing mid-turn) → display
    applies the same plan; a display failure rolls the daemon back.
    Raises :class:`HistoryOpError`.
    """
    action = str(body.get("action") or "")
    if action not in ACTIONS:
        raise HistoryOpError(400, f"unknown action {action!r}")
    if action == "restore":
        status, resp = call_daemon({"action": "restore"})
        if status != 200:
            raise HistoryOpError(status, resp.get("error") or "restore failed")
        display.restore()
        return {"ok": True, "restored": True, "session_id": resp.get("session_id")}

    op = str(body.get("op") or action)
    text = body.get("text")
    if text is not None:
        text = str(text).strip()[:MAX_EDIT_CHARS]
    win = display.window(body.get("target"))
    payload: dict[str, Any] = {
        "rows": win["rows"],
        "target": win["index"] - win["offset"],
        "text": text,
    }
    if action == "preview":
        payload.update({"action": "preview", "op": op})
    else:
        payload["action"] = action
    status, resp = call_daemon(payload)
    if status != 200:
        raise HistoryOpError(status, resp.get("error") or f"daemon returned {status}")
    plan = resp.get("plan") or {}
    out: dict[str, Any] = {
        "ok": True,
        "action": action,
        "plan": plan,
        "resend": bool(plan.get("resend")),
    }
    if action == "preview":
        out["busy"] = bool(resp.get("busy"))
        rows_after = len(apply_plan([{}] * win["count"], plan, win["offset"], text))
        out["display_rows_dropped"] = win["count"] - rows_after
        return out
    try:
        out.update(
            display.apply(
                plan=plan,
                offset=win["offset"],
                index=win["index"],
                count=win["count"],
                text=text,
            )
        )
    except Exception as exc:
        call_daemon({"action": "restore"})
        if isinstance(exc, HistoryOpError):
            raise
        raise HistoryOpError(500, f"display update failed: {exc}") from exc
    for k in ("session_before", "session_after", "message_count_before", "message_count_after"):
        out[k] = resp.get(k)
    return out


__all__ = [
    "HistoryOpError",
    "LocalDisplay",
    "apply",
    "window",
    "apply_plan",
    "daemon_window",
    "find_target",
    "read_rows",
    "restore_rows",
    "run",
    "write_rows",
]
