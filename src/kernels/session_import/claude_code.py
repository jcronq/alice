"""Claude Code and Claude Agent SDK sessions.

``$CLAUDE_CONFIG_DIR/projects/<cwd with - for every symbol>/<id>.jsonl``: one
entry per line, linked by ``uuid`` / ``parentUuid``. This follows the way Claude
Code itself resumes a session (read from its 2.1 source):

* the active branch runs from the newest message back to the root, which after
  a compaction is the ``compact_boundary``;
* messages a compaction kept word for word stand before the boundary in the
  file and are linked in behind the summary;
* a reply is stored one block per entry, all with the same ``message.id``, and
  the results of parallel calls hang off different entries. Walking the parents
  alone loses all but one, so the siblings are collected by ``message.id``.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
from collections import Counter
from dataclasses import replace
from typing import Any, Iterable, Optional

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
from .source import Source, file_fingerprint, fingerprint_size, safe_id, same_dir

Entry = dict[str, Any]

DIR_NAME_MAX = 200

_CONVERSATION = frozenset({"user", "assistant", "attachment", "system"})
# What a copy of a session needs. "content-replacement" says which long results
# Claude Code swapped for a preview; the rest is bookkeeping of the original.
SESSION_ENTRIES = _CONVERSATION | {"content-replacement"}


def projects_dir() -> pathlib.Path:
    config = os.environ.get("CLAUDE_CONFIG_DIR")
    return (pathlib.Path(config) if config else pathlib.Path.home() / ".claude") / "projects"


class ClaudeCodeReader:
    harness = "claude-code"

    def _project_dirs(self, cwd: str) -> Iterable[pathlib.Path]:
        projects = projects_dir()
        for path in dict.fromkeys((cwd, os.path.realpath(cwd))):
            name = re.sub(r"[^a-zA-Z0-9]", "-", path)
            if len(name) <= DIR_NAME_MAX:
                yield projects / name
            else:  # shortened, with a hash of the whole path behind it
                yield from projects.glob(f"{name[:DIR_NAME_MAX]}-*")

    def find(self, session_id: str, cwd: str) -> Optional[Source]:
        if not safe_id(session_id):
            return None
        for directory in self._project_dirs(cwd):
            path = directory / f"{session_id}.jsonl"
            # Different paths can share a directory name (/a/b and /a-b).
            if path.is_file() and same_dir(_recorded_cwd(path), cwd):
                return Source(self.harness, session_id, path, file_fingerprint(path))
        return None

    def at_path(self, path: pathlib.Path, session_id: str) -> Optional[Source]:
        if path.suffix != ".jsonl" or not _recorded_cwd(path):
            return None
        return Source(self.harness, session_id or path.stem, path, file_fingerprint(path))

    def read(self, source: Source) -> Conversation:
        conv = Conversation(self.harness, source.session_id, _recorded_cwd(source.path), [])
        rows = read_jsonl(source.path, fingerprint_size(source.fingerprint), conv.left_out)
        entries, retracted = usable_entries(rows, conv.left_out)
        replies: dict[str, int] = {}  # API message id → its place in conv.messages
        for entry in active_branch(entries):
            if entry["uuid"] in retracted:
                conv.left_out["retracted_messages"] += 1
                continue
            self._add(conv, entry, replies)
        if not conv.messages and not conv.summary:
            raise SessionImportError("the session has no messages")
        return conv

    def _add(self, conv: Conversation, entry: Entry, replies: dict[str, int]) -> None:
        at = to_ms(entry.get("timestamp"))
        uuid = entry["uuid"]
        if entry["type"] == "system":
            return
        if entry["type"] == "attachment":
            blocks = _attachment(entry.get("attachment"))
            if blocks:
                conv.messages.append(Message(uuid, "user", blocks, at))
            else:
                conv.left_out["harness_notes"] += 1
            return
        message = entry.get("message")
        if not isinstance(message, dict):
            conv.left_out["unreadable_lines"] += 1
            return
        content = message.get("content")
        if entry["type"] == "assistant":
            if message.get("model") == "<synthetic>" or entry.get("isApiErrorMessage"):
                conv.left_out["error_notices"] += 1
                return
            self._add_reply(conv, message, uuid, at, replies)
            return
        if entry.get("isCompactSummary"):
            conv.messages.clear()
            replies.clear()
            conv.summary = "\n".join(b.text for b in _blocks(conv, content) if isinstance(b, Text))
            conv.summary_id = uuid
            return
        if entry.get("isVisibleInTranscriptOnly") or entry.get("queueTranscriptOnly"):
            conv.left_out["harness_notes"] += 1  # shown to the person, not to the model
            return
        plain: list[Any] = []
        for i, b in enumerate(content if isinstance(content, list) else [content]):
            if isinstance(b, dict) and b.get("type") == "tool_result":
                conv.messages.append(
                    Message(
                        id=f"{uuid}:{i}",
                        role="tool",
                        blocks=_blocks(conv, b.get("content")),
                        at=at,
                        call_id=str(b.get("tool_use_id") or ""),
                        is_error=bool(b.get("is_error")),
                    )
                )
            else:
                plain.append(b)
        blocks = _blocks(conv, plain)
        if blocks:
            conv.messages.append(Message(uuid, "user", blocks, at))

    def _add_reply(
        self, conv: Conversation, message: Entry, uuid: str, at: int, replies: dict[str, int]
    ) -> None:
        """One message per API reply: its entries carry a block each."""
        key = str(message.get("id") or uuid)
        blocks = _blocks(conv, message.get("content"))
        if key in replies:
            old = conv.messages[replies[key]]
            conv.messages[replies[key]] = replace(old, blocks=old.blocks + blocks)
            return
        replies[key] = len(conv.messages)
        conv.messages.append(
            Message(key, "assistant", blocks, at, model=str(message.get("model") or ""))
        )


def usable_entries(rows: Iterable[Entry], left_out: Counter[str]) -> tuple[dict[str, Entry], set[str]]:
    """The main conversation's entries by uuid, and the uuids taken back."""
    entries: dict[str, Entry] = {}
    retracted: set[str] = set()
    for row in rows:
        if row.get("type") not in _CONVERSATION or not isinstance(row.get("uuid"), str):
            continue
        if row.get("isSidechain") or row.get("teamName"):
            left_out["side_conversation_entries"] += 1
            continue
        entries[row["uuid"]] = row
        retracted.update(u for u in row.get("retractedMessageUuids") or [] if isinstance(u, str))
    return entries, retracted


def _recorded_cwd(path: pathlib.Path) -> str:
    """Where the session was started: ``cwd`` of its first message."""
    try:
        with path.open("rb") as fh:
            for _, line in zip(range(200), fh):
                if b'"cwd"' not in line or b'"uuid"' not in line:
                    continue
                for row in _loads(line):
                    if isinstance(row.get("cwd"), str) and row.get("type") in (
                        "user", "assistant", "attachment", "system",
                    ):
                        return row["cwd"]
    except OSError:
        pass
    return ""


def _loads(line: bytes) -> list[Entry]:
    try:
        row = json.loads(line)
    except (ValueError, RecursionError):
        return []
    return [row] if isinstance(row, dict) else []


def _is_talk(entry: Entry) -> bool:
    return entry["type"] in ("user", "assistant")


def _last_talk(entry: Optional[Entry], entries: dict[str, Entry]) -> Optional[Entry]:
    seen: set[str] = set()
    while entry is not None and not _is_talk(entry) and entry["uuid"] not in seen:
        seen.add(entry["uuid"])
        entry = entries.get(str(entry.get("parentUuid")))
    return entry if entry is not None and _is_talk(entry) else None


def active_branch(entries: dict[str, Entry]) -> list[Entry]:
    entries = _link_kept_messages(entries)
    order = list(entries.values())
    place = {e["uuid"]: i for i, e in enumerate(order)}
    # Where branches end, not just the newest message: after a compaction the
    # messages it kept are older than the summary they stand behind.
    parents = {e.get("parentUuid") for e in order}
    ends = [t for e in order if e["uuid"] not in parents and (t := _last_talk(e, entries))]
    if not ends:
        return []
    leaf = max(ends, key=lambda e: (to_ms(e.get("timestamp")), place[e["uuid"]]))

    chain: list[Entry] = []
    seen: set[str] = set()
    entry: Optional[Entry] = leaf
    while entry is not None and entry["uuid"] not in seen:
        seen.add(entry["uuid"])
        chain.append(entry)
        parent = entry.get("parentUuid")
        if not parent:
            break
        up = entries.get(parent)
        if up is None and place[entry["uuid"]] > 0:
            # The parent's line is damaged: go on with the one before it.
            up = order[place[entry["uuid"]] - 1]
        entry = up
    chain.reverse()
    chain = _with_parallel_calls(order, chain, seen)

    # Notes behind the last message (a queued user message, for one).
    behind = {leaf["uuid"]}
    for e in order[place[leaf["uuid"]] + 1 :]:
        if not _is_talk(e) and e["uuid"] not in seen and e.get("parentUuid") in behind:
            behind.add(e["uuid"])
            chain.append(e)
    return chain


def _with_parallel_calls(order: list[Entry], chain: list[Entry], seen: set[str]) -> list[Entry]:
    def reply_id(e: Entry) -> str:
        message = e.get("message")
        return str(message.get("id") or "") if e["type"] == "assistant" and isinstance(message, dict) else ""

    parts: dict[str, list[Entry]] = {}
    results: dict[str, list[Entry]] = {}
    for e in order:
        if reply_id(e):
            parts.setdefault(reply_id(e), []).append(e)
        elif e["type"] == "user" and e.get("parentUuid") and _has_result(e):
            results.setdefault(e["parentUuid"], []).append(e)
    last_part = {reply_id(e): e["uuid"] for e in chain if reply_id(e)}
    out: list[Entry] = []
    for e in chain:
        out.append(e)
        rid = reply_id(e)
        if not rid or last_part[rid] != e["uuid"]:
            continue
        more = [p for p in parts[rid] if p["uuid"] not in seen]
        more += [r for p in parts[rid] for r in results.get(p["uuid"], []) if r["uuid"] not in seen]
        seen.update(m["uuid"] for m in more)
        out.extend(more)
    return out


def _has_result(entry: Entry) -> bool:
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return isinstance(content, list) and any(
        isinstance(b, dict) and b.get("type") == "tool_result" for b in content
    )


def _link_kept_messages(entries: dict[str, Entry]) -> dict[str, Entry]:
    """Put the messages the last compaction kept behind its summary."""
    boundary = None
    for e in entries.values():
        if e["type"] == "system" and e.get("subtype") == "compact_boundary":
            boundary = e
    if boundary is None:
        return entries
    kept, anchor = _kept_messages(boundary.get("compactMetadata"), entries)
    if not kept or any(u not in entries for u in kept):
        return entries
    linked = dict(entries)
    parent = anchor
    for uuid in kept:
        linked[uuid] = {**linked[uuid], "parentUuid": parent}
        parent = uuid
    before = set()
    for uuid in entries:
        if uuid == boundary["uuid"]:
            break
        before.add(uuid)
    before -= set(kept)
    for uuid, e in list(linked.items()):
        if uuid in kept:
            continue
        if uuid in before:
            del linked[uuid]
        elif e.get("parentUuid") == anchor or e.get("parentUuid") in before:
            linked[uuid] = {**e, "parentUuid": kept[-1]}
    return linked


def _kept_messages(meta: Any, entries: dict[str, Entry]) -> tuple[list[str], str]:
    meta = meta if isinstance(meta, dict) else {}
    listed = meta.get("preservedMessages")
    if isinstance(listed, dict):
        return list(listed.get("uuids") or []), str(listed.get("anchorUuid") or "")
    segment = meta.get("preservedSegment")  # older: first and last only
    if not isinstance(segment, dict):
        return [], ""
    walked: list[str] = []
    uuid = segment.get("tailUuid")
    while uuid in entries and uuid not in walked:
        walked.append(uuid)
        if uuid == segment.get("headUuid"):
            return walked[::-1], str(segment.get("anchorUuid") or "")
        uuid = entries[uuid].get("parentUuid")
    return [], ""


def _attachment(attachment: Any) -> tuple[Block, ...]:
    """The notes that carry what somebody said during a turn. The rest (tool
    lists, dates, reminders) is Claude Code talking to its own model."""
    if not isinstance(attachment, dict):
        return ()
    said = None
    if attachment.get("type") == "queued_command":
        said = attachment.get("prompt")
    elif attachment.get("type") == "hook_additional_context":
        said = attachment.get("content")
    out: list[Block] = []
    for part in said if isinstance(said, list) else [said]:
        if isinstance(part, dict):
            image = _image(part)
            if image is not None:
                out.append(image)
                continue
            part = part.get("text")
        if isinstance(part, str) and part.strip():
            out.append(Text(part))
    return tuple(out)


def _image(block: Entry) -> Optional[Image]:
    source = block.get("source")
    if block.get("type") == "image" and isinstance(source, dict) and source.get("type") == "base64":
        return Image(str(source.get("data") or ""), str(source.get("media_type") or "image/png"))
    return None


def _blocks(conv: Conversation, content: Any) -> tuple[Block, ...]:
    out: list[Block] = []
    for b in content if isinstance(content, list) else [content]:
        if isinstance(b, str):
            b = {"type": "text", "text": b}
        if not isinstance(b, dict):
            continue
        kind = str(b.get("type") or "")
        if kind == "text":
            if str(b.get("text") or "").strip():
                out.append(Text(str(b["text"])))
        elif kind == "tool_use":
            out.append(ToolCall(str(b.get("id") or ""), str(b.get("name") or "tool"), parse_args(b.get("input"))))
        elif kind in ("thinking", "redacted_thinking"):
            conv.left_out["thinking_blocks"] += 1
        elif (image := _image(b)) is not None:
            out.append(image)
        elif kind == "tool_reference":
            out.append(Text(f"[tool made available: {b.get('tool_name') or 'unknown'}]"))
        else:  # documents, linked images, calls Anthropic ran on its servers
            conv.left_out["unsupported_blocks"] += 1
            out.append(Text(f"[{kind or 'unknown'} left out]"))
    return tuple(out)
