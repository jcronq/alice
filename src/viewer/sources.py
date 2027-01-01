"""Data sources for the viewer.

Reads Alice's raw artifacts — JSONL event logs, the per-turn log, and
filesystem inbox/outbox artifacts — and normalizes them into a common
UnifiedEvent model the aggregators can reason about.

The JSONL readers (``read_thinking`` / ``read_speaking`` / ``read_turn_log``)
use an in-process incremental tail-parse cache: on the second call for
the same path, only the newly-appended bytes are re-decoded. ``load_all``
also memoizes its merged result keyed on a per-source size signature so
back-to-back requests against unchanged logs return in microseconds
instead of reparsing tens of megabytes of JSON. The cache is per-process
(not threadsafe across workers), which matches how the viewer runs (a
single uvicorn worker).
"""

from __future__ import annotations

import bisect
import datetime as _dt
import json
import math
import os
import pathlib
import re
import subprocess
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Iterator

from indexer import folders
from .settings import Paths


@dataclass
class UnifiedEvent:
    ts: float
    hemisphere: str  # "thinking" | "speaking" | "inner"
    kind: str  # canonical event type, e.g. "tool_use"
    correlation_id: str | None  # turn_id | wake_id | surface_id | etc.
    summary: str  # one-line label for the timeline row
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ts": self.ts,
            "hemisphere": self.hemisphere,
            "kind": self.kind,
            "correlation_id": self.correlation_id,
            "summary": self.summary,
            "detail": self.detail,
        }


# ---------------------------------------------------------------------------
# JSONL readers


def _read_jsonl(path: pathlib.Path) -> Iterator[dict[str, Any]]:
    if not path.is_file():
        return
    try:
        with path.open("r", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    yield json.loads(line)
                except json.JSONDecodeError:
                    continue
    except OSError:
        return


# Per-process incremental cache for append-only JSONL files.
# Each entry remembers how many bytes we've already parsed so a follow-up
# read only decodes the tail. Rotation → reparse from scratch: a rename
# rotation (new inode) or a copytruncate (size shrinks) both reset the
# cache, so a stale offset is never applied to a different file. See
# sandbox/logrotate/alice-logs.conf.
#
# Retention is BOUNDED to a trailing byte window of each file
# (``ALICE_VIEWER_JSONL_WINDOW_BYTES``, default 64 MiB). thinking.log is
# never rotated and reached 11 GB; the old cache decoded the entire file
# into ``UnifiedEvent`` objects (each holding the full record dict) and
# kept every one forever, so the viewer child grew to 30+ GB, swapped the
# host, and blocked the event loop for hours on cold start. Now a cold
# start seeks to ``size - window`` and the oldest events are evicted as
# the file grows, so retained memory tracks the window, not file size.
_DEFAULT_JSONL_WINDOW_BYTES = 64 * 1024 * 1024
_JSONL_READ_CHUNK_BYTES = 4 * 1024 * 1024


def _jsonl_window_bytes() -> int:
    raw = os.environ.get("ALICE_VIEWER_JSONL_WINDOW_BYTES")
    if raw:
        try:
            val = int(raw)
        except ValueError:
            return _DEFAULT_JSONL_WINDOW_BYTES
        if val > 0:
            return val
    return _DEFAULT_JSONL_WINDOW_BYTES


@dataclass
class _JsonlCacheEntry:
    size: int
    events: list[UnifiedEvent]
    state: Any
    # File offset where each retained event's line starts; parallel to
    # ``events`` and monotonically increasing. Used to evict events that
    # fall out of the trailing window.
    starts: list[int] = field(default_factory=list)
    # Inode of the file the offsets refer to; a change means the path was
    # rotated out from under us (rename + recreate).
    ino: int = 0


_jsonl_caches: dict[str, _JsonlCacheEntry] = {}


def _iter_jsonl_tail(
    path: pathlib.Path, start_offset: int
) -> Iterator[tuple[dict[str, Any] | None, int]]:
    """Yield ``(record, offset_after_line)`` for every complete line at or
    after ``start_offset``. ``record`` is None for blank/malformed lines so
    callers can still advance the offset cursor past them.

    Reads in fixed-size chunks so a large tail never materializes as one
    giant bytes buffer.

    A trailing partial line (writer mid-flush) is left unread; the caller
    keeps the previous offset so the next call picks it up cleanly.
    """
    try:
        f = path.open("rb")
    except OSError:
        return
    with f:
        try:
            f.seek(start_offset)
        except OSError:
            return
        base = start_offset  # file offset of buf[0]
        buf = b""
        while True:
            try:
                chunk = f.read(_JSONL_READ_CHUNK_BYTES)
            except OSError:
                return
            if not chunk:
                return  # anything left in buf is a partial trailing line
            buf = buf + chunk if buf else chunk
            pos = 0
            while True:
                nl = buf.find(b"\n", pos)
                if nl < 0:
                    break
                line = buf[pos:nl].strip()
                new_offset = base + nl + 1
                pos = nl + 1
                if not line:
                    yield None, new_offset
                    continue
                try:
                    rec = json.loads(line.decode("utf-8", errors="replace"))
                except (json.JSONDecodeError, UnicodeDecodeError):
                    yield None, new_offset
                    continue
                yield rec, new_offset
            buf = buf[pos:]
            base += pos


def _window_start_offset(path: pathlib.Path, size: int, window: int) -> int:
    """First line boundary at or after ``size - window`` (0 if the whole
    file fits). Skips the partial line the cut lands in."""
    if size <= window:
        return 0
    cut = size - window
    try:
        with path.open("rb") as f:
            f.seek(cut - 1)
            pos = cut - 1
            while True:
                chunk = f.read(64 * 1024)
                if not chunk:
                    return size
                nl = chunk.find(b"\n")
                if nl >= 0:
                    return pos + nl + 1
                pos += len(chunk)
    except OSError:
        return 0


def _cached_jsonl(
    path: pathlib.Path,
    parse_record: Callable[[dict[str, Any], Any], tuple[UnifiedEvent | None, Any]],
    initial_state_factory: Callable[[], Any],
) -> list[UnifiedEvent]:
    """Tail-parse cache. ``parse_record`` is ``(rec, state) -> (event_or_None, new_state)``.

    Only events from the trailing ``_jsonl_window_bytes()`` of the file are
    retained. Returns the cached list directly — callers (``load_all``)
    consume via ``list.extend`` which copies references rather than
    mutating, so it's safe to share. Don't mutate the returned list.
    """
    key = str(path)
    cached = _jsonl_caches.get(key)
    if not path.is_file():
        if cached is not None:
            _jsonl_caches.pop(key, None)
        return []
    try:
        st = path.stat()
    except OSError:
        return cached.events if cached is not None else []
    size, ino = st.st_size, st.st_ino

    window = _jsonl_window_bytes()
    if cached is None or size < cached.size or ino != cached.ino:
        cached = _JsonlCacheEntry(
            size=_window_start_offset(path, size, window),
            events=[],
            state=initial_state_factory(),
            ino=ino,
        )
        _jsonl_caches[key] = cached

    if size == cached.size:
        return cached.events

    state = cached.state
    new_offset = cached.size
    line_start = cached.size
    for rec, off in _iter_jsonl_tail(path, cached.size):
        this_start, line_start = line_start, off
        new_offset = off
        if rec is None:
            continue
        event, state = parse_record(rec, state)
        if event is not None:
            cached.events.append(event)
            cached.starts.append(this_start)
    cached.state = state
    cached.size = new_offset

    # Evict events whose line starts before the trailing window. Rebind
    # (not in-place delete) so lists already handed to callers stay intact.
    floor = cached.size - window
    if cached.starts and cached.starts[0] < floor:
        cut = bisect.bisect_left(cached.starts, floor)
        cached.events = cached.events[cut:]
        cached.starts = cached.starts[cut:]
    return cached.events


def _parse_thinking_record(
    rec: dict[str, Any], current_wake: str | None
) -> tuple[UnifiedEvent | None, str | None]:
    event = rec.get("event") or "unknown"
    ts = float(rec.get("ts") or 0.0)
    if event == "wake_start":
        current_wake = f"wake-{int(ts)}"
    correlation_id = current_wake
    summary = _thinking_summary(event, rec)
    out = UnifiedEvent(
        ts=ts,
        hemisphere="thinking",
        kind=event,
        correlation_id=correlation_id,
        summary=summary,
        detail=rec,
    )
    if event in ("wake_end", "timeout", "exception"):
        current_wake = None
    return out, current_wake


def read_thinking(path: pathlib.Path) -> list[UnifiedEvent]:
    """Parse thinking.log; assign wake_id = ts of the enclosing wake_start.

    Uses the incremental tail-parse cache: subsequent calls only decode
    bytes appended since the last call.
    """
    return _cached_jsonl(path, _parse_thinking_record, lambda: None)


def _tool_summary(name: str, input_raw: Any) -> str:
    """Compact one-line representation of a tool call: '<tool> <primary arg>'.

    Falls back to just the tool name if the input can't be parsed.
    """
    if input_raw is None:
        return name
    if isinstance(input_raw, str):
        try:
            parsed: Any = json.loads(input_raw)
        except (json.JSONDecodeError, ValueError):
            # Daemon truncates large inputs at 2000 chars → JSON often invalid.
            # Fall back to regex-plucking the most useful field.
            for field in (
                "file_path",
                "command",
                "pattern",
                "url",
                "query",
                "notebook_path",
                "description",
            ):
                m = re.search(rf'"{field}"\s*:\s*"((?:[^"\\]|\\.)*)"', input_raw)
                if m:
                    val = m.group(1).encode().decode("unicode_escape", errors="replace")
                    return f"{name} {_trim(val, 140)}"
            return f"{name} {_trim(input_raw, 140)}"
    else:
        parsed = input_raw
    if not isinstance(parsed, dict):
        return f"{name} {_trim(str(parsed), 140)}"

    # Per-tool: pick the key argument.
    primary: str | None = None
    if name == "Bash":
        primary = parsed.get("command")
    elif name in ("Read", "Write", "Edit", "NotebookEdit"):
        primary = parsed.get("file_path") or parsed.get("notebook_path")
    elif name == "Grep":
        primary = parsed.get("pattern")
        if parsed.get("path"):
            primary = f"{primary}  in {parsed['path']}"
    elif name == "Glob":
        primary = parsed.get("pattern")
        if parsed.get("path"):
            primary = f"{primary}  in {parsed['path']}"
    elif name == "WebFetch":
        primary = parsed.get("url")
    elif name == "WebSearch":
        primary = parsed.get("query")
    elif name == "Task":
        primary = parsed.get("description") or parsed.get("subagent_type")
    elif name == "TaskCreate" or name == "TaskUpdate":
        primary = parsed.get("subject") or parsed.get("taskId")
    elif name.startswith("mcp__"):
        # Custom MCP tools — show the first non-empty value.
        for v in parsed.values():
            if isinstance(v, str) and v:
                primary = v
                break

    if primary is None:
        # Unknown tool — render the dict compactly.
        return f"{name} {_trim(json.dumps(parsed, ensure_ascii=False), 140)}"
    return f"{name} {_trim(str(primary), 140)}"


def _trim(s: str, cap: int) -> str:
    s = (s or "").replace("\n", " ").strip()
    return s if len(s) <= cap else s[: cap - 1] + "…"


# `user_message` events store the SDK's tool-result blocks as the
# *str()* of a list, e.g. ``["ToolResultBlock(tool_use_id='X', content='Y',
# is_error=False)"]``. Because each list element is already a string, the
# outer ``str(list)`` re-escapes its contents — so quotes around content
# come through as ``\"`` (backslash + quote) and inner ``\t`` / ``\n``
# come through as ``\\t`` / ``\\n``. We accept an optional leading
# backslash on each quote and decode escapes twice on readout.
_TOOL_RESULT_RE = re.compile(
    r"ToolResultBlock\(\s*"
    r"tool_use_id=\\?(?P<idq>['\"])(?P<tid>[^'\"\\]+)\\?(?P=idq)"
    r"\s*,\s*content=\\?(?P<cq>['\"])(?P<content>(?:[^\\]|\\.)*?)\\?(?P=cq)"
    r"\s*,\s*is_error=(?P<err>True|False|None)\s*\)",
    re.DOTALL,
)
# Lenient match for truncated entries (kernel applies a length cap) —
# pulls tool_use_id and whatever opening content we have.
_TOOL_RESULT_TRUNC_RE = re.compile(
    r"ToolResultBlock\(\s*"
    r"tool_use_id=\\?(?P<idq>['\"])(?P<tid>[^'\"\\]+)\\?(?P=idq)"
    r"(?:\s*,\s*content=\\?(?P<cq>['\"])(?P<content>.*))?",
    re.DOTALL,
)


def parse_tool_results(text: Any) -> list[dict[str, Any]]:
    """Best-effort parse of a `user_message` event's `content` field into
    a list of ``{tool_use_id, content, is_error, truncated}`` dicts.

    Returns ``[]`` when the input doesn't look like a tool-result list — the
    caller should fall back to displaying the raw string.
    """
    if not isinstance(text, str) or "ToolResultBlock(" not in text:
        return []

    out: list[dict[str, Any]] = []
    consumed_until = 0
    for m in _TOOL_RESULT_RE.finditer(text):
        out.append(_decode_block(m, truncated=False))
        consumed_until = m.end()

    # If a `ToolResultBlock(` appears past where the strict regex stopped,
    # it's a truncated tail. Try to pull what we can.
    tail = text[consumed_until:]
    tail_start = tail.find("ToolResultBlock(")
    if tail_start != -1:
        tm = _TOOL_RESULT_TRUNC_RE.search(tail, tail_start)
        if tm:
            out.append(_decode_block(tm, truncated=True))
    return out


def _unescape(s: str) -> str:
    """Decode Python repr-style escapes. Tries twice because the outer
    `str(list)` of pre-stringified blocks introduces a second layer of
    escaping (``\\\\t`` → ``\\t`` → tab)."""
    for _ in range(2):
        try:
            decoded = s.encode("latin-1", "backslashreplace").decode("unicode_escape")
        except (UnicodeDecodeError, UnicodeEncodeError):
            return s
        if decoded == s:
            break
        s = decoded
    return s


def _decode_block(m: re.Match, *, truncated: bool) -> dict[str, Any]:
    content = m.groupdict().get("content")
    if content is not None:
        content = _unescape(content)
    err = m.groupdict().get("err")
    return {
        "tool_use_id": m.group("tid"),
        "content": content,
        "is_error": err == "True" if err else False,
        "truncated": truncated or err is None,
    }


def _thinking_summary(event: str, rec: dict[str, Any]) -> str:
    if event == "wake_start":
        return f"wake start · model={rec.get('model')} budget={rec.get('max_seconds')}s"
    if event == "wake_end":
        return "wake end"
    if event == "timeout":
        return f"timeout at {rec.get('max_seconds')}s"
    if event == "exception":
        return f"exception: {rec.get('type')} {rec.get('message')}"
    if event == "assistant_text":
        return _trim(rec.get("text") or "", 140)
    if event == "tool_use":
        return _tool_summary(rec.get("name") or "?", rec.get("input"))
    if event == "thinking":
        return f"(thought) {_trim(rec.get('text') or '', 120)}"
    if event == "result":
        dur = rec.get("duration_ms")
        cost = rec.get("total_cost_usd")
        return f"result · {dur}ms · ${cost}"
    if event == "system":
        return f"system · {rec.get('subtype')}"
    if event == "user_message":
        return f"(tool-result) {_trim(str(rec.get('content') or ''), 120)}"
    return event


def _parse_speaking_record(
    rec: dict[str, Any], _state: None
) -> tuple[UnifiedEvent | None, None]:
    event = rec.get("event") or "unknown"
    ts = float(rec.get("ts") or 0.0)
    correlation_id = rec.get("turn_id")
    summary = _speaking_summary(event, rec)
    return (
        UnifiedEvent(
            ts=ts,
            hemisphere="speaking",
            kind=event,
            correlation_id=correlation_id,
            summary=summary,
            detail=rec,
        ),
        None,
    )


def read_speaking(path: pathlib.Path) -> list[UnifiedEvent]:
    """Parse speaking.log; correlation_id = turn_id.

    Tail-parse cached.
    """
    return _cached_jsonl(path, _parse_speaking_record, lambda: None)


def _speaking_summary(event: str, rec: dict[str, Any]) -> str:
    if event == "signal_turn_start":
        return f"signal · {rec.get('sender_name')} → {_trim(rec.get('inbound') or '', 120)}"
    if event == "signal_turn_end":
        chars = rec.get("outbound_chars") or 0
        err = rec.get("error")
        return f"turn end · {chars} chars" + (f" · error={err}" if err else "")
    if event == "viewer_chat_turn_start":
        return f"viewer-chat · {rec.get('display_name')} → {_trim(rec.get('inbound') or '', 120)}"
    if event == "viewer_chat_turn_end":
        err = rec.get("error")
        dur = rec.get("duration_ms")
        return f"viewer-chat end · {dur}ms" + (f" · error={err}" if err else "")
    if event == "modern_mud_turn_start":
        return f"modern-mud · {rec.get('display_name')} → {_trim(rec.get('inbound') or '', 120)}"
    if event == "modern_mud_turn_end":
        err = rec.get("error")
        dur = rec.get("duration_ms")
        return f"modern-mud end · {dur}ms" + (f" · error={err}" if err else "")
    if event in ("a2a_turn_start", "link_turn_start"):
        return f"{event.removesuffix('_turn_start')} · {rec.get('display_name')} → {_trim(rec.get('inbound') or '', 120)}"
    if event in ("a2a_turn_end", "link_turn_end"):
        err = rec.get("error")
        dur = rec.get("duration_ms")
        return f"{event.removesuffix('_turn_end')} end · {dur}ms" + (f" · error={err}" if err else "")
    if event in ("signal_send", "cli_send", "discord_send"):
        transport = event.removesuffix("_send")
        chunks = rec.get("chunk_count")
        chunk_suffix = (
            f", {chunks} chunks" if chunks is not None and chunks != 1 else ""
        )
        return (
            f"{transport}-send · {rec.get('sender_name')} "
            f"({rec.get('text_len')} chars{chunk_suffix})"
        )
    if event == "surface_dispatch":
        return f"surface dispatch · {rec.get('surface_id')}"
    if event == "surface_turn_end":
        return f"surface end · {rec.get('surface_id')}"
    if event == "emergency_dispatch":
        return f"EMERGENCY dispatch · {rec.get('emergency_id')}"
    if event == "emergency_voiced":
        return f"EMERGENCY voiced → {rec.get('recipient')}"
    if event == "emergency_downgraded":
        return f"emergency downgraded · {rec.get('emergency_id')}"
    if event == "emergency_turn_end":
        return f"emergency end · {rec.get('emergency_id')} · {rec.get('verdict')}"
    if event == "quiet_queue_enter":
        return (
            f"quiet-queue · {rec.get('sender_name')} ({rec.get('queue_size')} queued)"
        )
    if event == "quiet_queue_drain":
        return f"quiet-queue drain · {rec.get('count')} msgs ({rec.get('reason')})"
    if event == "config_reload":
        return f"config reload · {rec.get('changes')}"
    if event == "daemon_start":
        return f"daemon start · model={rec.get('model')}"
    if event == "daemon_ready":
        return "daemon ready"
    if event == "shutdown":
        return "daemon shutdown"
    if event == "assistant_text":
        return _trim(rec.get("text") or "", 140)
    if event == "tool_use":
        return _tool_summary(rec.get("name") or "?", rec.get("input"))
    if event == "thinking":
        return f"(thought) {_trim(rec.get('text') or '', 120)}"
    if event == "result":
        dur = rec.get("duration_ms")
        cost = rec.get("total_cost_usd")
        return f"result · {dur}ms · ${cost}"
    return event


def _parse_turn_log_record(
    rec: dict[str, Any], _state: None
) -> tuple[UnifiedEvent | None, None]:
    ts = float(rec.get("ts") or 0.0)
    summary = (
        f"[turn-log] {rec.get('sender_name')} → {_trim(rec.get('inbound') or '', 80)}"
    )
    return (
        UnifiedEvent(
            ts=ts,
            hemisphere="speaking",
            kind="turn_log",
            correlation_id=None,
            summary=summary,
            detail=rec,
        ),
        None,
    )


def read_turn_log(path: pathlib.Path) -> list[UnifiedEvent]:
    """Turn log as an event source. Useful for history before speaking.log existed.

    Tail-parse cached.
    """
    return _cached_jsonl(path, _parse_turn_log_record, lambda: None)


# ---------------------------------------------------------------------------
# Filesystem artifact scanners


def _safe_iter_files(root: pathlib.Path, pattern: str = "*") -> Iterable[pathlib.Path]:
    if not root.is_dir():
        return []
    try:
        return sorted(root.glob(pattern))
    except OSError:
        return []


def read_surfaces(inner: pathlib.Path) -> list[UnifiedEvent]:
    """inner/surface/*.md (pending) + inner/surface/.handled/<date>/*.md (resolved)."""
    out: list[UnifiedEvent] = []
    surface_dir = inner / "surface"
    handled_dir = surface_dir / ".handled"

    for path in _safe_iter_files(surface_dir, "*.md"):
        if path.name.startswith("."):
            continue
        body = _read_text(path)
        out.append(
            UnifiedEvent(
                ts=path.stat().st_mtime,
                hemisphere="inner",
                kind="surface_pending",
                correlation_id=path.name,
                summary=f"surface pending · {path.name}",
                detail={
                    "path": str(path),
                    "filename": path.name,
                    "body": body,
                    "frontmatter": _parse_frontmatter(body),
                },
            )
        )

    if handled_dir.is_dir():
        for date_dir in sorted(handled_dir.iterdir()):
            if not date_dir.is_dir():
                continue
            for path in _safe_iter_files(date_dir, "*.md"):
                body = _read_text(path)
                out.append(
                    UnifiedEvent(
                        ts=path.stat().st_mtime,
                        hemisphere="inner",
                        kind="surface_resolved",
                        correlation_id=path.name,
                        summary=f"surface resolved · {path.name}",
                        detail={
                            "path": str(path),
                            "filename": path.name,
                            "date": date_dir.name,
                            "body": body,
                            "frontmatter": _parse_frontmatter(body),
                            "trailer": _parse_trailer(body),
                        },
                    )
                )
    return out


def read_emergencies(inner: pathlib.Path) -> list[UnifiedEvent]:
    out: list[UnifiedEvent] = []
    emer_dir = inner / "emergency"
    handled_dir = emer_dir / ".handled"

    for path in _safe_iter_files(emer_dir, "*.md"):
        if path.name.startswith("."):
            continue
        body = _read_text(path)
        out.append(
            UnifiedEvent(
                ts=path.stat().st_mtime,
                hemisphere="inner",
                kind="emergency_pending",
                correlation_id=path.name,
                summary=f"EMERGENCY pending · {path.name}",
                detail={"path": str(path), "filename": path.name, "body": body},
            )
        )
    if handled_dir.is_dir():
        for date_dir in sorted(handled_dir.iterdir()):
            if not date_dir.is_dir():
                continue
            for path in _safe_iter_files(date_dir, "*.md"):
                body = _read_text(path)
                out.append(
                    UnifiedEvent(
                        ts=path.stat().st_mtime,
                        hemisphere="inner",
                        kind="emergency_resolved",
                        correlation_id=path.name,
                        summary=f"emergency resolved · {path.name}",
                        detail={
                            "path": str(path),
                            "filename": path.name,
                            "date": date_dir.name,
                            "body": body,
                            "trailer": _parse_trailer(body),
                        },
                    )
                )
    return out


def read_notes(inner: pathlib.Path) -> list[UnifiedEvent]:
    """inner/notes/*.md (pending, from speaking) + inner/notes/.consumed/<date>/*.md."""
    out: list[UnifiedEvent] = []
    notes_dir = inner / "notes"
    consumed_dir = notes_dir / ".consumed"

    for path in _safe_iter_files(notes_dir, "*.md"):
        if path.name.startswith("."):
            continue
        body = _read_text(path)
        out.append(
            UnifiedEvent(
                ts=path.stat().st_mtime,
                hemisphere="inner",
                kind="note_pending",
                correlation_id=path.name,
                summary=f"note pending · {path.name}",
                detail={"path": str(path), "filename": path.name, "body": body},
            )
        )
    if consumed_dir.is_dir():
        for date_dir in sorted(consumed_dir.iterdir()):
            if not date_dir.is_dir():
                continue
            for path in _safe_iter_files(date_dir, "*.md"):
                body = _read_text(path)
                out.append(
                    UnifiedEvent(
                        ts=path.stat().st_mtime,
                        hemisphere="inner",
                        kind="note_consumed",
                        correlation_id=path.name,
                        summary=f"note consumed · {path.name}",
                        detail={
                            "path": str(path),
                            "filename": path.name,
                            "date": date_dir.name,
                            "body": body,
                            "trailer": _parse_trailer(body),
                        },
                    )
                )
    return out


def read_thoughts(inner: pathlib.Path) -> list[UnifiedEvent]:
    """inner/thoughts/<YYYY-MM-DD>/*.md — thinking wake records."""
    out: list[UnifiedEvent] = []
    thoughts_dir = inner / "thoughts"
    if not thoughts_dir.is_dir():
        return out
    for date_dir in sorted(thoughts_dir.iterdir()):
        if not date_dir.is_dir():
            continue
        for path in _safe_iter_files(date_dir, "*.md"):
            body = _read_text(path)
            out.append(
                UnifiedEvent(
                    ts=path.stat().st_mtime,
                    hemisphere="inner",
                    kind="thought_written",
                    correlation_id=path.name,
                    summary=f"thought · {date_dir.name}/{path.name}",
                    detail={
                        "path": str(path),
                        "filename": path.name,
                        "date": date_dir.name,
                        "body": body,
                    },
                )
            )
    return out


def read_directive(inner: pathlib.Path) -> str:
    return _read_text(inner / "directive.md")


def read_current_objective(inner: pathlib.Path) -> dict[str, Any] | None:
    """Return a short summary of what thinking is currently chasing.

    Source priority:
      1. ``inner/state/active-thread.md`` — if a continuation thread is
         in flight, its ``topic`` + ``next_step`` frontmatter is the
         single most accurate "current objective" signal.
      2. ``inner/directive.md`` — the standing directive's ``## Current
         focus`` section (first paragraph after the heading) when no
         active thread is set. This is the durable focus, not a live
         task, so it's the fallback rather than the primary.

    Returns ``None`` if neither source has usable content (rare — the
    directive is part of the repo). Shape::

        {"source": "active-thread" | "directive",
         "topic": str,
         "detail": str | None}
    """
    thread_path = inner / "state" / "active-thread.md"
    thread_text = _read_text(thread_path)
    if thread_text:
        fm = _parse_frontmatter(thread_text)
        topic = (fm.get("topic") or "").strip() if fm else ""
        if topic:
            next_step = (fm.get("next_step") or "").strip() if fm else ""
            last_action = (fm.get("last_action") or "").strip() if fm else ""
            detail = next_step or last_action or None
            return {
                "source": "active-thread",
                "topic": topic,
                "detail": detail,
            }
    directive_text = _read_text(inner / "directive.md")
    if directive_text:
        focus = _extract_section_paragraph(directive_text, "Current focus")
        if focus:
            return {
                "source": "directive",
                "topic": "current focus",
                "detail": focus,
            }
    return None


def _parse_frontmatter(text: str) -> dict[str, str] | None:
    """Return a flat ``key: value`` dict from a YAML-ish frontmatter
    block (``---``-delimited at file start). One-line strings only —
    multi-line / nested YAML is not required by the active-thread.md
    schema. Returns ``None`` when no frontmatter is present."""
    if not text.startswith("---\n"):
        return None
    end = text.find("\n---\n", 4)
    if end < 0:
        return None
    block = text[4:end]
    out: dict[str, str] = {}
    for line in block.splitlines():
        if ":" not in line:
            continue
        k, _, v = line.partition(":")
        out[k.strip()] = v.strip()
    return out


def _extract_section_paragraph(text: str, heading_name: str) -> str | None:
    """Pull the first non-empty paragraph that follows ``## <heading_name>``
    in a markdown document. Returns ``None`` if the heading is missing
    or the section is empty."""
    lines = text.splitlines()
    needle = f"## {heading_name}".lower()
    in_section = False
    para: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not in_section:
            if stripped.lower() == needle:
                in_section = True
            continue
        if stripped.startswith("## "):
            break  # next heading — stop
        if not stripped:
            if para:
                break  # end of first paragraph
            continue
        para.append(stripped)
    if not para:
        return None
    return " ".join(para)


_CANVAS_SLUG_RE = __import__("re").compile(r"^[a-z0-9][a-z0-9_-]*$")
_HTML_TITLE_RE = __import__("re").compile(
    r"<title[^>]*>(.*?)</title>", __import__("re").IGNORECASE | __import__("re").DOTALL
)
_HTML_H1_RE = __import__("re").compile(
    r"<h1[^>]*>(.*?)</h1>", __import__("re").IGNORECASE | __import__("re").DOTALL
)
_HTML_TAG_STRIP_RE = __import__("re").compile(r"<[^>]+>")


def _extract_title(text: str, ext: str, fallback: str) -> str:
    """Pull a display title out of a canvas source file.

    ``ext`` is ``.html`` for raw-HTML decks under ``inner/canvas/`` or
    ``.md`` for markdown experiment cards. Falls back to ``fallback``
    (typically the slug) when no title is found."""
    if ext == ".html":
        m = _HTML_TITLE_RE.search(text) or _HTML_H1_RE.search(text)
        if m:
            inner_text = _HTML_TAG_STRIP_RE.sub("", m.group(1)).strip()
            if inner_text:
                return inner_text
        return fallback
    # Markdown: skip frontmatter / blank prelude, take first ``# H1``.
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("# "):
            return stripped[2:].strip()
        if stripped.startswith("---") or stripped == "":
            continue
    return fallback


def _canvas_dir(inner: pathlib.Path) -> pathlib.Path:
    return inner / "canvas"


def _experiment_card_dir(mind_dir: pathlib.Path) -> pathlib.Path:
    return mind_dir / "cortex-memory" / "experiments"


def _canvas_source_dirs(
    inner: pathlib.Path, mind_dir: pathlib.Path | None
) -> list[tuple[str, pathlib.Path, str]]:
    """Ordered list of ``(source_label, dir, extension)`` for canvas scanning.

    Per Jason's 2026-05-20 09:57 EDT directive, the Canvas dropdown
    splits into three sub-routes — ``/canvas`` for raw HTML slide
    decks, ``/designs`` for prose markdown drafts, and
    ``/research-papers`` for auto-promoted experiment cards plus
    research notes flagged ``canvas_paper: true``. ``list_canvases``
    only walks the HTML deck dir; markdown sources are served by
    ``list_research_papers`` and ``list_designs`` instead.
    """
    out: list[tuple[str, pathlib.Path, str]] = [
        ("canvas", _canvas_dir(inner), ".html"),
    ]
    return out


def _research_paper_source_dirs(
    mind_dir: pathlib.Path,
) -> list[tuple[str, pathlib.Path]]:
    """Ordered list of ``(source_label, dir)`` for research-paper scanning.

    Both source dirs hold ``.md`` files. ``experiment`` wins on slug
    collision (matches the prior ``list_canvases`` ordering before the
    Canvas/Designs/Research-Papers split). Research notes are filtered
    by ``_research_paper_signal`` before inclusion; experiment cards
    are picked up unconditionally because they are programmatically
    auto-promoted into a dedicated dir.
    """
    return [
        ("experiment", _experiment_card_dir(mind_dir)),
        *(("research", rdir) for rdir in _research_dirs(mind_dir)),
    ]


def _research_dirs(mind_dir: pathlib.Path) -> list[pathlib.Path]:
    """Also in the second folder of notes (:mod:`indexer.folders`)."""
    return folders.places(mind_dir / folders.MAIN / "research")


def _research_paper_signal(fm: dict[str, str]) -> str | None:
    """Return a short label naming why a research note belongs on canvas,
    or ``None`` if it doesn't. Two paths:

    - **explicit:** ``canvas_paper: true`` (or ``yes``/``1``,
      case-insensitive) — the honest signal thinking sets when she
      bypasses the runner and writes a canvas-shaped report.

    - **auto-detected:** frontmatter ``tags`` contains the substring
      ``experiment``, or ``note_type`` matches ``experiment`` /
      ``evaluation`` / ``measurement`` / ``results``. Catches bypass
      work she didn't remember to flag. Calibrated against the live
      vault — picks up ~14 of 1,042 research notes, ~70% legit
      experiment reports, the rest are design-around-experiment notes
      that still belong on canvas because they reference real numbers.
    """
    explicit = (fm.get("canvas_paper") or "").strip().lower()
    if explicit in ("true", "yes", "1"):
        return "explicit-flag"
    tags = (fm.get("tags") or "").lower()
    if "experiment" in tags:
        return "auto-tag"
    note_type = (fm.get("note_type") or "").strip().lower()
    if note_type in ("experiment", "evaluation", "measurement", "results"):
        return "auto-note_type"
    return None


def list_canvases(
    inner: pathlib.Path,
    mind_dir: pathlib.Path | None = None,
) -> list[dict[str, Any]]:
    """Return canvas index entries sorted by mtime descending.

    Each entry: ``{slug, title, mtime, size, path, source}``. After the
    2026-05-20 Canvas/Designs/Research-Papers split, this only walks
    raw HTML slide decks under ``inner/canvas/``. Experiment cards and
    flagged research notes moved to ``list_research_papers``; markdown
    design drafts live under ``list_designs``. ``mind_dir`` is still
    accepted for signature stability but is ignored.

    Title is parsed from ``<title>`` or ``<h1>`` if present, else
    derived from the slug. Missing source dir → empty list. Obsidian
    ``*.canvas`` files are ignored.
    """
    del mind_dir  # signature-stable kwarg; unused after the route split
    out: list[dict[str, Any]] = []
    seen_slugs: set[str] = set()
    for source_label, cdir, ext in _canvas_source_dirs(inner, None):
        if not cdir.is_dir():
            continue
        for path in cdir.glob(f"*{ext}"):
            slug = path.stem
            if not _CANVAS_SLUG_RE.match(slug):
                continue
            if slug in seen_slugs:
                continue
            try:
                text = path.read_text(encoding="utf-8")
                stat = path.stat()
            except OSError:
                continue
            title = _extract_title(text, ext, slug)
            seen_slugs.add(slug)
            out.append(
                {
                    "slug": slug,
                    "title": title,
                    "mtime": stat.st_mtime,
                    "size": stat.st_size,
                    "path": str(path),
                    "source": source_label,
                }
            )
    out.sort(key=lambda d: d["mtime"], reverse=True)
    return out


def list_research_papers(mind_dir: pathlib.Path) -> list[dict[str, Any]]:
    """Return research-paper index entries sorted by mtime descending.

    Union of two sources, in priority order (experiment wins on slug
    collision): auto-promoted experiment cards under
    ``cortex-memory/experiments/*.md`` (unconditional include), and
    research notes under ``cortex-memory/research/*.md`` filtered by
    ``_research_paper_signal`` (explicit ``canvas_paper: true`` flag
    or auto-detected experiment-y tag/note_type).

    Entry shape matches ``list_canvases``: ``{slug, title, mtime, size,
    path, source}``. ``source`` is ``"experiment"`` or ``"research"``.
    """
    out: list[dict[str, Any]] = []
    seen_slugs: set[str] = set()
    for source_label, cdir in _research_paper_source_dirs(mind_dir):
        if not cdir.is_dir():
            continue
        for path in cdir.glob("*.md"):
            slug = path.stem
            if not _CANVAS_SLUG_RE.match(slug):
                continue
            if slug in seen_slugs:
                continue
            try:
                text = path.read_text(encoding="utf-8")
                stat = path.stat()
            except OSError:
                continue
            if source_label == "research":
                fm = _parse_frontmatter(text)
                if not fm or _research_paper_signal(fm) is None:
                    continue
            title = _extract_title(text, ".md", slug)
            seen_slugs.add(slug)
            out.append(
                {
                    "slug": slug,
                    "title": title,
                    "mtime": stat.st_mtime,
                    "size": stat.st_size,
                    "path": str(path),
                    "source": source_label,
                }
            )
    out.sort(key=lambda d: d["mtime"], reverse=True)
    return out


def read_research_paper(
    mind_dir: pathlib.Path, slug: str
) -> dict[str, Any] | None:
    """Read a single research paper (experiment card or flagged research
    note) by slug. Returns ``None`` if the slug is invalid, the file
    doesn't exist, or a research note isn't flagged for canvas
    presentation. Experiment cards win on slug collision.

    Body is the markdown text with YAML frontmatter stripped. The
    ``canvas_paper.html`` template renders it client-side.
    """
    if not _CANVAS_SLUG_RE.match(slug):
        return None
    for source_label, cdir in _research_paper_source_dirs(mind_dir):
        path = cdir / f"{slug}.md"
        try:
            path_resolved = path.resolve()
            cdir_resolved = cdir.resolve()
        except OSError:
            continue
        if not str(path_resolved).startswith(str(cdir_resolved) + "/"):
            continue
        if not path_resolved.is_file():
            continue
        try:
            text = path_resolved.read_text(encoding="utf-8")
        except OSError:
            continue
        if source_label == "research":
            fm = _parse_frontmatter(text)
            if not fm or _research_paper_signal(fm) is None:
                continue
        body = text
        if text.startswith("---\n"):
            end = text.find("\n---\n", 4)
            if end != -1:
                body = text[end + 5 :]
        title = _extract_title(body, ".md", slug)
        return {
            "slug": slug,
            "title": title,
            "body": body,
            "path": str(path_resolved),
            "source": source_label,
        }
    return None


def read_canvas(
    inner: pathlib.Path,
    slug: str,
    mind_dir: pathlib.Path | None = None,
) -> dict[str, Any] | None:
    """Read a single canvas HTML deck by slug. Returns ``None`` if the
    slug is invalid or no matching ``*.html`` file exists under
    ``inner/canvas/``.

    After the 2026-05-20 Canvas/Designs/Research-Papers split, this
    only resolves raw HTML decks. Experiment cards + flagged research
    notes live behind ``read_research_paper``; the unflagged research
    fallback (issue #175) lives in ``read_research_note``. ``mind_dir``
    is accepted for signature stability but ignored.
    """
    del mind_dir  # signature-stable kwarg; unused after the route split
    if not _CANVAS_SLUG_RE.match(slug):
        return None
    for source_label, cdir, ext in _canvas_source_dirs(inner, None):
        path = cdir / f"{slug}{ext}"
        try:
            path_resolved = path.resolve()
            cdir_resolved = cdir.resolve()
        except OSError:
            continue
        if not str(path_resolved).startswith(str(cdir_resolved) + "/"):
            continue
        if not path_resolved.is_file():
            continue
        text = path_resolved.read_text(encoding="utf-8")
        title = _extract_title(text, ext, slug)
        return {
            "slug": slug,
            "title": title,
            "body": text,
            "path": str(path_resolved),
            "source": source_label,
        }
    return None


def read_research_note(
    mind_dir: pathlib.Path, slug: str
) -> dict[str, Any] | None:
    """Read any research note of either folder of notes by slug,
    regardless of the ``canvas_paper`` flag.

    Used as the fallback for ``/canvas/{slug}`` (issue #175) so links to
    research notes that didn't opt into canvas-paper presentation still
    render as plain markdown rather than 404ing. The slug regex restricts
    the readable surface to ``research/*.md`` there, so this can't
    be abused to read arbitrary vault content.
    """
    if not _CANVAS_SLUG_RE.match(slug):
        return None
    rdir = next((d for d in _research_dirs(mind_dir) if (d / f"{slug}.md").is_file()), None)
    if rdir is None:
        return None
    path = rdir / f"{slug}.md"
    try:
        path_resolved = path.resolve()
        rdir_resolved = rdir.resolve()
    except OSError:
        return None
    if not str(path_resolved).startswith(str(rdir_resolved) + "/"):
        return None
    if not path_resolved.is_file():
        return None
    try:
        text = path_resolved.read_text(encoding="utf-8")
    except OSError:
        return None
    body = text
    title = slug
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end != -1:
            body = text[end + 5 :]
    for line in body.splitlines():
        stripped = line.strip()
        if stripped.startswith("# "):
            title = stripped[2:].strip()
            break
    return {
        "slug": slug,
        "title": title,
        "body": body,
        "path": str(path_resolved),
        "source": "research",
    }


# ---------------------------------------------------------------------------
# Designs — plain-markdown design drafts under ``inner/designs/``.
#
# Moved out of ``cortex-memory/`` in alice-mind commit ``34d6959d``. The
# ``/designs`` route renders them as standard markdown (no slideshow
# framing) using the same client-side marked + DOMPurify pipeline that
# ``canvas_paper.html`` uses for research papers.


def _designs_dir(mind_dir: pathlib.Path) -> pathlib.Path:
    return mind_dir / "inner" / "designs"


def _first_paragraph(text: str) -> str:
    """Return the first non-empty, non-heading paragraph of a markdown
    document — used as the card excerpt on the ``/designs`` index. Skips
    YAML frontmatter, blank lines, and ``# H1`` headings."""
    lines = text.splitlines()
    i = 0
    if lines and lines[0].strip() == "---":
        for j in range(1, len(lines)):
            if lines[j].strip() == "---":
                i = j + 1
                break
    para: list[str] = []
    seen_heading = False
    for line in lines[i:]:
        stripped = line.strip()
        if not stripped:
            if para:
                break
            continue
        if stripped.startswith("# ") and not seen_heading:
            seen_heading = True
            continue
        if stripped.startswith("#"):
            # Skip subsequent headings until we find prose.
            if para:
                break
            continue
        para.append(stripped)
    return " ".join(para)


def list_designs(mind_dir: pathlib.Path) -> list[dict[str, Any]]:
    """Return design-draft index entries sorted by mtime descending.

    Each entry: ``{slug, title, excerpt, mtime, size, path}``. ``title``
    is the first ``# H1`` if present, else the slug. ``excerpt`` is the
    first non-empty prose paragraph after the H1 (frontmatter stripped),
    truncated for display by the template.
    """
    ddir = _designs_dir(mind_dir)
    if not ddir.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for path in ddir.glob("*.md"):
        slug = path.stem
        if not _CANVAS_SLUG_RE.match(slug):
            continue
        try:
            text = path.read_text(encoding="utf-8")
            stat = path.stat()
        except OSError:
            continue
        title = _extract_title(text, ".md", slug)
        out.append(
            {
                "slug": slug,
                "title": title,
                "excerpt": _first_paragraph(text),
                "mtime": stat.st_mtime,
                "size": stat.st_size,
                "path": str(path),
            }
        )
    out.sort(key=lambda d: d["mtime"], reverse=True)
    return out


def read_design(
    mind_dir: pathlib.Path, slug: str
) -> dict[str, Any] | None:
    """Read a single design draft by slug. Returns ``None`` if the slug
    is invalid or the file doesn't exist. YAML frontmatter (if present)
    is stripped from the returned ``body`` so the markdown renderer
    doesn't choke on it."""
    if not _CANVAS_SLUG_RE.match(slug):
        return None
    ddir = _designs_dir(mind_dir)
    path = ddir / f"{slug}.md"
    try:
        path_resolved = path.resolve()
        ddir_resolved = ddir.resolve()
    except OSError:
        return None
    if not str(path_resolved).startswith(str(ddir_resolved) + "/"):
        return None
    if not path_resolved.is_file():
        return None
    try:
        text = path_resolved.read_text(encoding="utf-8")
    except OSError:
        return None
    body = text
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end != -1:
            body = text[end + 5 :]
    title = _extract_title(body, ".md", slug)
    return {
        "slug": slug,
        "title": title,
        "body": body,
        "path": str(path_resolved),
    }


def find_wake_thought(
    events: list[UnifiedEvent],
    wake_start_ts: float,
    wake_end_ts: float | None,
) -> dict[str, Any] | None:
    """Locate the `*-wake.md` thought file written during this wake.

    Matches by file mtime (the `thought_written` event ts) rather than
    parsing the filename, since filename HHMMSS reflects the writer's
    local TZ which may differ from the viewer process's TZ. Picks the
    closest `*-wake.md` whose mtime falls between wake start and end
    (or start + 2h if the wake never closed cleanly).
    """
    upper = (wake_end_ts if wake_end_ts is not None else wake_start_ts + 7200) + 60
    best: UnifiedEvent | None = None
    best_delta: float | None = None
    for ev in events:
        if ev.kind != "thought_written":
            continue
        filename = (ev.detail or {}).get("filename") or ""
        if not filename.endswith("-wake.md"):
            continue
        if ev.ts < wake_start_ts - 5 or ev.ts > upper:
            continue
        delta = abs(ev.ts - wake_start_ts)
        if best_delta is None or delta < best_delta:
            best = ev
            best_delta = delta
    if best is None:
        return None
    d = best.detail or {}
    return {
        "filename": d.get("filename") or best.correlation_id or "wake.md",
        "body": d.get("body") or "",
        "path": d.get("path") or "",
    }


# ---------------------------------------------------------------------------
# Memory graph source


WIKILINK_RE = re.compile(r"\[\[([^\]|#]+?)(?:[|#][^\]]*)?\]\]")


@dataclass
class MemoryNode:
    id: str  # stable id (relative path without .md)
    label: str  # display name
    path: str  # absolute path for viewing
    folder: str  # first segment, e.g. "memory" or "memory/sources"
    size: int  # bytes
    mtime: float


@dataclass
class MemoryEdge:
    source: str
    target: str


# Incremental in-process memo for the memory graph. The three routes that
# need it (/api/memory-graph, /api/cluster-snapshot, /api/cluster-registry)
# all walked cortex-memory/ + memory/ and re-ran label propagation on every
# request — ~280ms of file IO + clustering per call on a 1300-note vault.
#
# Cache layers (in increasing rebuild cost):
#
#   1. Hit (signature matches): return cached bundle. ~50ms stat walk.
#   2. Near-miss (some files changed, no topical change): re-read only the
#      changed bodies, rebuild edges, **reuse cached cluster_metrics**.
#      Saves the ~100ms cluster recompute.
#   3. Topical miss (a topical file changed): re-read changed bodies +
#      recompute clusters.
#   4. Cold start: full walk.
#
# Per-file body bodies are not stored — we keep the parsed wikilink target
# labels (``file_wikilinks``) which is what the edge step needs, and is
# smaller. ``compute_cluster_metrics`` stays pure; the cache just decides
# whether to call it.
#
# Same single-worker assumption as _load_all_cache: no cross-worker
# coherence concern.
@dataclass
class _MemoryGraphCache:
    signature: tuple  # ((rel_path, mtime_ns, size), ...) for all tracked files
    topical_signature: tuple  # subset of signature for topical files
    nodes_by_id: dict[str, MemoryNode]  # real (non-ghost) nodes
    file_wikilinks: dict[str, tuple[str, ...]]  # source id → raw target labels
    nodes: list[MemoryNode]  # full materialized list (includes ghosts)
    edges: list[MemoryEdge]
    cluster_metrics: dict[str, Any]


_memory_graph_cache: _MemoryGraphCache | None = None


_MEMORY_ROOTS = (folders.MAIN, folders.SECOND, "memory")

_FINGERPRINT_EXCLUDE_PREFIXES = ("cortex-memory/dailies/",)


def memory_graph_signature(mind: pathlib.Path) -> tuple:
    """Cheap stat-only fingerprint over the markdown corpus.

    Walks the same roots ``read_memory_graph`` walks, but only stat()s —
    no file reads, no wikilink parsing. Any mtime or size change to a
    tracked ``*.md`` file flips the signature and invalidates the cache.

    Dailies (``cortex-memory/dailies/``) are intentionally excluded
    from the signature: thinking writes to today's daily on every wake
    (access_count bumps, etc.), so including them would invalidate the
    cache constantly during active wakes. Dailies are non-topical, so
    their edits never affect cluster metrics anyway; the only cost is
    that newly-added or freshly-edited daily nodes may take until the
    next non-daily change to surface in the response payload.

    Signature tuples are ``(rel_path, mtime_ns, size)`` where ``rel_path``
    is the path relative to ``mind`` with the ``.md`` suffix retained —
    this is enough to reconstruct both the node id (strip ``.md``) and
    the absolute path (prepend ``mind``) without restatting.
    """
    items: list[tuple[str, int, int]] = []
    for root_name in _MEMORY_ROOTS:
        root = mind / root_name
        if not root.is_dir():
            continue
        for path in root.rglob("*.md"):
            try:
                rel = path.relative_to(mind).as_posix()
            except ValueError:
                continue
            if rel.startswith(_FINGERPRINT_EXCLUDE_PREFIXES):
                continue
            try:
                st = path.stat()
            except OSError:
                continue
            items.append((rel, st.st_mtime_ns, st.st_size))
    items.sort()
    return tuple(items)


def _topical_subset(signature: tuple) -> tuple:
    """Return only the topical entries from a memory_graph_signature.

    Filtering happens on the in-memory signature tuple so it costs one
    pass over ~1300 entries with no syscalls.
    """
    return tuple(item for item in signature if _is_topical(_folder_from_rel(item[0])))


def _folder_from_rel(rel: str) -> str:
    """Folder of a rel path like ``cortex-memory/people/alice.md`` → ``cortex-memory/people``.

    Matches the ``folder`` field that ``MemoryNode`` stores. A page of the second folder counts to the
    same one, so it has its colour, its filter and its part in the clusters.
    """
    parts = folders.home_id(rel).split("/")
    if len(parts) == 1:
        return parts[0]
    return "/".join(parts[:-1])


def _rel_to_node_id(rel: str) -> str:
    """``cortex-memory/people/alice.md`` → ``cortex-memory/people/alice``."""
    return rel[:-3] if rel.endswith(".md") else rel


def read_memory_graph(mind: pathlib.Path) -> tuple[list[MemoryNode], list[MemoryEdge]]:
    """Scan cortex-memory + legacy memory/ for wikilinks and return a graph.

    Memoized via the cache layers in ``_MemoryGraphCache``. Callers must
    treat the returned lists as read-only — mutating them would poison
    the cache across requests.

    Both roots are unioned so dated daily logs and legacy curated notes
    show up alongside the groomed wiki, inviting Alice to migrate/link
    them over time. Wikilinks resolve across both roots by title/slug.
    """
    nodes, edges, _ = load_memory_graph_bundle(mind)
    return nodes, edges


def load_memory_graph_bundle(
    mind: pathlib.Path,
) -> tuple[list[MemoryNode], list[MemoryEdge], dict[str, Any]]:
    """Return cached ``(nodes, edges, cluster_metrics)`` for ``mind``.

    Routes that need all three should call this rather than chaining
    ``read_memory_graph`` + ``compute_cluster_metrics`` so the bundle
    is consistent and the cluster reuse path actually fires. The
    returned ``cluster_metrics`` is a shared reference — callers must
    not mutate it (build a new decorated dict if you need to add fields).
    """
    global _memory_graph_cache
    sig = memory_graph_signature(mind)
    c = _memory_graph_cache
    if c is not None and c.signature == sig:
        return c.nodes, c.edges, c.cluster_metrics
    new_cache = _update_memory_graph_cache(mind, sig, c)
    _memory_graph_cache = new_cache
    return new_cache.nodes, new_cache.edges, new_cache.cluster_metrics


def _update_memory_graph_cache(
    mind: pathlib.Path,
    new_sig: tuple,
    prev: _MemoryGraphCache | None,
) -> _MemoryGraphCache:
    """Build the next cache entry, reusing whatever ``prev`` still applies.

    Bodies are only re-read for added/changed files. Cluster metrics are
    reused when the topical subset of the signature hasn't shifted.
    Ghost nodes for unresolved wikilinks are rebuilt from scratch each
    call so any wikilink that newly resolves (or stops resolving) is
    reflected in one pass — re-resolving 1300 sources × handful of links
    is cheap (<10ms in practice).
    """
    topical_sig = _topical_subset(new_sig)

    new_stat: dict[str, tuple[int, int]] = {
        rel: (mtime, size) for rel, mtime, size in new_sig
    }
    if prev is not None:
        old_stat: dict[str, tuple[int, int]] = {
            rel: (mtime, size) for rel, mtime, size in prev.signature
        }
        nodes_by_id = dict(prev.nodes_by_id)
        file_wikilinks = dict(prev.file_wikilinks)
    else:
        old_stat = {}
        nodes_by_id = {}
        file_wikilinks = {}

    # Removed files: drop their nodes + cached wikilinks.
    for rel in old_stat.keys() - new_stat.keys():
        node_id = _rel_to_node_id(rel)
        nodes_by_id.pop(node_id, None)
        file_wikilinks.pop(node_id, None)

    # Added or changed files: re-read body + re-parse wikilinks.
    for rel, stat in new_stat.items():
        if old_stat.get(rel) == stat:
            continue
        path = mind / rel
        node_id = _rel_to_node_id(rel)
        folder = _folder_from_rel(rel)
        label = path.stem
        try:
            st = path.stat()
        except OSError:
            nodes_by_id.pop(node_id, None)
            file_wikilinks.pop(node_id, None)
            continue
        nodes_by_id[node_id] = MemoryNode(
            id=node_id,
            label=label,
            path=str(path),
            folder=folder,
            size=st.st_size,
            mtime=st.st_mtime,
        )
        body = _read_text(path)
        labels: list[str] = []
        for match in WIKILINK_RE.finditer(body):
            t = match.group(1).strip()
            if t:
                labels.append(t)
        file_wikilinks[node_id] = tuple(labels)

    # If nothing tracked, short-circuit.
    if not nodes_by_id:
        return _MemoryGraphCache(
            signature=new_sig,
            topical_signature=topical_sig,
            nodes_by_id=nodes_by_id,
            file_wikilinks=file_wikilinks,
            nodes=[],
            edges=[],
            cluster_metrics={},
        )

    # Label → first node_id lookup, for wikilink resolution.
    by_label: dict[str, str] = {}
    for nid, n in sorted(nodes_by_id.items(), key=lambda kv: kv[0].startswith(folders.SECOND + "/")):
        by_label.setdefault(n.label.lower(), nid)

    # Materialize edges + ghost nodes from the cached wikilink labels.
    full_nodes: dict[str, MemoryNode] = dict(nodes_by_id)
    edges: list[MemoryEdge] = []
    seen_edges: set[tuple[str, str]] = set()
    for src_id, target_labels in file_wikilinks.items():
        for target_label in target_labels:
            target_id = by_label.get(target_label.lower())
            if target_id is None:
                ghost_id = f"unresolved::{target_label}"
                if ghost_id not in full_nodes:
                    full_nodes[ghost_id] = MemoryNode(
                        id=ghost_id,
                        label=target_label,
                        path="",
                        folder="unresolved",
                        size=0,
                        mtime=0.0,
                    )
                target_id = ghost_id
            if src_id == target_id:
                continue
            edge = (src_id, target_id)
            if edge in seen_edges:
                continue
            seen_edges.add(edge)
            edges.append(MemoryEdge(source=src_id, target=target_id))

    nodes_list = list(full_nodes.values())

    # Cluster metrics: reuse iff the topical subset is byte-identical.
    # Non-topical edits (canvases, decisions-index, etc.) skip the
    # ~100ms label-propagation pass.
    if (
        prev is not None
        and prev.topical_signature == topical_sig
        and prev.cluster_metrics
    ):
        cluster_metrics = prev.cluster_metrics
    else:
        cluster_metrics = compute_cluster_metrics(nodes_list, edges)

    return _MemoryGraphCache(
        signature=new_sig,
        topical_signature=topical_sig,
        nodes_by_id=nodes_by_id,
        file_wikilinks=file_wikilinks,
        nodes=nodes_list,
        edges=edges,
        cluster_metrics=cluster_metrics,
    )


# Folders whose notes count as the "topical subgraph" for cluster
# diagnostics. Dailies are excluded — they bridge every domain by design and
# would force a hairball verdict regardless of topical linking discipline.
# Index/README notes at the cortex root, the legacy operational-instruction
# folders under memory/ (how-to-operate directives, one folder per domain),
# and unresolved ghosts are also excluded — none belong to a single
# topical lobe.
_TOPICAL_CORTEX = frozenset(
    {
        "cortex-memory/people",
        "cortex-memory/projects",
        "cortex-memory/reference",
        "cortex-memory/feedback",
        "cortex-memory/sources",
        "cortex-memory/conflicts",
        "cortex-memory/research",
    }
)


def _is_topical(folder: str) -> bool:
    if folder in _TOPICAL_CORTEX:
        return True
    # Legacy memory/sources and memory/projects fold into cortex-memory's
    # sources/projects categories — keep them topical.
    if folder.startswith("memory/sources") or folder.startswith("memory/projects"):
        return True
    return False


def compute_cluster_metrics(
    nodes: list[MemoryNode],
    edges: list[MemoryEdge],
    *,
    top_hub_count: int = 10,
    min_lobe_size: int = 3,
    max_iterations: int = 30,
) -> dict[str, Any]:
    """Compute cluster-quality metrics over the topical subgraph.

    A "healthy" graph has visible domain lobes (fitness, infra, projects,
    people…) linked sparingly through bridge notes. A hairball — one
    undifferentiated nebula — looks fine to vault_health (zero broken, zero
    orphans) because over-linking satisfies that signal trivially. These
    metrics give an actual cluster-quality reading.

    Returned keys:

    - ``modularity`` — Newman's Q on the label-propagation partition
      (range -0.5..1, in practice 0..1 for connected graphs). Above ~0.3
      means recognizable lobes; ~0.1 or below is a hairball.
    - ``cluster_count`` — number of distinct communities label-propagation
      settled on.
    - ``top_hubs`` — ten highest in-degree topical nodes. The bridge notes;
      candidates for a Stage C hub audit.
    - ``lobe_coverage`` — fraction of topical nodes that live in a cluster
      of size ``>= min_lobe_size``. Low coverage = lots of singletons /
      tiny pairs; high coverage = real lobes formed.
    - ``topical_node_count`` / ``topical_edge_count`` — sanity counters
      for the subgraph the rest of the metrics were computed over.

    Dailies, root-level index/README notes, operational-instruction
    folders under memory/, and unresolved ghosts are excluded.
    """
    topical_ids = {n.id for n in nodes if _is_topical(n.folder)}
    if not topical_ids:
        return {
            "modularity": 0.0,
            "cluster_count": 0,
            "top_hubs": [],
            "lobe_coverage": 0.0,
            "topical_node_count": 0,
            "topical_edge_count": 0,
        }

    topical_edges = [
        (e.source, e.target)
        for e in edges
        if e.source in topical_ids and e.target in topical_ids and e.source != e.target
    ]

    # Undirected adjacency. Directed edge dedup happens upstream in
    # read_memory_graph; here we collapse (a,b)/(b,a) pairs.
    neighbors: dict[str, set[str]] = {nid: set() for nid in topical_ids}
    for s, t in topical_edges:
        neighbors[s].add(t)
        neighbors[t].add(s)

    und_edges: set[tuple[str, str]] = set()
    for nid, ns in neighbors.items():
        for other in ns:
            und_edges.add((nid, other) if nid < other else (other, nid))
    m = len(und_edges)

    # Synchronous label propagation. Each node starts in its own community;
    # each sweep we read every node's current label simultaneously, then for
    # each node compute the most-common label among its neighbors. Ties
    # break by "stay if currently tied for top" first, otherwise lex-min on
    # the label string. Synchronous + stay-if-tied is deterministic and
    # avoids the iteration-order collapse that ruins the asynchronous
    # variant on small symmetric graphs (where a single bridge edge can
    # cascade two lobes into one cluster).
    labels: dict[str, str] = {nid: nid for nid in topical_ids}
    sorted_ids = sorted(topical_ids)
    for _ in range(max_iterations):
        new_labels: dict[str, str] = {}
        for nid in sorted_ids:
            ns = neighbors[nid]
            if not ns:
                new_labels[nid] = labels[nid]
                continue
            counts: dict[str, int] = {}
            for other in ns:
                lbl = labels[other]
                counts[lbl] = counts.get(lbl, 0) + 1
            top_count = max(counts.values())
            candidates = [lbl for lbl, c in counts.items() if c == top_count]
            current = labels[nid]
            if current in candidates:
                new_labels[nid] = current
            else:
                new_labels[nid] = min(candidates)
        if new_labels == labels:
            break
        labels = new_labels

    cluster_sizes: dict[str, int] = {}
    for lbl in labels.values():
        cluster_sizes[lbl] = cluster_sizes.get(lbl, 0) + 1
    cluster_count = len(cluster_sizes)
    nodes_in_lobes = sum(c for c in cluster_sizes.values() if c >= min_lobe_size)
    lobe_coverage = nodes_in_lobes / len(topical_ids)

    # Newman modularity on the label-propagation partition.
    if m == 0:
        modularity = 0.0
    else:
        degrees = {nid: len(ns) for nid, ns in neighbors.items()}
        L: dict[str, int] = {}
        K: dict[str, int] = {}
        for nid in topical_ids:
            K[labels[nid]] = K.get(labels[nid], 0) + degrees[nid]
        for s, t in und_edges:
            if labels[s] == labels[t]:
                L[labels[s]] = L.get(labels[s], 0) + 1
        two_m = 2 * m
        Q = 0.0
        for lbl, k_c in K.items():
            l_c = L.get(lbl, 0)
            Q += (l_c / m) - (k_c / two_m) ** 2
        modularity = Q

    # Top hubs = highest in-degree nodes restricted to the topical subgraph.
    # out_degree alongside in_degree distinguishes sinks (high in / low out)
    # from crossroads (high in / high out) — different recombination roles.
    in_deg: dict[str, int] = {}
    out_deg: dict[str, int] = {}
    for src, tgt in topical_edges:
        in_deg[tgt] = in_deg.get(tgt, 0) + 1
        out_deg[src] = out_deg.get(src, 0) + 1
    label_by_id = {n.id: n.label for n in nodes}
    folder_by_id = {n.id: n.folder for n in nodes}
    hub_ids = sorted(in_deg, key=lambda nid: (-in_deg[nid], nid))[:top_hub_count]
    top_hubs = [
        {
            "id": nid,
            "label": label_by_id.get(nid, nid),
            "folder": folder_by_id.get(nid, ""),
            "in_degree": in_deg[nid],
            "out_degree": out_deg.get(nid, 0),
        }
        for nid in hub_ids
    ]

    # ---- Per-cluster membership for the lobe view --------------------
    # Bucket label-propagation results into stable cluster IDs ("c0",
    # "c1", ...) ordered by size descending. Anything below min_lobe_size
    # collapses into a single "misc" lobe so the overview isn't drowned
    # in singletons. Cross-cluster edges are aggregated into weighted
    # pairs for the inter-bubble layer.
    members_by_lp: dict[str, list[str]] = {}
    for nid, lp in labels.items():
        members_by_lp.setdefault(lp, []).append(nid)

    real_lps = sorted(
        (lp for lp, mem in members_by_lp.items() if len(mem) >= min_lobe_size),
        key=lambda lp: (-len(members_by_lp[lp]), lp),
    )
    misc_lps = [lp for lp in members_by_lp if lp not in set(real_lps)]
    lp_to_cid: dict[str, str] = {lp: f"c{i}" for i, lp in enumerate(real_lps)}
    for lp in misc_lps:
        lp_to_cid[lp] = "misc"
    node_cluster: dict[str, str] = {nid: lp_to_cid[lp] for nid, lp in labels.items()}

    members_by_cid: dict[str, list[str]] = {}
    for nid, cid in node_cluster.items():
        members_by_cid.setdefault(cid, []).append(nid)

    def _dominant_folder(member_ids: list[str]) -> str:
        counts: dict[str, int] = {}
        for nid in member_ids:
            f = folder_by_id.get(nid, "")
            counts[f] = counts.get(f, 0) + 1
        if not counts:
            return ""
        return max(counts.items(), key=lambda kv: (kv[1], kv[0]))[0]

    # Build content-derived cluster_label v0 (top hub's label, kebab-cased,
    # `cl-` prefixed). v0 derives on every rebuild — it's not yet stable
    # across rebuilds (Phase 2 brings the Jaccard registry for that). When
    # a real lobe has no in-degree at all (no bridge note), fall back to
    # the cid string. Misc bucket has no meaningful label.
    # Date prefix (YYYY-MM-DD-) is stripped from the slug so dated daily
    # notes that happen to be the top hub don't produce labels like
    # cl-2026-05-04-truenas-host-down-diagnostic-runbook. If the strip
    # leaves a too-short slug (e.g. the top hub is just a bare date), keep
    # the date so the label still has content.
    _DATE_PREFIX = re.compile(r"^\d{4}-\d{2}-\d{2}-")

    def _kebab(s: str) -> str:
        out = []
        prev_dash = False
        for ch in s.lower():
            if ch.isalnum():
                out.append(ch)
                prev_dash = False
            elif not prev_dash:
                out.append("-")
                prev_dash = True
        return "".join(out).strip("-") or "unnamed"

    def _label_for_hub(hub_label: str) -> str:
        slug = _kebab(hub_label)
        stripped = _DATE_PREFIX.sub("", slug)
        # Don't strip if the result would be too short to carry meaning.
        if len(stripped) >= 4:
            slug = stripped
        return f"cl-{slug}"

    clusters_out: list[dict[str, Any]] = []
    cluster_label_by_cid: dict[str, str] = {}
    # Real lobes first, in size-desc order; misc bucket last (only if it exists).
    cid_order = [f"c{i}" for i in range(len(real_lps))]
    if "misc" in members_by_cid:
        cid_order.append("misc")
    for cid in cid_order:
        member_ids = members_by_cid.get(cid, [])
        if not member_ids:
            continue
        # Per-cluster top hubs by in-degree (within topical subgraph).
        local_hubs_ids = sorted(
            (nid for nid in member_ids if nid in in_deg),
            key=lambda nid: (-in_deg[nid], nid),
        )[:5]
        if cid == "misc":
            cluster_label = "cl-misc"
        elif local_hubs_ids:
            cluster_label = _label_for_hub(
                label_by_id.get(local_hubs_ids[0], local_hubs_ids[0])
            )
        else:
            cluster_label = f"cl-{cid}"
        cluster_label_by_cid[cid] = cluster_label
        clusters_out.append(
            {
                "id": cid,
                "label": cluster_label,
                "size": len(member_ids),
                "is_misc": cid == "misc",
                "dominant_folder": _dominant_folder(member_ids),
                "member_ids": member_ids,
                "top_hubs": [
                    {
                        "id": nid,
                        "label": label_by_id.get(nid, nid),
                        "in_degree": in_deg.get(nid, 0),
                        "out_degree": out_deg.get(nid, 0),
                    }
                    for nid in local_hubs_ids
                ],
            }
        )

    # Cross-cluster edge weights — undirected pair → count of wikilinks
    # bridging the two lobes (either direction). Self-pairs skipped.
    # weight_normalized = weight / sqrt(|A| * |B|) — comparable across
    # lobe-size pairs, where raw weight is not. Both are surfaced;
    # "low coupling" only means something on the normalized form.
    cluster_size_by_cid = {
        cid: len(members_by_cid.get(cid, [])) for cid in members_by_cid
    }
    cross_pairs: dict[tuple[str, str], int] = {}
    for s, t in topical_edges:
        cs = node_cluster.get(s)
        ct = node_cluster.get(t)
        if not cs or not ct or cs == ct:
            continue
        key = (cs, ct) if cs < ct else (ct, cs)
        cross_pairs[key] = cross_pairs.get(key, 0) + 1
    cross_edges = []
    for (a, b), w in cross_pairs.items():
        sa = cluster_size_by_cid.get(a, 0)
        sb = cluster_size_by_cid.get(b, 0)
        denom = math.sqrt(sa * sb) if sa and sb else 0.0
        cross_edges.append(
            {
                "source": a,
                "target": b,
                "weight": w,
                "weight_normalized": round(w / denom, 4) if denom else 0.0,
            }
        )

    return {
        "modularity": round(modularity, 4),
        "cluster_count": cluster_count,
        "top_hubs": top_hubs,
        "lobe_coverage": round(lobe_coverage, 4),
        "topical_node_count": len(topical_ids),
        "topical_edge_count": m,
        "clusters": clusters_out,
        "cross_cluster_edges": cross_edges,
        "node_cluster": node_cluster,
    }


def search_memory(
    mind: pathlib.Path, query: str, limit: int = 25
) -> list[dict[str, Any]]:
    """Token-AND search across cortex-memory + legacy memory/.

    A note matches when *every* whitespace-separated token in the query
    appears (case-insensitive substring) somewhere in its label, frontmatter
    title/aliases/tags, or body. Hits in the strong haystack score 10×
    body hits; an all-strong match gets a +20 bonus so labelled hits float
    to the top. Returns ranked records `{id, label, title, score,
    matched_in}`. Body of the note is not returned — fetch via
    /api/memory/note for that.
    """
    tokens = [t.lower() for t in query.split() if t]
    if not tokens:
        return []

    results: list[dict[str, Any]] = []
    for root_name in _MEMORY_ROOTS:
        root = mind / root_name
        if not root.is_dir():
            continue
        for path in root.rglob("*.md"):
            try:
                rel = path.relative_to(mind).with_suffix("")
            except ValueError:
                continue
            body = _read_text(path)
            if not body:
                continue

            fm_match = FRONTMATTER_RE.match(body)
            if fm_match:
                fm_text = fm_match.group(1)
                body_text = body[fm_match.end() :]
            else:
                fm_text = ""
                body_text = body

            label = path.stem
            strong = (label + " " + fm_text).lower()
            weak = body_text.lower()

            score = 0
            strong_hits = 0
            weak_hits = 0
            for tok in tokens:
                if tok in strong:
                    strong_hits += 1
                    score += 10
                elif tok in weak:
                    weak_hits += 1
                    score += 1
                else:
                    score = 0
                    break

            if score == 0:
                continue
            if strong_hits == len(tokens):
                score += 20
                matched_in = "label/title/aliases"
            elif weak_hits == len(tokens):
                matched_in = "body"
            else:
                matched_in = "mixed"

            # Title from frontmatter, if any — used for display.
            title = ""
            for line in fm_text.splitlines():
                if line.startswith("title:"):
                    title = line.partition(":")[2].strip()
                    break

            results.append(
                {
                    "id": str(rel),
                    "label": label,
                    "title": title,
                    "score": score,
                    "matched_in": matched_in,
                }
            )

    results.sort(key=lambda r: (-r["score"], r["label"]))
    return results[:limit]


# ---------------------------------------------------------------------------
# Helpers


def _read_text(path: pathlib.Path) -> str:
    try:
        return path.read_text(errors="replace")
    except OSError:
        return ""


FRONTMATTER_RE = re.compile(r"^---\n(.*?)\n---\n", re.DOTALL)


def _parse_frontmatter(body: str) -> dict[str, str]:
    m = FRONTMATTER_RE.match(body)
    if not m:
        return {}
    out: dict[str, str] = {}
    for line in m.group(1).splitlines():
        if ":" in line:
            k, _, v = line.partition(":")
            out[k.strip()] = v.strip()
    return out


def _parse_trailer(body: str) -> dict[str, str]:
    """Extract the `resolved / verdict / action_taken / voiced_text` trailer
    that _archive_* writes on .handled files."""
    idx = body.rfind("\n---\n")
    if idx < 0:
        return {}
    trailer = body[idx + 5 :]
    out: dict[str, str] = {}
    for line in trailer.splitlines():
        if ":" in line:
            k, _, v = line.partition(":")
            out[k.strip()] = v.strip()
    return out


# ---------------------------------------------------------------------------
# Unified loader


def _file_size(path: pathlib.Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return -1


def _dir_signature(root: pathlib.Path) -> tuple:
    """Cheap fingerprint of a directory tree used for cache invalidation.

    Walks one level deep — enough for ``inner/{surface,emergency,notes,thoughts}``
    layouts: each has a flat top, plus optional ``.handled``/``.consumed`` /
    date-bucketed subdirs. We capture each visible directory's mtime + entry
    count, which is sensitive to file creation/deletion (the only mutations
    that happen here — files are written-once).
    """
    if not root.is_dir():
        return ()
    parts: list[tuple[str, float, int]] = []
    try:
        for sub in root.rglob("*"):
            if sub.is_dir():
                try:
                    st = sub.stat()
                except OSError:
                    continue
                try:
                    n = sum(1 for _ in sub.iterdir())
                except OSError:
                    n = 0
                parts.append((str(sub), st.st_mtime, n))
        try:
            st = root.stat()
            parts.append((str(root), st.st_mtime, sum(1 for _ in root.iterdir())))
        except OSError:
            pass
    except OSError:
        return ()
    parts.sort()
    return tuple(parts)


# Memoized merge of all event sources. The signature combines:
#   - JSONL file sizes (cheap stat; tail-parse cache handles diffs internally)
#   - Inner directory fingerprints (file-creation/deletion within the tree)
# Hit → return the cached merged+sorted list. Miss → rebuild.
@dataclass
class _LoadAllCache:
    signature: tuple
    events: list[UnifiedEvent]


_load_all_cache: _LoadAllCache | None = None


def load_all_signature(paths: Paths) -> tuple:
    """Cheap fingerprint of every source `load_all` reads.

    The SSE change-watcher polls this on a short tick and emits a
    ``change`` event whenever the value shifts, so live-update consumers
    (sidebar, wakes/turns first page) only refetch when there's actually
    something new to show.
    """
    return (
        _file_size(paths.thinking_log),
        _file_size(paths.speaking_log),
        _file_size(paths.turn_log),
        _dir_signature(paths.inner / "surface"),
        _dir_signature(paths.inner / "emergency"),
        _dir_signature(paths.inner / "notes"),
        _dir_signature(paths.inner / "thoughts"),
    )


def load_all(paths: Paths) -> list[UnifiedEvent]:
    global _load_all_cache
    sig = load_all_signature(paths)
    if _load_all_cache is not None and _load_all_cache.signature == sig:
        return _load_all_cache.events

    events: list[UnifiedEvent] = []
    events.extend(read_thinking(paths.thinking_log))
    events.extend(read_speaking(paths.speaking_log))
    # Backfill: if speaking.log is empty but turn-log has history, include that.
    if not any(e.hemisphere == "speaking" for e in events):
        events.extend(read_turn_log(paths.turn_log))
    inner = paths.inner
    events.extend(read_surfaces(inner))
    events.extend(read_emergencies(inner))
    events.extend(read_notes(inner))
    events.extend(read_thoughts(inner))
    events.sort(key=lambda e: e.ts)

    _load_all_cache = _LoadAllCache(signature=sig, events=events)
    return events


def now() -> float:
    return time.time()


# ---------------------------------------------------------------------------
# Currently-running jobs (the /running tab)
#
# A "job" is anything observable that has a start signal but no matching
# completion signal yet. Kinds:
#   - wake:       thinking wake (one at a time, serial)
#   - experiment: alice-experiment dispatch (multiple possible)
#   - subagent:   speaking background_task_dispatch_request (multiple possible)
#   - talking:    speaking turn (signal/cli/discord/viewer-chat/...)
#   - sm_spawn:   SM-dispatcher claude worker spawned for an sm:selected issue
# Jobs older than ``stale_threshold_s`` are dropped — they're zombies
# from crashed runtimes, not actually-running work.


@dataclass
class RunningJob:
    kind: str  # "wake" | "experiment" | "subagent" | "talking" | "sm_spawn"
    job_id: str
    started_at: float  # unix ts
    elapsed_s: float
    what: str  # one-line description
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "job_id": self.job_id,
            "started_at": self.started_at,
            "elapsed_s": self.elapsed_s,
            "what": self.what,
            "detail": self.detail,
        }


def _read_jsonl_tail(
    path: pathlib.Path, max_bytes: int = 8 * 1024 * 1024
) -> Iterator[dict[str, Any]]:
    """Yield JSONL records from the LAST ``max_bytes`` of ``path`` in
    forward order. Drops the first (probably partial) line so a
    truncated open record at the seek boundary doesn't poison parsing.

    Used by the running-jobs scanner so it doesn't have to walk the
    full 1+ GB thinking.log on every 10s page refresh — the only
    relevant events are within the last ~2h, which fits comfortably
    in 8 MB even on the busiest day.
    """
    if not path.is_file():
        return
    try:
        size = path.stat().st_size
        with path.open("rb") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
                f.readline()  # drop the partial leading line
            for raw in f:
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    yield json.loads(line)
                except json.JSONDecodeError:
                    continue
    except OSError:
        return


def _open_wakes(
    thinking_log: pathlib.Path,
    cutoff_ts: float,
    now_ts: float,
) -> list[RunningJob]:
    """Thinking is serial — at most one wake open at a time. Tail-scan
    the log and track the last unmatched wake_start. If a closing
    event (wake_end / timeout / exception) follows it, the wake is
    done.
    """
    open_start: dict[str, Any] | None = None
    for rec in _read_jsonl_tail(thinking_log):
        event = rec.get("event") or ""
        if event == "wake_start":
            open_start = rec
        elif event in ("wake_end", "timeout", "exception"):
            open_start = None
    if open_start is None:
        return []
    ts = float(open_start.get("ts") or 0.0)
    if ts < cutoff_ts:
        return []
    model = open_start.get("model") or "?"
    budget = open_start.get("max_seconds")
    what = f"thinking wake · model={model}"
    if budget:
        what += f" · budget={budget}s"
    return [
        RunningJob(
            kind="wake",
            job_id=f"wake-{int(ts)}",
            started_at=ts,
            elapsed_s=max(0.0, now_ts - ts),
            what=what,
            detail={"model": model, "max_seconds": budget},
        )
    ]


# Speaking turn events follow a uniform shape: ``<channel>_turn_start``
# opens, ``<channel>_turn_end`` closes, both carry the same ``turn_id``.
# These are the kinds we expect to see — anything ending in
# ``_turn_start`` matches the suffix-rule in _open_speaking_turns and
# this list is for the kind label / display only.
_SPEAKING_KIND_LABELS = {
    "signal": "signal",
    "cli": "cli",
    "discord": "discord",
    "a2a": "a2a",
    "link": "partner",
    "viewer_chat": "viewer-chat",
    "modern_mud": "modern-mud",
    "viewer-chat": "viewer-chat",
    "surface": "surface",
    "emergency": "emergency",
    "background_task": "bg-task",
}


def _open_speaking_turns(
    speaking_log: pathlib.Path,
    cutoff_ts: float,
    now_ts: float,
) -> list[RunningJob]:
    """Track ``<channel>_turn_start`` events by ``turn_id``; remove on
    ``<channel>_turn_end``. Surviving turn_ids above ``cutoff_ts`` are
    still in flight — the "talking runs" the operator wants visible
    when Alice is mid-Bash-loop on a Signal message and not yet
    replying.
    """
    open_by_turn_id: dict[str, tuple[str, dict[str, Any]]] = {}
    for rec in _read_jsonl_tail(speaking_log):
        event = rec.get("event") or ""
        tid = rec.get("turn_id")
        if not tid:
            continue
        if event.endswith("_turn_start"):
            kind_raw = event[: -len("_turn_start")]
            open_by_turn_id[tid] = (kind_raw, rec)
        elif event.endswith("_turn_end"):
            open_by_turn_id.pop(tid, None)
    out: list[RunningJob] = []
    for tid, (kind_raw, rec) in open_by_turn_id.items():
        ts = float(rec.get("ts") or 0.0)
        if ts < cutoff_ts:
            continue
        kind_label = _SPEAKING_KIND_LABELS.get(kind_raw, kind_raw)
        sender = (
            rec.get("sender_name")
            or rec.get("display_name")
            or rec.get("principal_id")
            or "?"
        )
        inbound = (rec.get("inbound") or "").strip().replace("\n", " ")[:140]
        if inbound:
            what = f"{kind_label} · {sender}: {inbound}"
        else:
            what = f"{kind_label} turn from {sender}"
        out.append(
            RunningJob(
                kind="talking",
                job_id=tid,
                started_at=ts,
                elapsed_s=max(0.0, now_ts - ts),
                what=what,
                detail={
                    "channel_kind": kind_raw,
                    "sender_name": sender,
                    "inbound_chars": rec.get("inbound_chars"),
                },
            )
        )
    return out


def _open_subagents(
    speaking_log: pathlib.Path,
    cutoff_ts: float,
    now_ts: float,
) -> list[RunningJob]:
    """Track ``background_task_dispatch_request`` events by handle;
    remove on ``background_task_dispatch_complete``. Surviving handles
    above ``cutoff_ts`` are still running."""
    open_by_handle: dict[str, dict[str, Any]] = {}
    for rec in _read_jsonl_tail(speaking_log):
        event = rec.get("event") or ""
        handle = rec.get("handle")
        if not handle:
            continue
        if event == "background_task_dispatch_request":
            open_by_handle[handle] = rec
        elif event == "background_task_dispatch_complete":
            open_by_handle.pop(handle, None)
    out: list[RunningJob] = []
    for handle, rec in open_by_handle.items():
        ts = float(rec.get("ts") or 0.0)
        if ts < cutoff_ts:
            continue
        desc = rec.get("description") or "(no description)"
        principal = rec.get("principal_name") or "?"
        out.append(
            RunningJob(
                kind="subagent",
                job_id=handle,
                started_at=ts,
                elapsed_s=max(0.0, now_ts - ts),
                what=f"{desc} · for {principal}",
                detail={
                    "description": desc,
                    "principal_name": principal,
                    "channel_transport": rec.get("channel_transport"),
                },
            )
        )
    return out


def _open_experiments(
    mind_dir: pathlib.Path,
    cutoff_ts: float,
    now_ts: float,
) -> list[RunningJob]:
    """An experiment is "open" if its state dir exists under
    ``inner/state/experiments/<id>/`` and no completion line exists for
    that id in ``inner/state/experiments.jsonl``. The runner appends to
    the jsonl only at completion, so jsonl presence = done.
    """
    state_dir = mind_dir / "inner/state/experiments"
    if not state_dir.is_dir():
        return []
    jsonl_path = mind_dir / "inner/state/experiments.jsonl"
    completed_ids: set[str] = set()
    if jsonl_path.is_file():
        for rec in _read_jsonl(jsonl_path):
            xid = rec.get("experiment_id")
            if xid:
                completed_ids.add(xid)
    out: list[RunningJob] = []
    for child in state_dir.iterdir():
        if not child.is_dir():
            continue
        xid = child.name
        if xid in completed_ids:
            continue
        # Use the state dir's mtime as the dispatch time — close enough
        # for the running view; the formal dispatched_at is only in the
        # card / jsonl, neither of which is written for in-flight runs.
        try:
            ts = child.stat().st_mtime
        except OSError:
            continue
        if ts < cutoff_ts:
            continue
        # Parse settings.json for hypothesis if available.
        what = f"experiment {xid}"
        settings_path = child / "settings.json"
        if settings_path.is_file():
            try:
                settings = json.loads(
                    settings_path.read_text(encoding="utf-8", errors="replace")
                )
                hypothesis = settings.get("hypothesis") or ""
                if hypothesis:
                    what = _trim(hypothesis, 140)
            except (OSError, json.JSONDecodeError):
                pass
        out.append(
            RunningJob(
                kind="experiment",
                job_id=xid,
                started_at=ts,
                elapsed_s=max(0.0, now_ts - ts),
                what=what,
                detail={"state_dir": str(child)},
            )
        )
    return out


# spawn dir layout: ``<spawn_dir>/spawn-<issue>-<unix_ts>/{pidfile,
# prompt.txt, stdout.log, stderr.log}``. The dispatcher reaps dead
# spawns into ``.finished/``; the running tab only ever needs the live
# (top-level) entries.
_SM_SPAWN_NAME_RE = re.compile(r"^spawn-(\d+)-(\d+)$")
# Finished dirs may have a ``.<n>`` collision-dedup suffix appended by
# ``count_running_spawns`` when two spawns for the same issue at the
# same unix-second land in ``.finished/`` back-to-back.
_SM_SPAWN_FINISHED_NAME_RE = re.compile(r"^spawn-(\d+)-(\d+)(?:\.\d+)?$")
_SM_SPAWN_ART_RE = re.compile(r"^Artifact type:\s*(art:\S+)", re.MULTILINE)


def _read_last_line(path: pathlib.Path, max_bytes: int = 16 * 1024) -> str:
    """Return the last non-blank line of ``path`` (or ``""``). Reads at
    most ``max_bytes`` from the tail, so it's safe on a streaming log
    that grows without bound."""
    try:
        size = path.stat().st_size
    except OSError:
        return ""
    if size == 0:
        return ""
    try:
        with path.open("rb") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
                f.readline()  # drop probable partial leading line
            tail = f.read()
    except OSError:
        return ""
    for raw in reversed(tail.splitlines()):
        line = raw.decode("utf-8", errors="replace").strip()
        if line:
            return line
    return ""


def _open_sm_spawns(
    spawn_dir: pathlib.Path,
    cutoff_ts: float,
    now_ts: float,
) -> list[RunningJob]:
    """A SM-dispatcher spawn is "open" if its ``pidfile`` points at a
    live PID. The dispatcher reaps dead spawns into ``.finished/`` on
    its next pass, but we also liveness-check here so a spawn that died
    between dispatcher passes doesn't linger on /running.
    """
    if not spawn_dir.is_dir():
        return []
    out: list[RunningJob] = []
    for child in spawn_dir.iterdir():
        if not child.is_dir() or child.name.startswith("."):
            continue
        m = _SM_SPAWN_NAME_RE.match(child.name)
        if not m:
            continue
        issue_number = int(m.group(1))
        pidfile = child / "pidfile"
        if not pidfile.is_file():
            continue
        try:
            pid = int(pidfile.read_text().strip())
        except (OSError, ValueError):
            continue
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            continue
        except PermissionError:
            # PID was recycled by the OS — original spawn is gone.
            continue
        except OSError:
            # Unexpected; be conservative and skip (rather than
            # mis-listing a possibly-dead spawn).
            continue
        try:
            ts = child.stat().st_mtime
        except OSError:
            try:
                ts = pidfile.stat().st_mtime
            except OSError:
                continue
        if ts < cutoff_ts:
            continue
        # Parse the artifact label out of prompt.txt — dispatcher writes
        # it as a literal ``Artifact type: art:<kind>`` line.
        art_label = "art:unknown"
        prompt_path = child / "prompt.txt"
        if prompt_path.is_file():
            try:
                text = prompt_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                text = ""
            am = _SM_SPAWN_ART_RE.search(text)
            if am:
                art_label = am.group(1)
        tail = _read_last_line(child / "stdout.log")
        if tail:
            what = f"#{issue_number} · {art_label} · {_trim(tail, 140)}"
        else:
            what = f"#{issue_number} · {art_label}"
        out.append(
            RunningJob(
                kind="sm_spawn",
                job_id=child.name,
                started_at=ts,
                elapsed_s=max(0.0, now_ts - ts),
                what=what,
                detail={
                    "issue_number": issue_number,
                    "art_label": art_label,
                    "pid": pid,
                    "spawn_dir": str(child),
                },
            )
        )
    return out


# ---------------------------------------------------------------------------
# Finished SM-dispatcher spawns (the timeline / history view)
#
# Once a spawn's process exits, ``count_running_spawns`` reaps its dir
# into ``<spawn_dir>/.finished/<spawn_id>/``. The finished history is
# whatever's currently in that subtree — we don't try to reconstruct
# state for spawn dirs that were cleaned up further.


@dataclass
class FinishedSmSpawn:
    """One reaped SM-dispatcher spawn — the historical analogue of the
    live ``RunningJob(kind="sm_spawn")``. Surfaced on the timeline /
    history view so finished SM runs are visible after the worker exits.
    """

    spawn_id: str
    issue_number: int
    art_label: str
    started_at: float  # unix ts parsed from the spawn dir name
    ended_at: float  # mtime of the reaped dir (close enough to exit ts)
    outcome_hint: str  # last non-blank line of stdout.log, or ""
    spawn_dir: str  # absolute path, for debug


def _history_sm_spawns(
    spawn_dir: pathlib.Path,
) -> list[FinishedSmSpawn]:
    """Walk every finished SM-dispatcher spawn and return one record per
    spawn, sorted newest-mtime first.

    Two on-disk shapes count as "finished":
      • ``<spawn_dir>/.finished/spawn-*/`` — already reaped.
      • ``<spawn_dir>/spawn-*/`` whose pidfile points to a process that
        is no longer running. Between a worker exiting and the
        dispatcher's next reap pass the spawn dir sits at the top level
        with a stale pidfile; without picking it up here, ``/api/runs/
        {id}`` 404s during that gap (#143).

    Top-level dirs with a *live* pidfile are excluded — those are
    handled by ``_open_sm_spawns`` and surface on /running. Dirs whose
    name doesn't match the spawn naming convention are skipped silently.

    A missing or unparseable ``prompt.txt`` is non-fatal: the row is
    still included with ``art_label="art:unknown"``. The dispatcher
    writes ``prompt.txt`` before launching ``claude``, so its absence
    here is rare but possible (crash during launch, manual cleanup).
    """
    if not spawn_dir.is_dir():
        return []
    out: list[FinishedSmSpawn] = []
    finished_root = spawn_dir / ".finished"
    if finished_root.is_dir():
        for child in finished_root.iterdir():
            if not child.is_dir():
                continue
            m = _SM_SPAWN_FINISHED_NAME_RE.match(child.name)
            if not m:
                continue
            fs = _read_finished_sm_spawn(
                child,
                issue_number=int(m.group(1)),
                started_at=float(m.group(2)),
            )
            if fs is not None:
                out.append(fs)
    for child in spawn_dir.iterdir():
        if not child.is_dir() or child.name.startswith("."):
            continue
        m = _SM_SPAWN_NAME_RE.match(child.name)
        if not m:
            continue
        if not _sm_spawn_pid_is_dead(child):
            continue
        fs = _read_finished_sm_spawn(
            child,
            issue_number=int(m.group(1)),
            started_at=float(m.group(2)),
        )
        if fs is not None:
            out.append(fs)
    out.sort(key=lambda r: r.ended_at, reverse=True)
    return out


def _sm_spawn_pid_is_dead(spawn_dir: pathlib.Path) -> bool:
    """True only when there's positive evidence the spawn process has
    exited: the pidfile exists, holds an integer, and ``kill(pid, 0)``
    raises ``ProcessLookupError`` (or ``PermissionError`` because the
    pid was recycled by an unrelated owner). Missing/unreadable pidfile
    returns False — that could be the brief window between ``mkdir``
    and ``write pidfile`` during spawn startup, so we'd rather under-
    surface a dir than mis-classify a spinning-up worker as ended.
    """
    pidfile = spawn_dir / "pidfile"
    if not pidfile.is_file():
        return False
    try:
        pid = int(pidfile.read_text().strip())
    except (OSError, ValueError):
        return False
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, PermissionError):
        return True
    except OSError:
        return False
    return False


def _read_finished_sm_spawn(
    child: pathlib.Path,
    *,
    issue_number: int,
    started_at: float,
) -> FinishedSmSpawn | None:
    """Build a ``FinishedSmSpawn`` for one spawn dir. Returns None when
    the dir's mtime can't be stat'd (dir disappeared mid-walk)."""
    try:
        ended_at = child.stat().st_mtime
    except OSError:
        return None
    art_label = "art:unknown"
    prompt_path = child / "prompt.txt"
    if prompt_path.is_file():
        try:
            text = prompt_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        am = _SM_SPAWN_ART_RE.search(text)
        if am:
            art_label = am.group(1)
    outcome_hint = _read_last_line(child / "stdout.log")
    return FinishedSmSpawn(
        spawn_id=child.name,
        issue_number=issue_number,
        art_label=art_label,
        started_at=started_at,
        ended_at=ended_at,
        outcome_hint=outcome_hint,
        spawn_dir=str(child),
    )


# Cap synthetic-event payloads so a runaway stdout.log doesn't blow up
# the JSON detail response. Anything over this is tail-truncated; the
# tail is far more useful than the head when triaging a worker that
# died at the end.
_SM_SPAWN_FILE_MAX_BYTES = 64 * 1024


def _sm_spawn_issue_number(spawn_id: str) -> int | None:
    """Pull the issue number out of a spawn id (``spawn-<N>-<ts>``).

    Returns None for unrecognized shapes — the caller treats that as
    "skip the GH timeline fetch", since we don't know which issue to
    query.
    """
    m = _SM_SPAWN_FINISHED_NAME_RE.match(spawn_id)
    if not m:
        return None
    try:
        return int(m.group(1))
    except (TypeError, ValueError):
        return None


def _find_sm_spawn_dir(
    paths: Paths, spawn_id: str
) -> pathlib.Path | None:
    """Locate the on-disk dir for an SM spawn, whether live or reaped.

    Live spawns live at ``<state>/sm-dispatcher-spawns/<spawn_id>/``;
    once reaped, the dispatcher moves them to
    ``<state>/sm-dispatcher-spawns/.finished/<spawn_id>/``. Try finished
    first since the history view is the more common entry point.
    """
    root = paths.state_dir / "sm-dispatcher-spawns"
    finished = root / ".finished" / spawn_id
    if finished.is_dir():
        return finished
    live = root / spawn_id
    if live.is_dir():
        return live
    return None


def sm_spawn_trace_events(
    spawn_dir: pathlib.Path,
    fallback_ts: float,
    *,
    repo: str | None = None,
    issue_number: int | None = None,
    fetch_timeline: "Callable[[str, int], list[dict[str, Any]]] | None" = None,
) -> list[UnifiedEvent]:
    """Build a synthetic event trace for an SM-dispatcher spawn.

    Combines three sources into one chronological feed:

      1. The spawn's prompt + stdout + stderr files (always shown so a
         worker that crashed before writing its session JSONL still has
         *something* visible in the modal).
      2. The worker's full claude session JSONL (if present): every
         tool call, every assistant text/thinking, every tool result —
         the same shape thinking-wakes already render. Issue #137.
      3. The issue's GitHub timeline (if ``repo`` and ``issue_number``
         are supplied and ``fetch_timeline`` resolves): label changes,
         ``[SM] *`` audit comments, PR cross-references — interleaved
         by timestamp with the worker's tool calls. Issue #137.

    Missing inputs are silently skipped — the trace degrades gracefully
    rather than 500ing the detail endpoint. ``fetch_timeline`` is
    injectable so tests can stub the gh-CLI dependency; the live caller
    (:mod:`viewer.main`) wires in :func:`fetch_issue_timeline_cached`.
    """
    out: list[UnifiedEvent] = []
    for filename, kind in (
        ("prompt.txt", "sm_prompt"),
        ("stdout.log", "sm_stdout"),
        ("stderr.log", "sm_stderr"),
    ):
        path = spawn_dir / filename
        if not path.is_file():
            continue
        try:
            raw = path.read_bytes()
        except OSError:
            continue
        truncated = False
        if len(raw) > _SM_SPAWN_FILE_MAX_BYTES:
            raw = raw[-_SM_SPAWN_FILE_MAX_BYTES:]
            truncated = True
        text = raw.decode("utf-8", errors="replace")
        if truncated:
            text = f"... [truncated to last {_SM_SPAWN_FILE_MAX_BYTES} bytes]\n" + text
        try:
            ts = path.stat().st_mtime
        except OSError:
            ts = fallback_ts
        summary = text.strip().splitlines()[0][:140] if text.strip() else f"{filename} (empty)"
        out.append(
            UnifiedEvent(
                ts=ts,
                hemisphere="sm",
                kind=kind,
                correlation_id=spawn_dir.name,
                summary=summary,
                detail={"filename": filename, "text": text},
            )
        )

    # Worker session JSONL — every tool call etc.
    out.extend(parse_worker_session_events(spawn_dir, fallback_ts))

    # Issue timeline — label changes + [SM] audit comments + PR linkage.
    if (
        fetch_timeline is not None
        and repo is not None
        and isinstance(issue_number, int)
        and issue_number > 0
    ):
        try:
            raw_events = fetch_timeline(repo, issue_number)
        except Exception:
            raw_events = []
        out.extend(
            _gh_timeline_to_events(
                raw_events, spawn_dir.name, fallback_ts
            )
        )

    out.sort(key=lambda e: e.ts)
    return out


# ---------------------------------------------------------------------------
# Worker session JSONL parser (issue #137)
#
# The SM dispatcher pre-mints a UUID session id per spawn, passes it to
# claude via ``--session-id``, and copies the resulting session JSONL
# into ``<spawn_dir>/session.jsonl`` at reap time. This block parses
# that JSONL into the same UnifiedEvent shape thinking-wakes use, so
# the existing trace renderer in events.js handles it without a new
# code path.

_WORKER_SESSION_FILENAME = "session.jsonl"
_WORKER_SESSION_ID_FILENAME = "session_id"
# Per-event payload truncation. Long tool inputs (full file contents
# from a Write call, large grep outputs in a result) would balloon the
# JSON detail response; cap at the same boundary as ``_SM_SPAWN_FILE_MAX_BYTES``
# but per-event so the cap composes with the file-level guard.
_WORKER_SESSION_TEXT_CAP = 8 * 1024


def _resolve_worker_session_jsonl(
    spawn_dir: pathlib.Path,
    *,
    projects_dir: pathlib.Path | None = None,
) -> pathlib.Path | None:
    """Find the worker's session JSONL.

    Prefers ``<spawn_dir>/session.jsonl`` (copied at reap time); falls
    back to globbing ``~/.claude/projects/*/<session_id>.jsonl`` if a
    ``session_id`` file is present but the JSONL hasn't been copied
    yet (live spawn, or a finished spawn from before the copy-at-reap
    landed). Returns None if neither path resolves.
    """
    in_spawn = spawn_dir / _WORKER_SESSION_FILENAME
    if in_spawn.is_file():
        return in_spawn
    sid_path = spawn_dir / _WORKER_SESSION_ID_FILENAME
    if not sid_path.is_file():
        return None
    try:
        session_id = sid_path.read_text().strip()
    except OSError:
        return None
    if not session_id:
        return None
    pdir = projects_dir or (pathlib.Path.home() / ".claude" / "projects")
    if not pdir.is_dir():
        return None
    for hit in pdir.glob(f"*/{session_id}.jsonl"):
        return hit
    return None


def _truncate_text(text: str, cap: int = _WORKER_SESSION_TEXT_CAP) -> str:
    if len(text) <= cap:
        return text
    return text[:cap] + f"\n... [truncated, {len(text) - cap} bytes]"


def _parse_iso_ts(s: str | None) -> float | None:
    if not isinstance(s, str) or not s:
        return None
    try:
        # Claude session JSONL uses Z-suffix UTC; datetime.fromisoformat
        # handles +00:00 but not Z directly until 3.11. Replace.
        normalized = s.replace("Z", "+00:00")
        return _dt.datetime.fromisoformat(normalized).timestamp()
    except ValueError:
        return None


def parse_worker_session_events(
    spawn_dir: pathlib.Path,
    fallback_ts: float,
    *,
    projects_dir: pathlib.Path | None = None,
) -> list[UnifiedEvent]:
    """Parse the worker's claude session JSONL into UnifiedEvents.

    Maps the SDK record shapes onto the kinds the trace renderer
    already knows about:

      * record ``type=user``       → ``user_message`` (initial prompt
        plus any tool results — the SDK packs tool_result blocks into
        user-shaped records)
      * record ``type=assistant``  → one event per content block:
          - ``thinking``    → ``thinking``
          - ``text``        → ``assistant_text``
          - ``tool_use``    → ``tool_use``
      * everything else (queue-operation, system, etc.) → skipped.

    The output is what the wake-trace renderer expects — the modal
    code path doesn't need any awareness that this came from an SM
    spawn rather than a thinking wake.
    """
    out: list[UnifiedEvent] = []
    jsonl = _resolve_worker_session_jsonl(spawn_dir, projects_dir=projects_dir)
    if jsonl is None:
        return out
    correlation_id = spawn_dir.name
    for rec in _read_jsonl(jsonl):
        rtype = rec.get("type")
        ts = _parse_iso_ts(rec.get("timestamp")) or fallback_ts
        if rtype == "user":
            msg = rec.get("message") or {}
            content = msg.get("content")
            if isinstance(content, str):
                text = content.strip()
                if not text:
                    continue
                out.append(
                    UnifiedEvent(
                        ts=ts,
                        hemisphere="sm",
                        kind="user_message",
                        correlation_id=correlation_id,
                        summary=text.splitlines()[0][:140],
                        detail={"text": _truncate_text(text)},
                    )
                )
            elif isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    btype = block.get("type")
                    if btype == "tool_result":
                        result = block.get("content")
                        if isinstance(result, list):
                            parts: list[str] = []
                            for sub in result:
                                if isinstance(sub, dict) and sub.get("type") == "text":
                                    parts.append(str(sub.get("text", "")))
                            text = "\n".join(parts)
                        else:
                            text = str(result or "")
                        is_error = bool(block.get("is_error"))
                        kind = "result"
                        summary = (
                            ("error · " if is_error else "")
                            + (text.strip().splitlines()[0][:140] if text.strip() else "(empty result)")
                        )
                        out.append(
                            UnifiedEvent(
                                ts=ts,
                                hemisphere="sm",
                                kind=kind,
                                correlation_id=correlation_id,
                                summary=summary,
                                detail={
                                    "text": _truncate_text(text),
                                    "tool_use_id": block.get("tool_use_id"),
                                    "is_error": is_error,
                                },
                            )
                        )
                    elif btype == "text":
                        text = str(block.get("text", "")).strip()
                        if not text:
                            continue
                        out.append(
                            UnifiedEvent(
                                ts=ts,
                                hemisphere="sm",
                                kind="user_message",
                                correlation_id=correlation_id,
                                summary=text.splitlines()[0][:140],
                                detail={"text": _truncate_text(text)},
                            )
                        )
        elif rtype == "assistant":
            msg = rec.get("message") or {}
            content = msg.get("content") or []
            if not isinstance(content, list):
                continue
            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "thinking":
                    text = str(block.get("thinking", "")).strip()
                    if not text:
                        continue
                    out.append(
                        UnifiedEvent(
                            ts=ts,
                            hemisphere="sm",
                            kind="thinking",
                            correlation_id=correlation_id,
                            summary=text.splitlines()[0][:140],
                            detail={"text": _truncate_text(text)},
                        )
                    )
                elif btype == "text":
                    text = str(block.get("text", "")).strip()
                    if not text:
                        continue
                    out.append(
                        UnifiedEvent(
                            ts=ts,
                            hemisphere="sm",
                            kind="assistant_text",
                            correlation_id=correlation_id,
                            summary=text.splitlines()[0][:140],
                            detail={"text": _truncate_text(text)},
                        )
                    )
                elif btype == "tool_use":
                    name = block.get("name") or "?"
                    tool_input = block.get("input")
                    out.append(
                        UnifiedEvent(
                            ts=ts,
                            hemisphere="sm",
                            kind="tool_use",
                            correlation_id=correlation_id,
                            summary=f"{name}",
                            detail={
                                "name": name,
                                "input": tool_input,
                                "id": block.get("id"),
                            },
                        )
                    )
    return out


# ---------------------------------------------------------------------------
# GitHub issue timeline (issue #137)
#
# Pulls label changes, [SM] audit comments, and cross-referenced PR
# events for one issue and converts them into UnifiedEvents that
# interleave with the worker's session events on the spawn-detail
# trace. ``gh api`` is the transport; we cache for 60s per issue so
# the modal is snappy on re-open without burning rate limit.

_GH_TIMELINE_CACHE: dict[tuple[str, int], tuple[float, list[dict[str, Any]]]] = {}
_GH_TIMELINE_TTL_S = 60.0
_GH_TIMELINE_TIMEOUT_S = 8


def fetch_issue_timeline_cached(
    repo: str,
    issue_number: int,
    *,
    now_ts: Callable[[], float] = time.time,
    runner: "Callable[[list[str]], str] | None" = None,
    ttl_s: float = _GH_TIMELINE_TTL_S,
) -> list[dict[str, Any]]:
    """Return the raw ``gh api`` timeline payload for one issue.

    Cached per ``(repo, issue_number)`` for ``ttl_s`` seconds; SM spawns
    are short-lived so a 60s TTL is plenty. ``runner`` is injectable so
    tests don't shell out — the production caller passes the live
    ``_run_gh_timeline`` runner that calls the ``gh`` CLI.

    Returns an empty list if the call fails (the modal stays usable
    even if gh is missing or the network is down).
    """
    key = (repo, issue_number)
    now = now_ts()
    cached = _GH_TIMELINE_CACHE.get(key)
    if cached is not None and now - cached[0] < ttl_s:
        return cached[1]
    if runner is None:
        runner = _run_gh_timeline
    try:
        out = runner(
            [
                "gh",
                "api",
                "--paginate",
                f"repos/{repo}/issues/{issue_number}/timeline",
            ]
        )
        events = json.loads(out)
        if not isinstance(events, list):
            events = []
    except Exception:
        events = []
    _GH_TIMELINE_CACHE[key] = (now, events)
    return events


def _run_gh_timeline(args: list[str]) -> str:
    """Run a ``gh api`` command, return stdout.

    Wrapped in a function so :func:`fetch_issue_timeline_cached` can
    inject a fake without monkeypatching subprocess globally. Raises
    on non-zero exit so the caller's try/except suppresses to an
    empty timeline.
    """
    proc = subprocess.run(
        args,
        check=False,
        capture_output=True,
        text=True,
        timeout=_GH_TIMELINE_TIMEOUT_S,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"gh exited {proc.returncode}: {proc.stderr.strip()[:200]}"
        )
    return proc.stdout


def _gh_timeline_to_events(
    raw: list[dict[str, Any]],
    correlation_id: str,
    fallback_ts: float,
) -> list[UnifiedEvent]:
    """Convert a ``gh api .../timeline`` payload to UnifiedEvents.

    Filters down to the events that meaningfully tell the SM lifecycle
    story:

      * ``commented`` — only ``[SM] ...`` audit comments (not noise)
      * ``labeled`` / ``unlabeled`` — only ``sm:*`` and ``art:*`` labels
      * ``cross-referenced`` — PR linkage events
      * ``closed`` / ``reopened`` — issue lifecycle

    Other events (assigned, milestoned, mentioned, ...) are dropped to
    keep the trace dense. ``correlation_id`` is the spawn id so the
    rendered rows visually group with the rest of the spawn's trace.
    """
    out: list[UnifiedEvent] = []
    for ev in raw:
        if not isinstance(ev, dict):
            continue
        kind_raw = ev.get("event")
        ts_iso = ev.get("created_at") or ev.get("submitted_at")
        ts = _parse_iso_ts(ts_iso) or fallback_ts
        actor = ev.get("actor") or ev.get("user") or {}
        actor_login = (
            actor.get("login") if isinstance(actor, dict) else None
        ) or "unknown"
        if kind_raw == "commented":
            body = ev.get("body") or ""
            if not body.startswith("[SM] "):
                continue
            first_line = body.strip().splitlines()[0][:140] if body.strip() else "(empty)"
            out.append(
                UnifiedEvent(
                    ts=ts,
                    hemisphere="sm",
                    kind="gh_comment",
                    correlation_id=correlation_id,
                    summary=first_line,
                    detail={
                        "actor": actor_login,
                        "text": _truncate_text(body),
                        "html_url": ev.get("html_url"),
                    },
                )
            )
        elif kind_raw in ("labeled", "unlabeled"):
            label = ev.get("label") or {}
            name = label.get("name") if isinstance(label, dict) else None
            if not isinstance(name, str):
                continue
            if not (name.startswith("sm:") or name.startswith("art:")):
                continue
            verb = "labeled" if kind_raw == "labeled" else "unlabeled"
            out.append(
                UnifiedEvent(
                    ts=ts,
                    hemisphere="sm",
                    kind="gh_event",
                    correlation_id=correlation_id,
                    summary=f"{verb} {name} by {actor_login}",
                    detail={
                        "subtype": kind_raw,
                        "label": name,
                        "actor": actor_login,
                    },
                )
            )
        elif kind_raw == "cross-referenced":
            source = ev.get("source") or {}
            issue_ref = (
                source.get("issue") if isinstance(source, dict) else None
            ) or {}
            ref_num = issue_ref.get("number")
            ref_url = issue_ref.get("html_url")
            is_pr = isinstance(issue_ref.get("pull_request"), dict)
            label_word = "PR" if is_pr else "issue"
            summary = f"linked from {label_word} #{ref_num}" if ref_num else "cross-reference"
            out.append(
                UnifiedEvent(
                    ts=ts,
                    hemisphere="sm",
                    kind="gh_event",
                    correlation_id=correlation_id,
                    summary=summary,
                    detail={
                        "subtype": "cross-referenced",
                        "ref_number": ref_num,
                        "ref_url": ref_url,
                        "is_pr": is_pr,
                        "actor": actor_login,
                    },
                )
            )
        elif kind_raw in ("closed", "reopened", "merged"):
            out.append(
                UnifiedEvent(
                    ts=ts,
                    hemisphere="sm",
                    kind="gh_event",
                    correlation_id=correlation_id,
                    summary=f"{kind_raw} by {actor_login}",
                    detail={
                        "subtype": kind_raw,
                        "actor": actor_login,
                        "commit_id": ev.get("commit_id"),
                    },
                )
            )
    return out


def list_running_jobs(
    paths: Paths,
    now_ts: float | None = None,
    stale_threshold_s: int = 7200,
) -> list[RunningJob]:
    """Return all jobs currently in flight, sorted newest start first.

    Jobs are detected by absence of a completion signal:
      - thinking wakes: ``wake_start`` without matching ``wake_end`` /
        ``timeout`` / ``exception``
      - experiments: state dir under ``inner/state/experiments/<id>/``
        without a completion line in ``experiments.jsonl``
      - speaking sub-agents: ``background_task_dispatch_request``
        without matching ``background_task_dispatch_complete`` by handle
      - SM-dispatcher spawns: ``<state>/sm-dispatcher-spawns/spawn-*/``
        whose ``pidfile`` points to a live PID

    Jobs whose start signal is older than ``stale_threshold_s`` are
    treated as zombies (crashed runtime, never completed) and dropped.
    The default of two hours is generous enough to catch a 30-minute
    experiment timeout plus normal queueing, but cuts off forgotten state.
    """
    if now_ts is None:
        now_ts = time.time()
    cutoff = now_ts - stale_threshold_s
    jobs: list[RunningJob] = []
    jobs.extend(_open_wakes(paths.thinking_log, cutoff, now_ts))
    jobs.extend(_open_experiments(paths.mind_dir, cutoff, now_ts))
    jobs.extend(_open_subagents(paths.speaking_log, cutoff, now_ts))
    jobs.extend(_open_speaking_turns(paths.speaking_log, cutoff, now_ts))
    jobs.extend(
        _open_sm_spawns(
            paths.state_dir / "sm-dispatcher-spawns", cutoff, now_ts
        )
    )
    jobs.sort(key=lambda j: j.started_at, reverse=True)
    return jobs
