"""Hermes Agent sessions (``kernels.hermes_agent`` runs its CLI).

One SQLite database, ``$HERMES_HOME/state.db``, with the tables ``sessions`` and
``messages`` (read from the source of version 1.1.2). It is opened read-only.
Live rows have ``active = 1``: a rewind or a compaction in place clears it, and
the summary that stands in is marked ``_compressed_summary``. A compaction can
also go on in a new session, whose parent ended for the reason "compression".

``kernels.hermes`` (the plain chat endpoint) stores no sessions: every call is
one request with no history.
"""

from __future__ import annotations

import json
import os
import pathlib
import sqlite3
from collections import Counter
from contextlib import closing
from typing import Any, Optional

from .conversation import (
    Block,
    Conversation,
    Message,
    SessionImportError,
    Text,
    ToolCall,
    data_url_image,
    parse_args,
    to_ms,
)
from .source import Source, safe_id, same_dir

_JSON_PREFIX = "\x00json:"

Row = dict[str, Any]


class HermesAgentReader:
    harness = "hermes-agent"

    def find(self, session_id: str, cwd: str) -> Optional[Source]:
        home = os.environ.get("HERMES_HOME")
        path = (pathlib.Path(home) if home else pathlib.Path.home() / ".hermes") / "state.db"
        if not safe_id(session_id) or not path.is_file():
            return None
        with closing(_open(path)) as db:
            session = _session(db, session_id)
            # A chat_id means somebody's messenger chat, not a local session.
            if session is None or session.get("chat_id"):
                return None
            if not same_dir(str(session.get("cwd") or ""), cwd):
                return None
            return Source(self.harness, session_id, path, _fingerprint(db, session_id))

    def at_path(self, path: pathlib.Path, session_id: str) -> Optional[Source]:
        with path.open("rb") as fh:
            if fh.read(15) != b"SQLite format 3":
                return None
        if not session_id:
            raise SessionImportError("a Hermes database holds many sessions; name one as <path>#<id>")
        with closing(_open(path)) as db:
            if _session(db, session_id) is None:
                raise SessionImportError("no such session in this database")
            return Source(self.harness, session_id, path, _fingerprint(db, session_id))

    def read(self, source: Source) -> Conversation:
        with closing(_open(source.path)) as db:
            latest, _, top = source.fingerprint.rsplit(":", 2)
            session = _session(db, latest) or {}
            rows = _rows(
                db,
                "SELECT * FROM messages WHERE session_id = ? AND id <= ? ORDER BY id",
                latest,
                int(top) if top != "None" else 0,
            )
        conv = Conversation(self.harness, source.session_id, str(session.get("cwd") or ""), [])
        model = str(session.get("model") or "")
        for row in rows:
            if row.get("active", 1):
                self._add(conv, row, model)
        if not conv.messages and not conv.summary:
            raise SessionImportError("the session has no messages")
        return conv

    def _add(self, conv: Conversation, row: Row, model: str) -> None:
        role = row["role"]
        if role not in ("user", "assistant", "tool"):
            conv.left_out["harness_notes"] += 1
            return
        if any(row.get(k) for k in ("reasoning", "reasoning_content", "reasoning_details", "codex_reasoning_items")):
            conv.left_out["thinking_blocks"] += 1
        blocks = _content(row.get("content"), conv.left_out)
        # Copies of a message in a follow-on session keep its uid.
        mid = str(row.get("message_uid") or f"row{row['id']}")
        if row.get("_compressed_summary"):
            conv.summary = "\n".join(b.text for b in blocks if isinstance(b, Text))
            conv.summary_id = mid
            # Hermes keeps the first few messages in front of the summary.
            conv.left_out["older_messages"] += len(conv.messages)
            conv.messages.clear()
            return
        if role == "assistant":
            blocks += _calls(row.get("tool_calls"))
        if role != "tool" and not blocks:
            return
        conv.messages.append(
            Message(
                id=mid,
                role=role,
                blocks=blocks,
                at=to_ms(row.get("timestamp")),
                call_id=str(row.get("tool_call_id") or "") if role == "tool" else "",
                model=model if role == "assistant" else "",
            )
        )


def _open(path: pathlib.Path) -> sqlite3.Connection:
    db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
    db.row_factory = sqlite3.Row
    return db


def _rows(db: sqlite3.Connection, sql: str, *args: Any) -> list[Row]:
    return [dict(r) for r in db.execute(sql, args)]


def _session(db: sqlite3.Connection, session_id: str) -> Optional[Row]:
    return next(iter(_rows(db, "SELECT * FROM sessions WHERE id = ?", session_id)), None)


def _latest(db: sqlite3.Connection, session_id: str) -> str:
    """Follow compactions into the session the conversation goes on in."""
    seen = {session_id}
    while True:
        session = _session(db, session_id)
        if session is None or session.get("end_reason") != "compression":
            return session_id
        children = _rows(
            db, "SELECT * FROM sessions WHERE parent_session_id = ? ORDER BY started_at DESC", session_id
        )
        # A sub-agent's or a branched-off session is no continuation.
        follow = [
            c["id"]
            for c in children
            if c.get("source") == session.get("source")
            and not {"_delegate_from", "_branched_from"} & set(parse_args(c.get("model_config") or "{}"))
            and c["id"] not in seen
        ]
        if not follow:
            return session_id
        session_id = follow[0]
        seen.add(session_id)


def _fingerprint(db: sqlite3.Connection, session_id: str) -> str:
    latest = _latest(db, session_id)
    columns = {r["name"] for r in _rows(db, "PRAGMA table_info(messages)")}
    live = "SUM(active)" if "active" in columns else "COUNT(*)"
    [row] = _rows(
        db, f"SELECT {live} AS live, MAX(id) AS top FROM messages WHERE session_id = ?", latest
    )
    return f"{latest}:{row['live']}:{row['top']}"


def _content(content: Any, left_out: Counter[str]) -> tuple[Block, ...]:
    if isinstance(content, str) and content.startswith(_JSON_PREFIX):
        try:
            content = json.loads(content[len(_JSON_PREFIX) :])
        except ValueError:
            left_out["unreadable_lines"] += 1
            return ()
    out: list[Block] = []
    for part in content if isinstance(content, list) else [content]:
        if isinstance(part, str):
            part = {"text": part}
        if not isinstance(part, dict):
            continue
        url = part.get("image_url")
        image = data_url_image(url.get("url") if isinstance(url, dict) else url)
        if image is not None:
            out.append(image)
        elif isinstance(part.get("text"), str):
            if part["text"].strip():
                out.append(Text(part["text"]))
        else:
            left_out["unsupported_blocks"] += 1
            out.append(Text(f"[{part.get('type') or 'unknown'} left out]"))
    return tuple(out)


def _calls(raw: Any) -> tuple[ToolCall, ...]:
    """OpenAI-shaped ``tool_calls``, stored as JSON text."""
    try:
        calls = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return ()
    out = []
    for c in calls if isinstance(calls, list) else []:
        fn = c.get("function") if isinstance(c, dict) else None
        if isinstance(fn, dict):
            out.append(
                ToolCall(
                    str(c.get("id") or c.get("call_id") or ""),
                    str(fn.get("name") or "tool"),
                    parse_args(fn.get("arguments") or {}),
                )
            )
    return tuple(out)
