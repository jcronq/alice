"""pi sessions, read and written (format version 3).

The format is in pi's ``docs/session-format.md`` and ``message-types.md``; what
is written here loads in 0.71 and 1.11. One JSONL file per session,
``<time>_<id>.jsonl``: a header with the working directory, then entries linked
by ``id`` / ``parentId``, the last one being the current position.
"""

from __future__ import annotations

import datetime
import json
import os
import pathlib
import re
import time
import uuid
from collections import Counter
from typing import Any, Optional

from .conversation import (
    Block,
    Conversation,
    Image,
    Message,
    SessionImportError,
    Text,
    ToolCall,
    parse_args,
    read_jsonl,
    to_ms,
)
from .source import (
    CallIds,
    Draft,
    Source,
    create_file,
    file_fingerprint,
    fingerprint_size,
    safe_id,
    same_dir,
    tool_name,
)
from .tools import from_pi, to_pi

Entry = dict[str, Any]

# Next to the mind's other state, so sessions survive a new container.
_SESSION_DIR_ENV = "ALICE_PI_SESSION_DIR"
_DEFAULT_SESSION_DIR = "/home/alice/alice-mind/inner/state/sessions"


def session_dir() -> pathlib.Path:
    return pathlib.Path(os.environ.get(_SESSION_DIR_ENV) or _DEFAULT_SESSION_DIR)


class PiStore:
    harness = "pi"

    # -- reading ----------------------------------------------------------

    def find(self, session_id: str, cwd: str) -> Optional[Source]:
        if not safe_id(session_id):
            return None
        for path in sorted(session_dir().glob(f"*_{session_id}.jsonl")):
            header = _header(path)
            if header.get("id") == session_id and same_dir(str(header.get("cwd") or ""), cwd):
                return Source(self.harness, session_id, path, file_fingerprint(path))
        return None

    def at_path(self, path: pathlib.Path, session_id: str) -> Optional[Source]:
        header = _header(path) if path.suffix == ".jsonl" else {}
        if not header.get("id"):
            return None
        return Source(self.harness, str(header["id"]), path, file_fingerprint(path))

    def read(self, source: Source) -> Conversation:
        header = _header(source.path)
        if header.get("version", 1) < 3:
            raise SessionImportError("this pi session is in an old format; open it in pi once")
        conv = Conversation(self.harness, source.session_id, str(header.get("cwd") or ""), [])
        edits: dict[str, Any] = {}
        entries = _active(_rows(source, conv.left_out)[1:])
        for e in entries:
            if e.get("type") == "context_edit":
                edits[str(e.get("targetId"))] = e.get("replacement")
        for e in entries:
            if e["id"] in edits:
                replacement = edits[e["id"]]
                if replacement is None:
                    conv.left_out["retracted_messages"] += 1
                    continue
                key = "message" if e.get("type") == "message" else None
                changed = {**(e[key] if key else e), "content": replacement.get("content")}
                e = {**e, key: changed} if key else changed
            self._add(conv, e)
        if not conv.messages and not conv.summary:
            raise SessionImportError("the session has no messages")
        return conv

    def _add(self, conv: Conversation, e: Entry) -> None:
        kind = e.get("type")
        at = to_ms(e.get("timestamp"))
        if kind == "compaction":
            conv.summary, conv.summary_id = str(e.get("summary") or ""), e["id"]
        elif kind == "branch_summary" and e.get("summary"):
            text = f"[Summary of another branch of this conversation]\n\n{e['summary']}"
            conv.messages.append(Message(e["id"], "user", (Text(text),), at))
        elif kind == "custom_message":
            conv.messages.append(Message(e["id"], "user", _blocks(conv, e.get("content")), at))
        elif kind == "message" and isinstance(e.get("message"), dict):
            self._add_message(conv, e["id"], at, e["message"])

    def _add_message(self, conv: Conversation, eid: str, at: int, m: Entry) -> None:
        role = m.get("role")
        blocks = _blocks(conv, m.get("content"))
        if role == "assistant":
            if m.get("stopReason") in ("error", "aborted"):
                conv.left_out["error_notices"] += 1  # pi doesn't replay these either
                return
            conv.messages.append(Message(eid, role, blocks, at, model=str(m.get("model") or "")))
        elif role == "toolResult":
            conv.messages.append(
                Message(
                    eid, "tool", blocks, at,
                    call_id=str(m.get("toolCallId") or ""), is_error=bool(m.get("isError")),
                )
            )
        elif role in ("user", "custom"):
            conv.messages.append(Message(eid, "user", blocks, at))
        elif role == "bashExecution" and not m.get("excludeFromContext"):
            text = f"Ran `{m.get('command')}`\n{m.get('output') or '(no output)'}"
            conv.messages.append(Message(eid, "user", (Text(text),), at))

    # -- writing ----------------------------------------------------------

    def write(self, draft: Draft) -> Source:
        rows = _rows(draft.after, Counter())[1:] if draft.after else []
        pi_id = str(uuid.uuid4())
        first = next((m.at for s in draft.steps for m in s if m.at), 0)
        created = _iso(first or int(time.time() * 1000))
        header = {"type": "session", "version": 3, "id": pi_id, "timestamp": created, "cwd": draft.cwd}
        if draft.after:
            header["parentSession"] = str(draft.after.path)
        out = _Chain(rows)
        if draft.summary and draft.after:  # the messages it is about are already here
            text = f"[Summary of what was said elsewhere in between]\n\n{draft.summary}"
            out.step([Message("", "user", (Text(text),), first)])
        elif draft.summary:
            # Its own id as firstKeptEntryId: nothing in front of it is kept.
            out.add(first, {"type": "compaction", "summary": draft.summary, "tokensBefore": 0})
            out.rows[-1]["firstKeptEntryId"] = out.rows[-1]["id"]
        for step in draft.steps:
            out.step(step)
        directory = session_dir()
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{re.sub('[:.]', '-', created)}_{pi_id}.jsonl"
        create_file(path, (json.dumps(r, ensure_ascii=False) for r in [header, *out.rows]))
        return Source(self.harness, pi_id, path, file_fingerprint(path))


class _Chain:
    """Entries, each one the child of the one before."""

    def __init__(self, rows: list[Entry]) -> None:
        self.rows = list(rows)
        self._ids = {str(r["id"]) for r in rows}
        self._at = max((to_ms(r.get("timestamp")) for r in rows), default=0)
        self._calls = CallIds(
            b.get("id")
            for r in rows
            if isinstance(r.get("message"), dict) and isinstance(r["message"].get("content"), list)
            for b in r["message"]["content"]
            if isinstance(b, dict)
        )

    def add(self, at: int, entry: Entry) -> None:
        entry_id = uuid.uuid4().hex[:8]
        while entry_id in self._ids:
            entry_id = uuid.uuid4().hex[:8]
        self._ids.add(entry_id)
        self._at = max(at, self._at)
        parent = self.rows[-1]["id"] if self.rows else None
        self.rows.append({"id": entry_id, "parentId": parent, "timestamp": _iso(self._at), **entry})

    def step(self, step: list[Message]) -> None:
        calls: list[tuple[str, str]] = []  # (id, name) in pi, in order
        for place, m in enumerate(step):
            message: Entry
            if m.role == "tool":
                call_id, name = calls[place - 1]
                message = {
                    "role": "toolResult",
                    "toolCallId": call_id,
                    "toolName": name,
                    "content": [_content(b) for b in m.blocks] or [_text("(no output)")],
                    "isError": m.is_error,
                }
            elif m.role == "assistant":
                content = []
                for b in m.blocks:
                    if isinstance(b, ToolCall):
                        name, args = to_pi(b)
                        calls.append((self._calls.new(b.id), tool_name(name)))
                        content.append(
                            {"type": "toolCall", "id": calls[-1][0], "name": calls[-1][1], "arguments": args}
                        )
                    elif isinstance(b, Text):  # pi has no images in replies
                        content.append(_text(b.text))
                message = {
                    "role": "assistant",
                    "content": content,
                    # Not the real provider: pi replays signatures and ids
                    # unchanged to the model it thinks they came from.
                    "api": "imported",
                    "provider": "imported",
                    "model": m.model or "unknown",
                    "usage": {
                        "input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "totalTokens": 0,
                        "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": 0},
                    },
                    "stopReason": "toolUse" if m.calls else "stop",
                }
            else:
                message = {"role": "user", "content": [_content(b) for b in m.blocks]}
            message["timestamp"] = max(m.at, self._at)
            self.add(m.at, {"type": "message", "message": message})


def _header(path: pathlib.Path) -> Entry:
    try:
        with path.open("rb") as fh:
            row = json.loads(fh.readline())
    except (OSError, ValueError):
        return {}
    return row if isinstance(row, dict) and row.get("type") == "session" else {}


def _rows(source: Source, left_out: Counter[str]) -> list[Entry]:
    rows = read_jsonl(source.path, fingerprint_size(source.fingerprint), left_out)
    return [r for i, r in enumerate(rows) if i == 0 or isinstance(r.get("id"), str)]


def _active(entries: list[Entry]) -> list[Entry]:
    """What pi's ``buildContextEntries`` selects: the way from the last entry to
    the root, from the last compaction on, with the entries that one kept."""
    by_id = {e["id"]: e for e in entries}
    path: list[Entry] = []
    seen: set[str] = set()
    entry = entries[-1] if entries else None
    while entry is not None and entry["id"] not in seen:
        seen.add(entry["id"])
        path.append(entry)
        entry = by_id.get(str(entry.get("parentId")))
    path.reverse()
    last = max((i for i, e in enumerate(path) if e.get("type") == "compaction"), default=-1)
    if last < 0:
        return path
    kept = [e for e in path[:last] if e.get("type") != "compaction"]
    first = next((i for i, e in enumerate(kept) if e["id"] == path[last].get("firstKeptEntryId")), len(kept))
    return [path[last], *kept[first:], *path[last + 1 :]]


def _blocks(conv: Conversation, content: Any) -> tuple[Block, ...]:
    out: list[Block] = []
    for b in content if isinstance(content, list) else [content]:
        if isinstance(b, str):
            b = _text(b)
        if not isinstance(b, dict):
            continue
        kind = b.get("type")
        if kind == "text":
            if str(b.get("text") or "").strip():
                out.append(Text(str(b["text"])))
        elif kind == "image":
            out.append(Image(str(b.get("data") or ""), str(b.get("mimeType") or "image/png")))
        elif kind == "toolCall":
            out.append(from_pi(str(b.get("id") or ""), str(b.get("name") or "tool"), parse_args(b.get("arguments"))))
        elif kind == "thinking":
            conv.left_out["thinking_blocks"] += 1
        else:
            conv.left_out["unsupported_blocks"] += 1
            out.append(Text(f"[{kind or 'unknown'} left out]"))
    return tuple(out)


def _text(text: str) -> Entry:
    return {"type": "text", "text": text}


def _content(block: Block) -> Entry:
    if isinstance(block, Image):
        return {"type": "image", "data": block.data, "mimeType": block.mime}
    return _text(block.text if isinstance(block, Text) else "")


def _iso(ms: int) -> str:
    when = datetime.datetime.fromtimestamp(ms / 1000, datetime.timezone.utc)
    return when.isoformat(timespec="milliseconds").replace("+00:00", "Z")
