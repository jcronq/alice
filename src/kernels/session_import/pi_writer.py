"""Write a :class:`Conversation` as a pi session file (format version 3).

The format is in pi's ``docs/session-format.md`` and ``message-types.md``; the
files load in 0.71 and 1.11. The compaction summary, and a note on what did not
fit, become a pi ``compaction`` entry in front of the messages.

The session id is made from the source's harness and id, so importing the same
session again finds the first import. It is a *new* id on purpose: the source
harness does not know it, and so cannot pick up its own, older copy of a
conversation that has moved on here.

When the source changed in between (compared by its fingerprint, kept in the
header under ``importedFrom``):

* pi has added nothing yet → the file is written anew from the source;
* pi has gone on with it → what the source got after the last message we know
  is added at the end, and pi's own turns stay. If the source was compacted
  since, its new summary comes along as a message.
  A message we know is not looked at again, so a reply that was only half
  written at the first import stays as it was.
"""

from __future__ import annotations

import datetime
import fcntl
import hashlib
import json
import os
import pathlib
import re
import secrets
import time
import uuid
from collections import Counter
from contextlib import contextmanager
from typing import Any, Iterator, Optional

from .conversation import (
    Block,
    Conversation,
    Image,
    Message,
    Step,
    Text,
    ToolCall,
    keep_newest,
    read_jsonl,
    shorten_text,
    steps,
)
from .source import Source, same_dir

_NAMESPACE = uuid.UUID("5a0f6d0e-6a53-4b1c-9d5e-2f1f3a1c7b60")
# pi's own entry ids are 8 hex digits or a UUID, so this marks ours.
_ENTRY_PREFIX = "im-"
_HARNESS_NAMES = {"claude-code": "Claude Code", "codex": "Codex", "hermes-agent": "Hermes Agent"}

Entry = dict[str, Any]


def pi_session_id(harness: str, session_id: str) -> str:
    return str(uuid.uuid5(_NAMESPACE, f"{harness}:{session_id}"))


def session_file(session_dir: pathlib.Path, pi_id: str) -> Optional[pathlib.Path]:
    return next(iter(sorted(session_dir.glob(f"*_{pi_id}.jsonl"))), None)


def imported_header(path: pathlib.Path) -> Entry:
    """The file's header if we wrote it, else {}."""
    with path.open("rb") as fh:
        try:
            header = json.loads(fh.readline())
        except ValueError:
            return {}
    return header if isinstance(header, dict) and isinstance(header.get("importedFrom"), dict) else {}


def is_current(path: pathlib.Path, source: Source) -> bool:
    return imported_header(path).get("importedFrom", {}).get("fingerprint") == source.fingerprint


@contextmanager
def locked(session_dir: pathlib.Path) -> Iterator[None]:
    """One import at a time per session directory."""
    fd = os.open(session_dir / ".import.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def write(
    conv: Conversation, source: Source, session_dir: pathlib.Path, cwd: str, budget: int
) -> tuple[str, int]:
    """Returns ``("new" | "rewritten" | "continued" | "kept", messages written)``.

    Call it inside :func:`locked`. Counts what was dropped in ``conv.left_out``.
    """
    pi_id = pi_session_id(source.harness, source.session_id)
    path = session_file(session_dir, pi_id)
    all_steps = steps(conv.messages, conv.left_out)
    origin = {
        "harness": source.harness,
        "sessionId": source.session_id,
        "fingerprint": source.fingerprint,
    }
    if path is not None:
        rows = _rows(path)
        header = imported_header(path)
        if not header or not same_dir(str(header.get("cwd") or ""), cwd):
            raise FileExistsError("another session has this id")
        if any(not str(r.get("id")).startswith(_ENTRY_PREFIX) for r in rows[1:]):
            return _continue(conv, all_steps, path, rows, header, origin, budget)
    builder = _Builder(conv, parent=None, taken=set())
    # A summary that takes more than half would leave no room for the talk.
    summary = conv.summary.strip()
    if len(summary) > budget * 2:
        summary = shorten_text(summary, budget * 2)
        conv.left_out["shortened_summaries"] += 1
    kept = keep_newest(all_steps, budget - len(summary) // 4, conv.left_out)
    first_at = next((m.at for step in kept for m in step if m.at), int(time.time() * 1000))
    note = _note(conv, sum(map(len, all_steps)) - sum(map(len, kept)))
    if summary or note:
        builder.compaction("\n\n".join(t for t in (summary, note) if t), first_at)
    for step in kept:
        builder.step(step)
    created = _iso(first_at)
    header = {
        "type": "session",
        "version": 3,
        "id": pi_id,
        "timestamp": created,
        "cwd": cwd,
        "importedFrom": origin,
    }
    status = "new" if path is None else "rewritten"
    path = path or session_dir / f"{re.sub('[:.]', '-', created)}_{pi_id}.jsonl"
    _replace(path, [header, *builder.entries])
    return status, builder.messages


def _continue(
    conv: Conversation,
    all_steps: list[Step],
    path: pathlib.Path,
    rows: list[Entry],
    header: Entry,
    origin: Entry,
    budget: int,
) -> tuple[str, int]:
    known = {str(r.get("id")) for r in rows[1:]}
    last = next(
        (i for i in range(len(all_steps) - 1, -1, -1) if _entry_id(all_steps[i][0].id) in known), -1
    )
    fresh = keep_newest(all_steps[last + 1 :], budget, conv.left_out)
    builder = _Builder(conv, parent=str(rows[-1]["id"]) if len(rows) > 1 else None, taken=known)
    if conv.summary and _entry_id(conv.summary_id) not in known:
        name = _HARNESS_NAMES.get(conv.harness, conv.harness)
        text = f"[Summary of this conversation from {name}, where it went on for a while]\n\n{conv.summary}"
        at = fresh[0][0].at if fresh else 0
        builder.step([Message(conv.summary_id, "user", (Text(text),), at)])
    for step in fresh:
        builder.step(step)
    _replace(path, [{**header, "importedFrom": origin}, *rows[1:], *builder.entries])
    return ("continued" if builder.entries else "kept"), builder.messages


def _note(conv: Conversation, missing: int) -> str:
    """Tells the model that its memory of the conversation has a gap."""
    if not missing:
        return ""
    name = _HARNESS_NAMES.get(conv.harness, conv.harness)
    after = " after this summary" if conv.summary else ""
    return (
        f"[This conversation was carried over from {name}. {missing} older messages{after} "
        "did not fit and were left out.]"
    )


class _Builder:
    def __init__(self, conv: Conversation, parent: Optional[str], taken: set[str]) -> None:
        self.entries: list[Entry] = []
        self.messages = 0
        self._conv = conv
        self._parent = parent
        self._taken = set(taken)
        self._call_ids: set[str] = set()
        self._at = 0

    def _add(self, source_id: str, at: int, entry: Entry) -> None:
        entry_id = _entry_id(source_id)
        n = 1
        while entry_id in self._taken:
            n += 1
            entry_id = _entry_id(f"{source_id}#{n}")
        self._taken.add(entry_id)
        self._at = at or self._at
        self.entries.append(
            {"id": entry_id, "parentId": self._parent, "timestamp": _iso(self._at), **entry}
        )
        self._parent = entry_id

    def compaction(self, text: str, at: int) -> None:
        """Its own id as ``firstKeptEntryId``: nothing in front is kept."""
        sid = self._conv.summary_id or "note"
        self._add(sid, at, {"type": "compaction", "summary": text, "tokensBefore": 0})
        self.entries[-1]["firstKeptEntryId"] = self._parent

    def step(self, step: Step) -> None:
        calls: list[tuple[str, str]] = []  # (id, name) in pi, in order
        for place, m in enumerate(step):
            at = m.at or self._at
            if m.role == "tool":
                call_id, name = calls[place - 1]
                message: Entry = {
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
                        name, args = _pi_call(self._conv.harness, b)
                        calls.append((self._call_id(m.id, b.id), name))
                        content.append(
                            {"type": "toolCall", "id": calls[-1][0], "name": name, "arguments": args}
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
                    "model": m.model or self._conv.harness,
                    "usage": {
                        "input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "totalTokens": 0,
                        "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": 0},
                    },
                    "stopReason": "toolUse" if m.calls else "stop",
                }
            else:
                message = {"role": "user", "content": [_content(b) for b in m.blocks]}
            message["timestamp"] = at
            self._add(m.id, m.at, {"type": "message", "message": message})
            self.messages += 1

    def _call_id(self, message_id: str, call_id: str) -> str:
        """Every provider takes up to 40 of these characters."""
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", call_id) or call_id in self._call_ids:
            call_id = "call_" + _digest(f"{message_id}:{call_id}:{len(self._call_ids)}")
        self._call_ids.add(call_id)
        return call_id


# Claude Code's file and shell tools exist on pi under other names, and the
# model copies the calls it sees. Any other name stays: the call is history and
# nothing looks it up.
_PI_TOOLS: dict[str, tuple[str, dict[str, str]]] = {
    "Bash": ("bash", {}),
    "Read": ("read", {"file_path": "path"}),
    "Write": ("write", {"file_path": "path"}),
    "Edit": ("edit", {"file_path": "path"}),
    "Grep": ("grep", {"-i": "ignoreCase", "-C": "context", "head_limit": "limit"}),
    "Glob": ("find", {}),
}


def _pi_call(harness: str, call: ToolCall) -> tuple[str, dict[str, Any]]:
    if harness != "claude-code" or call.name not in _PI_TOOLS:
        return re.sub(r"[^A-Za-z0-9_-]", "_", call.name)[:64] or "tool", call.args
    name, renamed = _PI_TOOLS[call.name]
    args = {renamed.get(k, k): v for k, v in call.args.items()}
    if name == "bash" and isinstance(args.get("timeout"), (int, float)):
        args["timeout"] = args["timeout"] / 1000  # pi counts in seconds
    if name == "edit" and "old_string" in args:
        args["edits"] = [{"oldText": args.pop("old_string"), "newText": args.pop("new_string", "")}]
    return name, args


def _text(text: str) -> Entry:
    return {"type": "text", "text": text}


def _content(block: Block) -> Entry:
    if isinstance(block, Image):
        return {"type": "image", "data": block.data, "mimeType": block.mime}
    return _text(block.text if isinstance(block, Text) else "")


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:20]


def _entry_id(source_id: str) -> str:
    return _ENTRY_PREFIX + _digest(source_id)


def _iso(ms: int) -> str:
    when = datetime.datetime.fromtimestamp(ms / 1000, datetime.timezone.utc)
    return when.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _rows(path: pathlib.Path) -> list[Entry]:
    rows = read_jsonl(path, path.stat().st_size, Counter())
    return [r for i, r in enumerate(rows) if i == 0 or isinstance(r.get("id"), str)]


def _replace(path: pathlib.Path, rows: list[Entry]) -> None:
    """Readable by the owner only, and never half written."""
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", errors="replace") as fh:
            for row in rows:
                fh.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


__all__ = [
    "imported_header",
    "is_current",
    "locked",
    "pi_session_id",
    "session_file",
    "write",
]
