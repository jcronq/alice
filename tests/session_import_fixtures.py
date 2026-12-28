"""Invented sessions in each harness's own storage format."""

from __future__ import annotations

import json
import pathlib
import re
import sqlite3
from typing import Any, Optional

import pytest

from kernels.session_import.conversation import Message, Text, ToolCall

PNG = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)


class ClaudeSession:
    """Writes entries the way Claude Code does: one block per entry."""

    def __init__(self, sid: str = "claude-1", cwd: str = "/tmp/garden") -> None:
        self.sid, self.cwd = sid, cwd
        self.rows: list[dict] = [{"type": "ai-title", "sessionId": sid, "aiTitle": "Garden"}]
        self.last: Optional[str] = None
        self._n = 0

    def add(self, kind: str, *, parent: Any = "last", **fields: Any) -> str:
        self._n += 1
        uuid = f"u{self._n}"
        self.rows.append(
            {
                "type": kind,
                "uuid": uuid,
                "parentUuid": self.last if parent == "last" else parent,
                "sessionId": self.sid,
                "cwd": self.cwd,
                "timestamp": f"2026-12-01T10:{self._n // 60:02d}:{self._n % 60:02d}.000Z",
                **fields,
            }
        )
        if not fields.get("isSidechain"):
            self.last = uuid
        return uuid

    def user(self, content: Any, **fields: Any) -> str:
        return self.add("user", message={"role": "user", "content": content}, **fields)

    def reply(self, mid: str, *blocks: dict, **fields: Any) -> list[str]:
        """One entry per block, all with the same message id."""
        parent = fields.pop("parent", "last")
        out = []
        for b in blocks:
            message = {"id": mid, "role": "assistant", "model": "claude-x", "content": [b]}
            out.append(self.add("assistant", parent=parent, message=message, **fields))
            parent = "last"
        return out

    def result(self, call_id: str, content: Any, **fields: Any) -> str:
        block = {"type": "tool_result", "tool_use_id": call_id, "content": content}
        return self.user([block], **fields)

    def note(self, **attachment: Any) -> str:
        return self.add("attachment", attachment=attachment)

    def compact(self, summary: str, **meta: Any) -> str:
        self.add("system", parent=None, subtype="compact_boundary", compactMetadata=meta)
        return self.user(summary, isCompactSummary=True, isVisibleInTranscriptOnly=True)

    def save(self, config: pathlib.Path) -> pathlib.Path:
        path = config / "projects" / re.sub(r"[^a-zA-Z0-9]", "-", self.cwd) / f"{self.sid}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(r) + "\n" for r in self.rows))
        return path


def text(t: str) -> dict:
    return {"type": "text", "text": t}


def thinking(t: str) -> dict:
    return {"type": "thinking", "thinking": t, "signature": "c2lnbmF0dXJl"}


def call(cid: str, name: str, **args: Any) -> dict:
    return {"type": "tool_use", "id": cid, "name": name, "input": args}


def garden(cwd: str, sid: str = "claude-1") -> ClaudeSession:
    """A short talk with a tool call, parallel calls and an image."""
    s = ClaudeSession(sid, cwd)
    s.user("How are the tomatoes?")
    s.reply("m1", thinking("secret plan"), text("Let me look."), call("t1", "Read", file_path="/plants/tomato.txt"))
    s.result("t1", "ripe on Friday")
    s.reply("m2", text("They are ripe on Friday."))
    s.user([text("And these two?"), {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG}}])
    one, two = s.reply("m3", call("t2", "Bash", command="weigh beans", timeout=5000), call("t3", "mcp__alice__water_plants", bed=2))
    s.result("t2", "3 kilos", parent=one)
    s.result("t3", [text("watered")], parent=two)
    s.reply("m4", text("Three kilos of beans, and bed two is watered."))
    return s


def codex_rollout(root: pathlib.Path, cwd: str, items: list[tuple[str, dict]], sid: str = "codex-1", **meta: Any) -> pathlib.Path:
    rows = [("session_meta", {"id": sid, "session_id": sid, "cwd": cwd, "source": "cli", **meta}), *items]
    path = root / "sessions" / "2026" / "12" / "01" / f"rollout-2026-12-01T10-00-00-{sid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(
            json.dumps({"timestamp": f"2026-12-01T10:00:{n:02d}.000Z", "type": kind, "payload": payload}) + "\n"
            for n, (kind, payload) in enumerate(rows)
        )
    )
    return path


def codex_message(role: str, t: str) -> tuple[str, dict]:
    kind = "output_text" if role == "assistant" else "input_text"
    return "response_item", {"type": "message", "role": role, "content": [{"type": kind, "text": t}]}


def hermes_db(home: pathlib.Path) -> sqlite3.Connection:
    """The columns the reader uses, as in Hermes Agent 1.1.2."""
    home.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(home / "state.db")
    db.executescript(
        """
        CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT NOT NULL, chat_id TEXT, model TEXT,
          model_config TEXT, parent_session_id TEXT, started_at REAL NOT NULL, end_reason TEXT, cwd TEXT);
        CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL,
          role TEXT NOT NULL, content TEXT, tool_call_id TEXT, tool_calls TEXT, tool_name TEXT,
          timestamp REAL NOT NULL, reasoning TEXT, _compressed_summary INTEGER NOT NULL DEFAULT 0,
          active INTEGER NOT NULL DEFAULT 1, compacted INTEGER NOT NULL DEFAULT 0, message_uid TEXT);
        """
    )
    return db


def hermes_session(db: sqlite3.Connection, sid: str, cwd: Optional[str], **fields: Any) -> None:
    _insert(db, "sessions", id=sid, source="cli", model="local-model", started_at=1.0, cwd=cwd, **fields)


def hermes_message(db: sqlite3.Connection, sid: str, role: str, content: Any, **fields: Any) -> None:
    if isinstance(content, list):
        content = "\x00json:" + json.dumps(content)
    _insert(db, "messages", **{"session_id": sid, "role": role, "content": content, "timestamp": 1_796_000_000.0, **fields})


def _insert(db: sqlite3.Connection, table: str, **row: Any) -> None:
    db.execute(f"INSERT INTO {table} ({','.join(row)}) VALUES ({','.join('?' * len(row))})", list(row.values()))
    db.commit()


@pytest.fixture(name="home")
def home_fixture(tmp_path, monkeypatch):
    """Empty stores for every harness, a working directory, a pi session dir."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path / "pi-agent"))
    monkeypatch.setenv("ALICE_PI_SESSION_DIR", str(tmp_path / "sessions"))
    (tmp_path / "work").mkdir()
    (tmp_path / "sessions").mkdir()
    return tmp_path


def pi_rows(home: pathlib.Path, pi_id: str) -> list[dict]:
    [path] = (home / "sessions").glob(f"*_{pi_id}.jsonl")
    return [json.loads(line) for line in path.read_text().splitlines()]


def said(messages: list[Message]) -> list[str]:
    """``role: text`` per message; calls as ``name(args)``."""
    out = []
    for m in messages:
        parts = []
        for b in m.blocks:
            if isinstance(b, Text):
                parts.append(b.text)
            elif isinstance(b, ToolCall):
                parts.append(f"{b.name}({json.dumps(b.args)})")
            else:
                parts.append("<image>")
        out.append(f"{m.role}: " + " | ".join(parts))
    return out


def assert_valid_pi(rows: list[dict]) -> None:
    """One chain, unique ids, each call followed by its own result."""
    assert rows[0]["type"] == "session" and rows[0]["version"] == 3
    ids = [r["id"] for r in rows[1:]]
    assert len(set(ids)) == len(ids)
    assert [r["parentId"] for r in rows[1:]] == [None, *ids[:-1]]
    waiting: list[tuple[str, str]] = []
    for r in rows[1:]:
        if r["type"] != "message":
            continue
        m = r["message"]
        if m["role"] == "toolResult":
            assert waiting.pop(0) == (m["toolCallId"], m["toolName"])
        else:
            assert not waiting
            if m["role"] == "assistant":
                waiting = [(b["id"], b["name"]) for b in m["content"] if b["type"] == "toolCall"]
    assert not waiting
