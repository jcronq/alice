"""Codex CLI sessions ("rollouts").

``$CODEX_HOME/sessions/YYYY/MM/DD/rollout-<time>-<thread id>.jsonl``, lines of
``{timestamp, type, payload}``. Written from Codex's source (``codex-rs``:
``history``, ``rollout``, ``core/src/session/rollout_reconstruction.rs``) as of
December 2026; no kernel here runs Codex, so nothing but tests has fed it yet.

``response_item`` lines are the conversation. ``compacted`` replaces what came
before; ``thread_rolled_back`` takes back the newest user turns. A rollout that
starts from a prefix in another file (``history_base``) is refused, as are
compressed ones and sub-agents' threads.
"""

from __future__ import annotations

import os
import pathlib
from collections import Counter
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
    read_jsonl,
    to_ms,
)
from .source import Source, file_fingerprint, fingerprint_size, safe_id, same_dir

# User-role messages Codex writes itself.
_CODEX_NOTES = (
    "# agents.md instructions",
    "<user_instructions>",
    "<environment_context>",
    "<environments_instructions>",
    "<codex_internal_context",
    "<goal_context>",
    "<recommended_plugins",
    "<subagent_notification>",
    "<turn_aborted>",
    "<skill>",
)


class CodexReader:
    harness = "codex"

    def find(self, session_id: str, cwd: str) -> Optional[Source]:
        if not safe_id(session_id):
            return None
        home = os.environ.get("CODEX_HOME")
        root = (pathlib.Path(home) if home else pathlib.Path.home() / ".codex") / "sessions"
        if not root.is_dir():
            return None
        # A thread that was reverted continues in a file named <id>_<other id>.
        found = [
            *root.glob(f"*/*/*/rollout-*-{session_id}.jsonl"),
            *root.glob(f"*/*/*/rollout-*-{session_id}_*.jsonl"),
        ]
        for path in sorted(found, key=lambda p: p.name, reverse=True):
            meta = _meta(path)
            if meta.get("id") == session_id and same_dir(str(meta.get("cwd") or ""), cwd):
                return Source(self.harness, session_id, path, file_fingerprint(path))
        return None

    def at_path(self, path: pathlib.Path, session_id: str) -> Optional[Source]:
        meta = _meta(path) if path.suffix == ".jsonl" else {}
        if not meta.get("id"):
            return None
        return Source(self.harness, str(meta["id"]), path, file_fingerprint(path))

    def read(self, source: Source) -> Conversation:
        meta = _meta(source.path)
        if meta.get("history_base"):
            raise SessionImportError("this Codex thread starts from another file; not supported")
        origin = meta.get("source")
        if isinstance(origin, dict) and ("subagent" in origin or "internal" in origin):
            raise SessionImportError("this Codex thread belongs to a sub-agent")
        conv = Conversation(self.harness, source.session_id, str(meta.get("cwd") or ""), [])
        rows = read_jsonl(source.path, fingerprint_size(source.fingerprint), conv.left_out)
        model = ""
        for n, row in enumerate(rows):
            payload = row.get("payload")
            if not isinstance(payload, dict):
                continue
            kind = row.get("type")
            at = to_ms(row.get("timestamp"))
            if kind == "turn_context":
                model = str(payload.get("model") or model)
            elif kind == "response_item":
                conv.messages += _messages(payload, f"L{n}", at, model, conv.left_out)
            elif kind == "compacted":
                _compact(conv, payload, f"L{n}", at, model)
            elif kind == "event_msg" and payload.get("type") == "thread_rolled_back":
                _roll_back(conv, payload.get("num_turns"))
        if not conv.messages and not conv.summary:
            raise SessionImportError("the session has no messages")
        return conv


def _meta(path: pathlib.Path) -> dict[str, Any]:
    try:
        with path.open("rb") as fh:
            size = len(fh.readline())
        rows = read_jsonl(path, size, Counter())
    except OSError:
        return {}
    if not rows or rows[0].get("type") != "session_meta":
        return {}
    payload = rows[0].get("payload")
    return payload if isinstance(payload, dict) else {}


def _compact(conv: Conversation, item: dict[str, Any], line: str, at: int, model: str) -> None:
    summary = str(item.get("message") or "")
    if not summary.strip():
        # OpenAI compacted it on its side and only an encrypted block is
        # stored. The messages before it are still in the file: keep those.
        conv.left_out["encrypted_summaries"] += 1
        return
    replacement = item.get("replacement_history")
    if isinstance(replacement, list):
        # The messages it kept get back the ids they had before.
        known = {(m.role, m.blocks): m.id for m in conv.messages}
        kept: list[Message] = []
        for i, payload in enumerate(replacement):
            if isinstance(payload, dict):
                for m in _messages(payload, f"{line}.{i}", at, model, Counter()):
                    if m.role == "user" and any(
                        isinstance(b, Text) and summary in b.text for b in m.blocks
                    ):
                        continue
                    if m.role == "user" and (m.role, m.blocks) in known:
                        m = Message(known[m.role, m.blocks], "user", m.blocks, m.at)
                    kept.append(m)
    else:
        kept = [m for m in conv.messages if m.role == "user"]
    conv.messages = kept
    conv.summary, conv.summary_id = summary, line


def _roll_back(conv: Conversation, turns: Any) -> None:
    if not isinstance(turns, int) or turns <= 0:
        return
    asked = [i for i, m in enumerate(conv.messages) if m.role == "user"]
    if asked:
        del conv.messages[asked[max(len(asked) - turns, 0)] :]


def _messages(
    item: dict[str, Any], line: str, at: int, model: str, left_out: Counter[str]
) -> list[Message]:
    kind = str(item.get("type") or "")
    if kind == "message":
        role = item.get("role")
        blocks = _blocks(item.get("content"), left_out)
        if role not in ("user", "assistant") or (role == "user" and _is_codex_note(blocks)):
            left_out["harness_notes"] += 1
            return []
        return [Message(line, role, blocks, at, model=model)] if blocks else []
    call_id = str(item.get("call_id") or item.get("id") or line)
    if kind in ("function_call", "custom_tool_call", "local_shell_call", "tool_search_call"):
        args = item.get("arguments", item.get("input", item.get("action")))
        name = str(item.get("name") or kind.removesuffix("_call"))
        if item.get("namespace"):
            name = f"{item['namespace']}__{name}"
        return [Message(line, "assistant", (ToolCall(call_id, name, parse_args(args)),), at, model=model)]
    if kind in ("function_call_output", "custom_tool_call_output", "tool_search_output"):
        output = item.get("output", item.get("tools"))
        return [Message(line, "tool", _blocks(output, left_out), at, call_id=call_id)]
    if kind in ("web_search_call", "image_generation_call"):
        # OpenAI ran it; the outcome is only in what the model said next.
        left_out["provider_side_calls"] += 1
    elif kind == "reasoning":
        left_out["thinking_blocks"] += 1
    else:
        left_out["harness_notes"] += 1
    return []


def _is_codex_note(blocks: tuple[Block, ...]) -> bool:
    return any(
        isinstance(b, Text) and b.text.lstrip().lower().startswith(_CODEX_NOTES) for b in blocks
    )


def _blocks(content: Any, left_out: Counter[str]) -> tuple[Block, ...]:
    out: list[Block] = []
    for b in content if isinstance(content, list) else [content]:
        if isinstance(b, str):
            b = {"text": b}
        if not isinstance(b, dict):
            continue
        image = data_url_image(b.get("image_url"))
        if image is not None:
            out.append(image)
        elif isinstance(b.get("text"), str):
            if b["text"].strip():
                out.append(Text(b["text"]))
        else:
            left_out["unsupported_blocks"] += 1
            out.append(Text(f"[{b.get('type') or 'unknown'} left out]"))
    return tuple(out)
