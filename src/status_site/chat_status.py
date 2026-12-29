"""Working-status rows for the Chat tab (issue #656).

While Alice handles a chat-origin turn, the speaking daemon appends one
JSONL row per lifecycle event to ``$STATUS_DIR/.chat-status.jsonl``:

* ``turn_start`` / ``turn_end`` bracket the turn,
* ``tool_start`` / ``tool_end`` (AG-UI TOOL_CALL_START / TOOL_CALL_END
  shape) carry one tool call each, joined by ``tool_use_id``.

The server folds those rows into one ``working-group`` thread row per
``turn_id`` and merges them into the chat messages by timestamp. The
sidecar keeps status noise out of ``.chat.jsonl`` (which feeds the
"recent chat" tail in the next surface prompt and the history trim).

Stdlib-only: imported by both the HTTP server and the speaking daemon.
"""

from __future__ import annotations

import json
import re
import shlex
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from status_site.jsonl_tail import tail_rows

ROLE = "alice-status"
VARIANT = "working-group"
STATUS_FILE = ".chat-status.jsonl"
WORKING_TEXT = "Working…"
DONE_TEXT = "Worked"
# A group whose turn_end never landed (daemon crash/restart) stops
# claiming to be active after this long.
STALE_AFTER_SECONDS = 3600
MAX_STATUS_ROWS = 2000
MAX_LABEL = 100

_READ_TOOLS = {"Read", "NotebookRead"}
_SEARCH_TOOLS = {"Grep", "Glob", "LS"}
_EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
_WORKER_TOOLS = {"Task", "Agent"}
_BASH_TOOLS = {"Bash"}
_GIT_READONLY = {
    "status", "diff", "log", "show", "branch", "rev-parse", "remote",
    "ls-files", "blame", "describe", "config",
}
_SIDE_EFFECT_PROGRAMS = {
    "git", "gh", "ssh", "scp", "rsync", "docker", "status-chat",
    "status-reply", "waiting-ask", "s6-svc", "kubectl",
}

_CATEGORY_NOUNS = {
    "read": ("file read", "files read"),
    "search": ("search", "searches"),
    "command": ("quick command", "quick commands"),
    "other": ("other call", "other calls"),
}


def status_path(status_dir: Path) -> Path:
    return Path(status_dir) / STATUS_FILE


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _clip(s: str, n: int = MAX_LABEL) -> str:
    s = " ".join(str(s).split())
    return s if len(s) <= n else s[: n - 1] + "…"


def _bash_program(command: str) -> tuple[str, list[str]]:
    """First real program + its args, skipping ``cd x &&`` / env prefixes."""
    for segment in re.split(r"&&|\|\||;|\|", command):
        try:
            toks = shlex.split(segment)
        except ValueError:
            toks = segment.split()
        while toks and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", toks[0]):
            toks = toks[1:]
        if not toks or toks[0] in ("cd", "export", "set", "true", "echo"):
            continue
        return toks[0].rsplit("/", 1)[-1], toks[1:]
    return "", []


def describe_tool(name: str, tool_input: Any) -> tuple[str, str, bool]:
    """Return ``(label, category, significant)`` for one tool call.

    ``significant`` calls get their own step row; the rest are folded
    into a single aggregate row per category by :func:`build_groups`.
    """
    inp = tool_input if isinstance(tool_input, dict) else {}
    base = name.rsplit("__", 1)[-1] if name.startswith("mcp__") else name
    if base in _READ_TOOLS:
        return _clip(f"📖 Read {inp.get('file_path') or inp.get('notebook_path') or ''}"), "read", False
    if base in _SEARCH_TOOLS:
        return _clip(f"🔍 {base} {inp.get('pattern') or inp.get('path') or ''}"), "search", False
    if base in _EDIT_TOOLS:
        path = inp.get("file_path") or inp.get("notebook_path") or ""
        verb = "Wrote" if base == "Write" else "Edited"
        return _clip(f"✏️ {verb} {path}"), "edit", True
    if base in _WORKER_TOOLS:
        desc = inp.get("description") or inp.get("subagent_type") or "background task"
        return _clip(f"🚀 Dispatched worker: {desc}"), "worker", True
    if base == "send_message":
        who = inp.get("recipient") or inp.get("to") or inp.get("channel") or ""
        return _clip(f"✉️ Sent message{' to ' + str(who) if who else ''}"), "message", True
    if base == "append_note":
        return "📝 Appended note", "note", True
    if base in _BASH_TOOLS:
        command = str(inp.get("command") or "")
        prog, args = _bash_program(command)
        side_effect = prog in _SIDE_EFFECT_PROGRAMS or "deploy" in command.lower()
        if prog == "git" and args and args[0] in _GIT_READONLY:
            side_effect = False
        if side_effect:
            icon = "🚀" if prog in ("gh", "git") or "deploy" in command.lower() else "🔧"
            return _clip(f"{icon} {' '.join([prog, *args])}"), "bash", True
        return _clip(f"⚙️ {command}"), "command", False
    return _clip(f"🔌 {base}"), "other", False


# ─── write side (speaking daemon) ────────────────────────────────────


class ChatStatusWriter:
    """Appends status rows for one chat-origin turn. Never raises."""

    def __init__(self, status_dir: Path, turn_id: str) -> None:
        self._path = status_path(status_dir)
        self.turn_id = turn_id

    def _append(self, kind: str, **fields: Any) -> None:
        row = {
            "from": ROLE,
            "role": ROLE,
            "kind": kind,
            "turn_id": self.turn_id,
            "at": now_iso(),
            **fields,
        }
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with open(self._path, "a") as f:
                f.write(json.dumps(row) + "\n")
        except OSError:
            # Status is best-effort observability; never break the turn.
            pass

    def turn_start(self) -> None:
        self._append("turn_start", text=WORKING_TEXT)

    def by_voice(self) -> None:
        """What she says in this turn is spoken; what she posts is only written."""
        self._append("by_voice")

    def turn_end(self, error: str | None = None) -> None:
        self._append("turn_end", text=DONE_TEXT, **({"error": error} if error else {}))

    def read(self, message_at: str) -> None:
        """Mark the Jason message at ``message_at`` as read (loaded into
        Alice's inbound context)."""
        self._append("read", event="read", msg_at=message_at, read_at=now_iso())

    def queued(self, message_at: str) -> None:
        """Mark the Jason message at ``message_at`` as waiting behind a
        running turn. Its ``read`` row (the turn that picks it up) clears it."""
        self._append("queued", msg_at=message_at)

    def tool_start(self, name: str, tool_input: Any, tool_use_id: str) -> None:
        label, category, significant = describe_tool(name, tool_input)
        self._append(
            "tool_start",
            tool_use_id=tool_use_id,
            tool=name,
            text=label,
            category=category,
            significant=significant,
        )

    def tool_end(self, tool_use_id: str, is_error: bool = False) -> None:
        self._append("tool_end", tool_use_id=tool_use_id, is_error=bool(is_error))


# ─── somebody else's console thread ─────────────────────────────────
#
# The sidecar above is about the owner's thread only. For another person's
# thread there is just this: which message Speaking is answering right now, so
# that ``status-chat --thread`` can say so on the reply (a phone call reads out
# nothing but the answers to what was said on it).


def _thread_turn_path(status_dir: Path, thread: str) -> Path:
    return Path(status_dir) / f".thread-turn-{thread}"


def begin_thread_turn(status_dir: Path, thread: str, message_at: str, *, by_voice: bool = False) -> None:
    try:
        _thread_turn_path(status_dir, thread).write_text(message_at + ("\nby voice" if by_voice else ""))
    except OSError:
        pass


def end_thread_turn(status_dir: Path, thread: str) -> None:
    try:
        _thread_turn_path(status_dir, thread).unlink(missing_ok=True)
    except OSError:
        pass


def forget_open_turns(status_dir: Path) -> None:
    """At start: whatever a crashed daemon was answering, this one isn't, so
    nothing it posts is an answer to that."""
    for g in build_groups(read_status_rows(status_dir)):
        if g.get("active"):
            ChatStatusWriter(status_dir, str(g["turn_id"])).turn_end()
    for p in Path(status_dir).glob(".thread-turn-*"):
        try:
            p.unlink(missing_ok=True)
        except OSError:
            pass


def thread_turn(status_dir: Path, thread: str) -> str:
    try:
        return _thread_turn_path(status_dir, thread).read_text().partition("\n")[0].strip()
    except OSError:
        return ""


def thread_by_voice(status_dir: Path, thread: str) -> bool:
    """As :meth:`ChatStatusWriter.by_voice`, for somebody else's thread."""
    try:
        return _thread_turn_path(status_dir, thread).read_text().endswith("\nby voice")
    except OSError:
        return False


def joined_messages(rows: list[dict], turn_id: str) -> list[str]:
    """``at`` of the messages that joined the turn after it began (Send now)."""
    start = next((i for i, r in enumerate(rows)
                  if r.get("kind") == "turn_start" and str(r.get("turn_id")) == turn_id), 0)
    return [str(r["msg_at"]) for r in rows[start:]
            if r.get("kind") == "read" and r.get("turn_id") == "injected" and r.get("msg_at")]


# ─── read side (status-site server) ──────────────────────────────────


def read_status_rows(status_dir: Path, limit: int = MAX_STATUS_ROWS) -> list[dict]:
    # Tail-read through the shared append-incremental cache: the sidecar
    # grows without bound and is read on every SSE tick and chat request.
    # Rows are shared — callers must not mutate them.
    rows = [
        r for r in tail_rows(status_path(status_dir), keep=limit)
        if isinstance(r, dict) and r.get("turn_id")
    ]
    return rows[-limit:] if limit else rows


def read_message_ats(rows: list[dict]) -> set[str]:
    """``at`` values of chat messages that have a ``read`` row."""
    return {
        str(r["msg_at"]) for r in rows
        if r.get("kind") == "read" and r.get("msg_at")
    }


def chat_turn_active(rows: list[dict], now: float | None = None) -> bool:
    """True while a chat turn's group is still open (no ``turn_end``)."""
    return any(g.get("active") for g in build_groups(rows, now))


def apply_queued(messages: list[dict], rows: list[dict], now: float | None = None) -> list[dict]:
    """Set ``queued: true`` on each Jason message still waiting for Alice.

    A message is queued when it was stored queued (status-site saw a chat
    turn running at send time) or speaking wrote a ``queued`` row for it
    (busy with any turn when the surface arrived), and no ``read`` row
    (the turn that loaded it) exists yet. Anything else has ``queued``
    removed. Older than :data:`STALE_AFTER_SECONDS` never counts as
    queued: a lost surface mustn't pin the badge forever.
    """
    now = time.time() if now is None else now
    read_ats = read_message_ats(rows)
    marked = {
        str(r["msg_at"]) for r in rows if r.get("kind") == "queued" and r.get("msg_at")
    }
    out = []
    for m in messages:
        if not isinstance(m, dict) or m.get("from") != "jason":
            out.append(m)
            continue
        at = str(m.get("at") or "")
        ts = _parse_ts(at)
        waiting = (
            (m.get("queued") is True or at in marked)
            and at not in read_ats
            and ts is not None and now - ts <= STALE_AFTER_SECONDS
        )
        if waiting:
            out.append({**m, "queued": True})
        elif "queued" in m:
            out.append({k: v for k, v in m.items() if k != "queued"})
        else:
            out.append(m)
    return out


def _parse_ts(s: object) -> float | None:
    try:
        return datetime.fromisoformat(str(s)).timestamp()
    except ValueError:
        return None


def _aggregate_label(counts: dict[str, int]) -> str:
    parts = []
    for cat, (one, many) in _CATEGORY_NOUNS.items():
        n = counts.get(cat, 0)
        if n:
            parts.append(f"{n} {one if n == 1 else many}")
    return "🔍 " + " · ".join(parts)


def build_groups(rows: list[dict], now: float | None = None) -> list[dict]:
    """Fold raw status rows into one ``working-group`` row per ``turn_id``.

    Order follows each turn's first row. Groups with a ``turn_end`` are
    ``done``; so are groups whose last activity is older than
    :data:`STALE_AFTER_SECONDS`.
    """
    now = time.time() if now is None else now
    turns: dict[str, dict] = {}
    for r in rows:
        if r.get("kind") in ("read", "queued", "by_voice"):
            continue
        tid = str(r.get("turn_id"))
        g = turns.setdefault(
            tid,
            {"at": r.get("at", ""), "last": r.get("at"), "done": False, "error": None,
             "calls": {}, "order": []},
        )
        g["last"] = r.get("at") or g["last"]
        kind = r.get("kind")
        if kind == "turn_start":
            g["at"] = r.get("at", g["at"])
        elif kind == "turn_end":
            g["done"] = True
            g["error"] = r.get("error")
        elif kind == "tool_start":
            uid = str(r.get("tool_use_id") or f"anon-{len(g['order'])}")
            g["calls"][uid] = {
                "id": uid,
                "label": r.get("text") or r.get("tool") or "tool",
                "category": r.get("category") or "other",
                "significant": bool(r.get("significant")),
                "state": "running",
                "at": r.get("at", ""),
            }
            g["order"].append(uid)
        elif kind == "tool_end":
            call = g["calls"].get(str(r.get("tool_use_id")))
            if call:
                call["state"] = "error" if r.get("is_error") else "done"

    out = []
    for tid, g in turns.items():
        last_ts = _parse_ts(g["last"])
        done = g["done"] or (last_ts is not None and now - last_ts > STALE_AFTER_SECONDS)
        steps = []
        counts: dict[str, int] = {}
        aggregate_state = "done"
        for uid in g["order"]:
            c = g["calls"][uid]
            if c["significant"]:
                steps.append({k: c[k] for k in ("id", "label", "state", "at")})
            else:
                counts[c["category"]] = counts.get(c["category"], 0) + 1
                if c["state"] == "running":
                    aggregate_state = "running"
        if counts:
            steps.append(
                {"id": f"{tid}-quiet", "label": _aggregate_label(counts),
                 "state": aggregate_state, "at": g["last"] or ""}
            )
        out.append(
            {
                "from": ROLE,
                "role": ROLE,
                "variant": VARIANT,
                "turn_id": tid,
                "at": g["at"],
                "active": not done,
                "text": DONE_TEXT if done else WORKING_TEXT,
                "step_count": len(g["order"]),
                "steps": steps,
                **({"error": g["error"]} if g["error"] else {}),
            }
        )
    return out


def merge_thread(messages: list[dict], groups: list[dict]) -> list[dict]:
    """Interleave working-groups into the message list by timestamp.

    Stable: a group sorts after any message with an equal-or-earlier
    ``at`` (the Jason message that triggered the turn) and before a
    later Alice reply. A group with no parsable timestamp goes last.
    """
    if not groups:
        return list(messages)
    merged = list(messages)
    for g in groups:
        gts = _parse_ts(g.get("at"))
        if gts is None:
            merged.append(g)
            continue
        idx = len(merged)
        for i, m in enumerate(merged):
            mts = _parse_ts(m.get("at"))
            if mts is not None and mts > gts:
                idx = i
                break
        merged.insert(idx, g)
    return merged
