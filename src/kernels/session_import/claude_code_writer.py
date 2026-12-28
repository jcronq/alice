"""Write a conversation as a new Claude Code session.

The format is not documented. What this relies on was read from Claude Code's
source and is held by ``tests/test_session_import_claude.py``, which has the
real CLI resume such a file and looks at the request it makes:

* a session is ``projects/<name of the cwd>/<id>.jsonl``, and the id must be in
  every entry;
* the newest user or assistant entry is where the conversation goes on, and
  ``parentUuid`` leads from there to the root;
* a ``compact_boundary`` without a parent, followed by an ``isCompactSummary``
  message, stands for everything before.

Thinking blocks are neither made up nor carried over from another model. When a
session goes back to the Claude session it came from, that one's own entries
are copied as they are, its thinking included.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import time
import uuid
from collections import Counter
from typing import Any, Optional

from .claude_code import DIR_NAME_MAX, SESSION_ENTRIES, active_branch, projects_dir, usable_entries
from .conversation import (
    Block,
    Image,
    Message,
    SessionImportError,
    Step,
    Text,
    ToolCall,
    read_jsonl,
    step_tokens,
    to_ms,
)
from .source import CallIds, Draft, Source, create_file, file_fingerprint, fingerprint_size, tool_name

Entry = dict[str, Any]

# The release whose entries these look like, and the newest one tested.
_VERSION = "2.1.331"


class ClaudeCodeWriter:
    harness = "claude-code"

    def write(self, draft: Draft) -> Source:
        cwd = os.path.realpath(draft.cwd)
        name = re.sub(r"[^a-zA-Z0-9]", "-", cwd)
        if len(name) > DIR_NAME_MAX:
            raise SessionImportError("the working directory's path is too long for Claude Code's store")
        sid = str(uuid.uuid4())
        out = _Entries(sid, cwd)
        if draft.after:
            out.copy(draft.after)
        if draft.summary:
            out.summary(draft.summary, next((m.at for s in draft.steps for m in s if m.at), 0))
        elif not out.parent and draft.steps and draft.steps[0][0].role != "user":
            # The API wants the first message to be a user's.
            out.user([_text("(The conversation starts with your message.)")], draft.steps[0][0].at)
        for step in draft.steps:
            out.step(step)
        directory = projects_dir() / name
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = directory / f"{sid}.jsonl"
        create_file(path, (json.dumps(r, ensure_ascii=False) for r in out.rows))
        return Source(self.harness, sid, path, file_fingerprint(path))


class _Entries:
    def __init__(self, sid: str, cwd: str) -> None:
        self.rows: list[Entry] = []
        self.parent: Optional[str] = None
        self._sid, self._cwd = sid, cwd
        self._at = 0
        self._size = 0  # tokens so far, roughly
        self._calls = CallIds()

    def copy(self, source: Source) -> None:
        """That session's entries, ids and all: they need to be unique only
        within a session, and its compactions refer to them."""
        rows = read_jsonl(source.path, fingerprint_size(source.fingerprint), Counter())
        self.rows = [{**r, "sessionId": self._sid} for r in rows if r.get("type") in SESSION_ENTRIES]
        entries, _ = usable_entries(self.rows, Counter())
        self.parent = active_branch(entries)[-1]["uuid"]
        self._at = max(to_ms(e.get("timestamp")) for e in entries.values())
        self._calls = CallIds(
            b.get("id")
            for e in entries.values()
            if isinstance(e.get("message"), dict) and isinstance(e["message"].get("content"), list)
            for b in e["message"]["content"]
            if isinstance(b, dict)
        )

    def _add(self, kind: str, at: int, **fields: Any) -> None:
        # The newest entry is the current one, so no two share a time.
        self._at = max(at or int(time.time() * 1000), self._at + 1)
        entry_id = str(uuid.uuid4())
        self.rows.append(
            {
                "parentUuid": self.parent,
                "isSidechain": False,
                "type": kind,
                "uuid": entry_id,
                "timestamp": _iso(self._at),
                "userType": "external",
                "entrypoint": "sdk-py",
                "cwd": self._cwd,
                "sessionId": self._sid,
                "version": _VERSION,
                "gitBranch": "",
                **fields,
            }
        )
        self.parent = entry_id

    def summary(self, text: str, at: int) -> None:
        self._size += len(text) // 4
        if self.parent:  # the messages it is about are already here
            self.user([_text(f"[Summary of what was said elsewhere in between]\n\n{text}")], at)
            return
        self._add(
            "system",
            at,
            subtype="compact_boundary",
            content="Conversation compacted",
            isMeta=False,
            level="info",
            compactMetadata={"trigger": "manual", "preTokens": 0},
        )
        self._add(
            "user",
            at,
            isVisibleInTranscriptOnly=True,
            isCompactSummary=True,
            message={"role": "user", "content": text},
        )

    def user(self, content: list[Entry], at: int, **fields: Any) -> None:
        self._add("user", at, message={"role": "user", "content": content}, **fields)

    def step(self, step: Step) -> None:
        self._size += step_tokens(step)
        head, results = step[0], step[1:]
        if head.role == "user":
            self.user([_content(b) for b in head.blocks], head.at)
            return
        content = []
        ids = []
        for b in head.blocks:
            if isinstance(b, ToolCall):
                ids.append(self._calls.new(b.id))
                content.append({"type": "tool_use", "id": ids[-1], "name": tool_name(b.name), "input": b.args})
            elif isinstance(b, Text):
                content.append(_text(b.text))
        self._add(
            "assistant",
            head.at,
            message={
                "id": f"msg_{uuid.uuid4().hex[:24]}",
                "type": "message",
                "role": "assistant",
                "model": head.model or "unknown",
                "content": content,
                "stop_reason": "tool_use" if ids else "end_turn",
                "stop_sequence": None,
                # Claude Code decides from the last reply's usage when to
                # compact, so it gets our estimate rather than a zero.
                "usage": {
                    "input_tokens": self._size,
                    "output_tokens": 0,
                    "cache_creation_input_tokens": 0,
                    "cache_read_input_tokens": 0,
                },
            },
        )
        # All results of one reply have to come in one message.
        if results:
            self.user(
                [_result(call_id, m) for call_id, m in zip(ids, results)],
                results[-1].at,
                sourceToolAssistantUUID=self.parent,
            )


def _result(call_id: str, m: Message) -> Entry:
    return {
        "type": "tool_result",
        "tool_use_id": call_id,
        "content": [_content(b) for b in m.blocks] or [_text("(no output)")],
        "is_error": m.is_error,
    }


def _text(text: str) -> Entry:
    return {"type": "text", "text": text}


def _content(block: Block) -> Entry:
    if isinstance(block, Image):
        source = {"type": "base64", "media_type": block.mime, "data": block.data}
        return {"type": "image", "source": source}
    return _text(block.text if isinstance(block, Text) else "")


def _iso(ms: int) -> str:
    when = datetime.datetime.fromtimestamp(ms / 1000, datetime.timezone.utc)
    return when.isoformat(timespec="milliseconds").replace("+00:00", "Z")
