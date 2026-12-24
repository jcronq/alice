"""Real (LLM-context) rewind / edit / delete for chat history.

Jason can long-press a chat message and rewind the conversation to it,
edit it, or delete it. The display logs (status-site ``.chat.jsonl``,
alice-console's ``chat-podman.jsonl``) are only what the browser shows;
what the model actually sees is the speaking daemon's session. Both
harnesses we run keep it as a parent-linked JSONL transcript that is
replayed on ``resume=``:

* **claude-code** (aimax1 production) — Claude Agent SDK session at
  ``$CLAUDE_CONFIG_DIR/projects/<sanitized cwd>/<session_id>.jsonl``.
  Message entries carry ``uuid`` / ``parentUuid``; resume follows the
  newest leaf.
* **pi-mono** (Bazzite experimental) — pi session at
  ``<session-dir>/<iso>_<session_id>.jsonl``: a ``{"type":"session"}``
  header, then entries with ``id`` / ``parentId``. Pi resumes this
  transcript like Claude does; only a fresh pi session gets the turn_log
  preamble (see ``TurnRunner._prepare_pi_session``).

Both are one context shared by every transport (Signal, status-chat
surfaces, CLI, …), so a rewind cuts *that* context. Mutations never
edit a live transcript in place: they **fork** it — copy the prefix up
to the cut into a new session file (optionally transforming entries),
then point the daemon at the fork. The original file stays on disk
untouched, and a one-deep snapshot of ``session.json`` + turn_log +
summary goes to ``inner/state/context-rewind-backup/`` so
:meth:`ContextEditor.restore` can undo the last mutation.

Anchoring chat rows to transcript positions
===========================================

Cuts only ever land on **turn boundaries**, which are always
structurally valid (no orphaned tool_use / tool_result pairs). The
daemon records a checkpoint per non-silent turn in
``inner/state/context-checkpoints.jsonl``: the session id + leaf entry
id before and after the turn, start / end time, turn kind, and — for
status-chat surfaces — the chat row's ``message_at``. A display row
maps to a turn by ``message_at`` (exact) or by time.

Alice's chat replies are tool calls inside the turn (``status-chat
"…"`` via Bash on aimax1, ``send_message(recipient='self')`` on CLI
turns). Editing / deleting an Alice row rewrites the matching call's
input in the fork; rows map to calls positionally within the turn.

This module never logs or returns message content — only ids and
counts.
"""

from __future__ import annotations

import asyncio
import datetime
import json
import os
import re
import secrets
import shlex
import shutil
import time
import unicodedata
import uuid as uuid_mod
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Optional


CHECKPOINT_FILE = "context-checkpoints.jsonl"
BACKUP_DIR = "context-rewind-backup"
CHECKPOINT_KEEP = 2000

REDACTED_USER = "[Jason deleted this message]"
REDACTED_ALICE = "[message deleted by Jason]"

# Mirrors claude_agent_sdk's fork: transcript entry types that take part
# in the parentUuid chain.
_CLAUDE_TRANSCRIPT_TYPES = frozenset(
    {"user", "assistant", "attachment", "system", "progress"}
)
# ``--react`` puts an emoji on a message; it adds no row to the display.
_STATUS_CHAT_RE = re.compile(r"(?:^|[;&|\n(]\s*)(?:[\w./~-]*/)?status-chat\s(?!\s*--react\b)")


class ContextEditError(Exception):
    """Client-visible failure. ``status`` is the HTTP code to return."""

    status = 400


class ContextBusy(ContextEditError):
    status = 409


class ContextConflict(ContextEditError):
    status = 409


class ContextNotFound(ContextEditError):
    status = 404


class ContextUnsupported(ContextEditError):
    status = 501


# ---------------------------------------------------------------------------
# Session stores


def _sanitize_path(name: str) -> str:
    """Claude Code's project-dir name for a cwd (non-alnum → ``-``)."""
    return re.sub(r"[^a-zA-Z0-9]", "-", name)


def _claude_config_dir() -> Path:
    env = os.environ.get("CLAUDE_CONFIG_DIR")
    if env:
        return Path(unicodedata.normalize("NFC", env))
    return Path.home() / ".claude"


def _read_jsonl(path: Path) -> list[dict]:
    out: list[dict] = []
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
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


def _write_new(path: Path, rows: Iterable[dict]) -> None:
    """Write ``rows`` to a NEW file (O_EXCL), owner-only, atomically
    visible (tmp + rename)."""
    tmp = path.with_name(f".{path.name}.tmp-{secrets.token_hex(4)}")
    data = "".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in rows)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, data.encode("utf-8"))
    finally:
        os.close(fd)
    if path.exists():
        tmp.unlink()
        raise FileExistsError(path)
    os.replace(tmp, path)


def _last_matching(path: Path, pred: Callable[[dict], bool], chunk: int = 1 << 20) -> Optional[dict]:
    """Last JSONL entry satisfying ``pred``, reading backwards from EOF in
    ``chunk``-sized windows — sessions run to tens of MB and this runs
    twice per turn."""
    with path.open("rb") as fh:
        fh.seek(0, os.SEEK_END)
        end = fh.tell()
        tail = b""
        while end > 0:
            start = max(0, end - chunk)
            fh.seek(start)
            buf = fh.read(end - start) + tail
            lines = buf.split(b"\n")
            # first piece may be a partial line unless we hit BOF
            tail = lines.pop(0) if start > 0 else b""
            for raw in reversed(lines):
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    obj = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(obj, dict) and pred(obj):
                    return obj
            end = start
        if tail.strip():
            try:
                obj = json.loads(tail)
            except ValueError:
                return None
            if isinstance(obj, dict) and pred(obj):
                return obj
    return None


Transform = Callable[[dict], None]


class ClaudeSessionStore:
    """Claude Agent SDK transcripts (``claude-code`` harness)."""

    kind = "claude-code"

    def __init__(self, cwd: Path, config_dir: Optional[Path] = None) -> None:
        self.cwd = Path(cwd)
        self.config_dir = Path(config_dir) if config_dir else None

    @property
    def projects_dir(self) -> Path:
        return (self.config_dir or _claude_config_dir()) / "projects"

    @property
    def project_dir(self) -> Path:
        return self.projects_dir / _sanitize_path(str(self.cwd))

    def path(self, sid: str) -> Optional[Path]:
        if not sid:
            return None
        p = self.project_dir / f"{sid}.jsonl"
        if p.is_file():
            return p
        for cand in self.projects_dir.glob(f"*/{sid}.jsonl"):
            if cand.is_file():
                return cand
        return None

    # -- entry helpers ----------------------------------------------------
    @staticmethod
    def is_message(e: dict) -> bool:
        return (
            e.get("type") in _CLAUDE_TRANSCRIPT_TYPES
            and isinstance(e.get("uuid"), str)
            and not e.get("isSidechain")
        )

    @staticmethod
    def entry_id(e: dict) -> str:
        return e["uuid"]

    @staticmethod
    def is_prompt(e: dict) -> bool:
        if e.get("type") != "user" or e.get("isMeta"):
            return False
        msg = e.get("message")
        if not isinstance(msg, dict):
            return False
        content = msg.get("content")
        if isinstance(content, str):
            return True
        if isinstance(content, list):
            return not any(
                isinstance(b, dict) and b.get("type") == "tool_result" for b in content
            )
        return False

    @staticmethod
    def prompt_strings(e: dict) -> list[tuple[Any, Any]]:
        """``(container, key)`` handles for every text slot of a prompt."""
        msg = e.get("message") or {}
        content = msg.get("content")
        if isinstance(content, str):
            return [(msg, "content")]
        out = []
        for b in content or []:
            if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str):
                out.append((b, "text"))
        return out

    @staticmethod
    def set_prompt_text(e: dict, text: str) -> None:
        e["message"]["content"] = text

    @staticmethod
    def tool_calls(e: dict) -> list[tuple[str, dict]]:
        if e.get("type") != "assistant":
            return []
        msg = e.get("message") or {}
        out = []
        for b in msg.get("content") or []:
            if isinstance(b, dict) and b.get("type") == "tool_use" and isinstance(b.get("input"), dict):
                out.append((str(b.get("name") or ""), b["input"]))
        return out

    # -- store ops --------------------------------------------------------
    def messages(self, sid: str) -> list[dict]:
        p = self.path(sid)
        if p is None:
            return []
        return [e for e in _read_jsonl(p) if self.is_message(e)]

    def leaf(self, sid: Optional[str]) -> Optional[str]:
        if not sid:
            return None
        p = self.path(sid)
        if p is None:
            return None
        e = _last_matching(p, self.is_message)
        return e["uuid"] if e else None

    def id_map(self, fork_sid: str) -> dict[str, str]:
        """Source-entry uuid → fork uuid, from the fork's ``forkedFrom``."""
        return {
            e["forkedFrom"]["messageUuid"]: e["uuid"]
            for e in self.messages(fork_sid)
            if isinstance(e.get("forkedFrom"), dict) and e["forkedFrom"].get("messageUuid")
        }

    def fork(
        self,
        sid: str,
        up_to: Optional[str],
        transform: Optional[Transform] = None,
    ) -> str:
        """Copy ``sid``'s transcript through ``up_to`` (inclusive; ``None``
        = everything) into a new session with fresh uuids. Same shape as
        ``claude_agent_sdk.fork_session`` (which the pinned SDK lacks),
        plus an optional per-entry ``transform`` applied to the copies."""
        src = self.path(sid)
        if src is None:
            raise ContextNotFound(f"session {sid} not found")
        transcript = self.messages(sid)
        if up_to is not None:
            idx = next((i for i, e in enumerate(transcript) if e["uuid"] == up_to), -1)
            if idx == -1:
                raise ContextNotFound(f"entry {up_to} not in session {sid}")
            transcript = transcript[: idx + 1]
        if not transcript:
            raise ContextConflict("nothing to keep in that session")
        mapping = {e["uuid"]: str(uuid_mod.uuid4()) for e in transcript}
        by_uuid = {e["uuid"]: e for e in transcript}
        new_sid = str(uuid_mod.uuid4())
        now = datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
        writable = [e for e in transcript if e.get("type") != "progress"]
        rows: list[dict] = []
        for i, orig in enumerate(writable):
            parent = orig.get("parentUuid")
            new_parent = None
            while parent:
                p = by_uuid.get(parent)
                if p is None:
                    break
                if p.get("type") != "progress":
                    new_parent = mapping[parent]
                    break
                parent = p.get("parentUuid")
            copy = json.loads(json.dumps(orig))
            if transform is not None:
                transform(copy)
            logical = orig.get("logicalParentUuid")
            copy.update(
                {
                    "uuid": mapping[orig["uuid"]],
                    "parentUuid": new_parent,
                    "logicalParentUuid": mapping.get(logical) if logical else logical,
                    "sessionId": new_sid,
                    "isSidechain": False,
                    "forkedFrom": {"sessionId": sid, "messageUuid": orig["uuid"]},
                }
            )
            if i == len(writable) - 1:
                copy["timestamp"] = now
            for k in ("teamName", "agentName", "slug", "sourceToolAssistantUUID"):
                copy.pop(k, None)
            rows.append(copy)
        rows.append(
            {
                "type": "custom-title",
                "sessionId": new_sid,
                "customTitle": "alice speaking (rewound)",
                "uuid": str(uuid_mod.uuid4()),
                "timestamp": now,
            }
        )
        _write_new(src.parent / f"{new_sid}.jsonl", rows)
        return new_sid


def _uuid7() -> str:
    ms = int(time.time() * 1000)
    rand = int.from_bytes(os.urandom(10), "big")
    val = (ms << 80) | (0x7 << 76) | ((rand >> 64) & 0xFFF) << 64 | (0b10 << 62) | (rand & ((1 << 62) - 1))
    return str(uuid_mod.UUID(int=val))


class PiSessionStore:
    """pi-coding-agent session files (``pi-mono`` harness)."""

    kind = "pi-mono"

    def __init__(self, session_dir: Path) -> None:
        self.session_dir = Path(session_dir)

    def path(self, sid: str) -> Optional[Path]:
        if not sid or not self.session_dir.is_dir():
            return None
        for cand in sorted(self.session_dir.glob(f"*_{sid}.jsonl")):
            if cand.is_file():
                return cand
        return None

    @staticmethod
    def is_message(e: dict) -> bool:
        return e.get("type") != "session" and isinstance(e.get("id"), str)

    @staticmethod
    def entry_id(e: dict) -> str:
        return e["id"]

    @staticmethod
    def is_prompt(e: dict) -> bool:
        msg = e.get("message")
        return e.get("type") == "message" and isinstance(msg, dict) and msg.get("role") == "user"

    @staticmethod
    def prompt_strings(e: dict) -> list[tuple[Any, Any]]:
        msg = e.get("message") or {}
        content = msg.get("content")
        if isinstance(content, str):
            return [(msg, "content")]
        return [
            (b, "text")
            for b in content or []
            if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)
        ]

    @staticmethod
    def set_prompt_text(e: dict, text: str) -> None:
        e["message"]["content"] = [{"type": "text", "text": text}]

    @staticmethod
    def tool_calls(e: dict) -> list[tuple[str, dict]]:
        msg = e.get("message")
        if e.get("type") != "message" or not isinstance(msg, dict) or msg.get("role") != "assistant":
            return []
        return [
            (str(b.get("name") or ""), b["arguments"])
            for b in msg.get("content") or []
            if isinstance(b, dict) and b.get("type") == "toolCall" and isinstance(b.get("arguments"), dict)
        ]

    def messages(self, sid: str) -> list[dict]:
        p = self.path(sid)
        if p is None:
            return []
        return [e for e in _read_jsonl(p) if self.is_message(e)]

    def leaf(self, sid: Optional[str]) -> Optional[str]:
        if not sid:
            return None
        p = self.path(sid)
        if p is None:
            return None
        e = _last_matching(p, self.is_message)
        return e["id"] if e else None

    def id_map(self, fork_sid: str) -> dict[str, str]:
        """Pi forks keep entry ids verbatim."""
        return {e["id"]: e["id"] for e in self.messages(fork_sid)}

    def fork(
        self,
        sid: str,
        up_to: Optional[str],
        transform: Optional[Transform] = None,
    ) -> str:
        src = self.path(sid)
        if src is None:
            raise ContextNotFound(f"session {sid} not found")
        rows = _read_jsonl(src)
        header = next((r for r in rows if r.get("type") == "session"), None)
        if header is None:
            raise ContextConflict(f"session {sid} has no header")
        body = [r for r in rows if self.is_message(r)]
        if up_to is not None:
            idx = next((i for i, r in enumerate(body) if r["id"] == up_to), -1)
            if idx == -1:
                raise ContextNotFound(f"entry {up_to} not in session {sid}")
            body = body[: idx + 1]
        new_sid = _uuid7()
        now = datetime.datetime.now(datetime.timezone.utc)
        new_header = dict(header)
        new_header["id"] = new_sid
        new_header["timestamp"] = now.isoformat(timespec="milliseconds").replace("+00:00", "Z")
        new_header["parentSession"] = str(src)
        out = [new_header]
        for r in body:
            copy = json.loads(json.dumps(r))
            if transform is not None:
                transform(copy)
            out.append(copy)
        stamp = now.strftime("%Y-%m-%dT%H-%M-%S-") + f"{now.microsecond // 1000:03d}Z"
        _write_new(self.session_dir / f"{stamp}_{new_sid}.jsonl", out)
        return new_sid


SessionStore = Any  # ClaudeSessionStore | PiSessionStore


def is_chat_emission(name: str, args: dict) -> bool:
    """A tool call that put one of Alice's messages on the chat display."""
    low = name.lower()
    if low.endswith("send_message"):
        return str(args.get("recipient") or "").strip().lower() in {"self", "cli"}
    if low == "bash":
        return bool(_STATUS_CHAT_RE.search(str(args.get("command") or "")))
    return False


def set_emission_text(name: str, args: dict, text: str) -> None:
    if name.lower() == "bash":
        args["command"] = "status-chat " + shlex.quote(text)
    else:
        args["message"] = text


# ---------------------------------------------------------------------------
# Checkpoints


@dataclass
class Checkpoint:
    turn_id: str
    kind: str
    started: float
    session_before: Optional[str]
    leaf_before: Optional[str]
    ended: Optional[float] = None
    session_after: Optional[str] = None
    leaf_after: Optional[str] = None
    chat_at: Optional[str] = None
    harness: str = ""


class CheckpointLog:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def append(self, cp: Checkpoint) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(asdict(cp)) + "\n")
        try:
            if self.path.stat().st_size > 1_000_000:
                self._prune()
        except OSError:
            pass

    def _prune(self) -> None:
        lines = self.path.read_text(encoding="utf-8").splitlines()[-CHECKPOINT_KEEP:]
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)

    def read(self) -> list[Checkpoint]:
        if not self.path.is_file():
            return []
        known = set(Checkpoint.__dataclass_fields__)
        out = []
        for r in _read_jsonl(self.path):
            try:
                out.append(Checkpoint(**{k: v for k, v in r.items() if k in known}))
            except TypeError:
                continue
        out = [c for c in out if c.ended is not None]
        out.sort(key=lambda c: c.started)
        return out

    def rewrite(self, cps: list[Checkpoint]) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text("".join(json.dumps(asdict(c)) + "\n" for c in cps), encoding="utf-8")
        os.replace(tmp, self.path)


_MESSAGE_AT_RE = re.compile(r"^message_at:\s*(\S+)\s*$", re.M)


def chat_at_from_prompt(prompt: str) -> Optional[str]:
    """``message_at`` of a status-chat surface prompt, else None."""
    if "type: status-chat" not in prompt:
        return None
    m = _MESSAGE_AT_RE.search(prompt)
    return m.group(1) if m else None


# ---------------------------------------------------------------------------
# Row → turn mapping


def parse_at(at: Any) -> Optional[float]:
    if isinstance(at, (int, float)):
        return float(at)
    if not isinstance(at, str) or not at:
        return None
    s = at.strip().replace("Z", "+00:00")
    # status-site writes ``%z`` offsets without a colon (``-0500``).
    s = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", s)
    try:
        dt = datetime.datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.timestamp()


@dataclass
class Row:
    """A display row, as sent by the display owner. ``text`` is used only
    to scrub copies of the row out of later prompts (status-chat surfaces
    quote the recent chat tail); it is never logged."""

    from_: str
    at: str
    text: str = ""

    @property
    def ts(self) -> Optional[float]:
        return parse_at(self.at)

    @classmethod
    def parse(cls, d: dict) -> "Row":
        frm = str(d.get("from") or d.get("role") or "").lower()
        frm = "jason" if frm in ("jason", "user") else "alice"
        return cls(from_=frm, at=str(d.get("at") or ""), text=str(d.get("text") or ""))


# Slack for clock / write-order skew between a display row's ``at`` and
# the daemon's turn timestamps (status-site stamps at 1 s resolution).
_SKEW = 2.0


def assign_turns(rows: list[Row], cps: list[Checkpoint]) -> list[Optional[int]]:
    """Index into ``cps`` for every row (None = no turn found).

    * Jason rows: the checkpoint whose ``chat_at`` equals the row's ``at``
      (status-chat surface), else the turn the row landed inside (mid-turn
      steer), else the first chat turn starting at/after it.
    * Alice rows: the turn running when the row was written (status-chat
      writes mid-turn), else the turn of the closest preceding Jason row
      (alice-console podman-exec appends the reply after the turn ends).
    """
    by_chat_at = {c.chat_at: i for i, c in enumerate(cps) if c.chat_at}
    # ts of the next Jason row after each row (bounds the forward search
    # so a failed send can't claim the next message's turn).
    next_user: list[float] = [float("inf")] * len(rows)
    nxt = float("inf")
    for i in range(len(rows) - 1, -1, -1):
        next_user[i] = nxt
        if rows[i].from_ == "jason" and rows[i].ts is not None:
            nxt = rows[i].ts
    out: list[Optional[int]] = []
    last_user_turn: Optional[int] = None
    for ri, r in enumerate(rows):
        ts = r.ts
        idx: Optional[int] = None
        if r.from_ == "jason":
            idx = by_chat_at.get(r.at)
            if idx is None and ts is not None:
                idx = _containing(cps, ts)
                if idx is None:
                    idx = next(
                        (
                            i
                            for i, c in enumerate(cps)
                            if ts - _SKEW <= c.started < next_user[ri]
                            and not c.chat_at
                            and c.kind in ("cli", "viewer-chat")
                        ),
                        None,
                    )
            last_user_turn = idx if idx is not None else last_user_turn
        else:
            if ts is not None:
                idx = _containing(cps, ts)
            if idx is None:
                idx = last_user_turn
        out.append(idx)
    return out


def _containing(cps: list[Checkpoint], ts: float) -> Optional[int]:
    for i, c in enumerate(cps):
        if c.started - 0.001 <= ts <= (c.ended or c.started) + 0.001:
            return i
    return None


# ---------------------------------------------------------------------------
# Plans


@dataclass
class Plan:
    """What a mutation will do. Counts / ids only — safe to return."""

    action: str
    target_index: int
    target_turn: Optional[str]
    # Session to fork and where to cut it (None cut = keep everything).
    source_session: Optional[str]
    cut_entry: Optional[str]
    # Turn boundary for turn_log / checkpoint truncation (unix ts; None =
    # keep all).
    drop_after_ts: Optional[float]
    display_drop_from: Optional[int]  # first display row index to drop
    display_delete: Optional[int] = None
    display_replace: Optional[int] = None
    turns_dropped: int = 0
    other_channel_turns_dropped: int = 0
    resend: bool = False
    # True: cut lands BEFORE target_turn (cut_entry = its leaf_before;
    # None → nothing of that session survives → fresh session).
    cut_before: bool = False
    edits: dict = field(default_factory=dict)

    def summary(self) -> dict:
        d = asdict(self)
        d.pop("edits", None)
        d["edited_turns"] = len(self.edits)
        return d


ACTIONS = ("rewind", "edit", "delete")


def build_plan(
    *,
    action: str,
    rows: list[Row],
    target: int,
    cps: list[Checkpoint],
    current_session: Optional[str],
    store: SessionStore,
    new_text: Optional[str] = None,
) -> Plan:
    if action not in ACTIONS:
        raise ContextEditError(f"unknown action {action!r}")
    if not 0 <= target < len(rows):
        raise ContextNotFound("target row not found")
    if action == "edit" and not (new_text or "").strip():
        raise ContextEditError("edit needs non-empty text")
    assigned = assign_turns(rows, cps)
    row = rows[target]
    ti = assigned[target]
    turn = cps[ti] if ti is not None else None

    if turn is None:
        # The row has no turn. If rewind tracking was already running
        # when it was written, it never reached the model (failed send,
        # empty turn) and the display is the only copy. Otherwise it
        # predates tracking and may well be in context — refuse rather
        # than pretend.
        ts = row.ts
        tracked_since = cps[0].started if cps else None
        if ts is None or tracked_since is None or ts < tracked_since - _SKEW:
            raise ContextConflict(
                "that message predates rewind tracking, so its copy in the model "
                "context can't be located; pick a newer message"
            )
        later_turn = next((a for a in assigned[target + 1 :] if a is not None), None)
        drop_from = target if row.from_ == "jason" else target + 1
        truncating = action == "rewind" or (action == "edit" and row.from_ == "jason")
        if truncating and later_turn is not None:
            # Later rows did reach the model: cut before the first of them.
            c = cps[later_turn]
            n = len(cps) - later_turn
            return Plan(
                action=action,
                target_index=target,
                target_turn=c.turn_id,
                source_session=c.session_before,
                cut_entry=c.leaf_before,
                drop_after_ts=c.started,
                display_drop_from=drop_from,
                turns_dropped=n,
                other_channel_turns_dropped=sum(
                    1 for x in cps[later_turn:] if not _is_chat_turn(x)
                ),
                resend=row.from_ == "jason",
                cut_before=True,
            )
        return Plan(
            action=action,
            target_index=target,
            target_turn=None,
            source_session=current_session,
            cut_entry=None,
            drop_after_ts=None,
            display_drop_from=drop_from if truncating else None,
            display_delete=target if action == "delete" else None,
            display_replace=target if action == "edit" and row.from_ == "alice" else None,
            resend=truncating and row.from_ == "jason",
        )

    later_cps = cps[ti + 1 :]

    def _dropped(from_idx: int) -> tuple[int, int]:
        dropped = cps[from_idx:]
        other = sum(1 for c in dropped if not _is_chat_turn(c))
        return len(dropped), other

    if action in ("rewind", "edit") and row.from_ == "jason":
        # Cut before this turn; display drops the row itself and
        # everything after; the client re-sends (same or edited text).
        n, other = _dropped(ti)
        return Plan(
            action=action,
            target_index=target,
            target_turn=turn.turn_id,
            source_session=turn.session_before,
            cut_entry=turn.leaf_before,
            drop_after_ts=turn.started,
            display_drop_from=_first_row_of_turn(assigned, ti, target),
            turns_dropped=n,
            other_channel_turns_dropped=other,
            resend=True,
            cut_before=True,
        )

    if action == "rewind":  # alice row: keep through the end of its turn
        n, other = _dropped(ti + 1)
        plan = Plan(
            action=action,
            target_index=target,
            target_turn=turn.turn_id,
            source_session=turn.session_after,
            cut_entry=turn.leaf_after,
            drop_after_ts=later_cps[0].started if later_cps else None,
            display_drop_from=target + 1,
            turns_dropped=n,
            other_channel_turns_dropped=other,
        )
        # Alice rows of the same turn after the target disappear from the
        # display; drop their tool-call text from the model too.
        same_turn = [i for i, a in enumerate(assigned) if a == ti and rows[i].from_ == "alice"]
        pos = same_turn.index(target)
        if pos < len(same_turn) - 1:
            plan.edits[turn.turn_id] = {
                "emissions": {
                    "rows": len(same_turn),
                    "set": {j: REDACTED_ALICE for j in range(pos + 1, len(same_turn))},
                }
            }
        return plan

    # In-place edits (alice edit, delete): fork the whole current
    # session, rewriting the target turn's entries.
    if turn.session_after != current_session or turn.session_before not in (None, current_session):
        raise ContextConflict(
            "that message is from an earlier context session (before a "
            "compaction or restart); rewind to it instead"
        )
    plan = Plan(
        action=action,
        target_index=target,
        target_turn=turn.turn_id,
        source_session=current_session,
        cut_entry=None,
        drop_after_ts=None,
        display_drop_from=None,
        display_delete=target if action == "delete" else None,
        display_replace=target if action == "edit" else None,
    )
    replacement = new_text if action == "edit" else (
        REDACTED_USER if row.from_ == "jason" else REDACTED_ALICE
    )
    nxt = cps[ti + 1].started if ti + 1 < len(cps) else None
    spec: dict[str, Any] = {
        "scrub": {
            "from": row.from_,
            "old": row.text,
            "new": replacement,
            "start": turn.started,
            "end": nxt,
        }
    }
    if row.from_ == "jason":
        spec["prompt"] = replacement
    else:
        same_turn = [i for i, a in enumerate(assigned) if a == ti and rows[i].from_ == "alice"]
        spec["emissions"] = {"rows": len(same_turn), "set": {same_turn.index(target): replacement}}
    plan.edits[turn.turn_id] = spec
    return plan


def _is_chat_turn(c: Checkpoint) -> bool:
    return bool(c.chat_at) or c.kind in ("cli", "viewer-chat")


def _first_row_of_turn(assigned: list[Optional[int]], ti: int, target: int) -> int:
    """Earliest display row mapped to turn ``ti`` (steered follow-ups can
    share a turn with an earlier Jason row) — never later than target."""
    first = target
    for i in range(target - 1, -1, -1):
        if assigned[i] == ti:
            first = i
        elif assigned[i] is not None and assigned[i] < ti:
            break
    return first


# ---------------------------------------------------------------------------
# Applying a plan to a session


def make_transform(
    store: SessionStore,
    messages: list[dict],
    cps: list[Checkpoint],
    edits: dict,
) -> tuple[Transform, int]:
    """Return a per-entry transform implementing ``edits`` plus the number
    of entries it will touch. Entry → turn by the checkpoints' leaf ids
    (an entry belongs to turn K when it sits after K's ``leaf_before``
    and at/before K's ``leaf_after``)."""
    if not edits:
        return (lambda e: None), 0
    ids = [store.entry_id(e) for e in messages]
    pos = {eid: i for i, eid in enumerate(ids)}
    actions: dict[str, Callable[[dict], None]] = {}
    later_prompts: list[tuple[str, dict]] = []  # (entry id, scrub spec)

    for c in cps:
        spec = edits.get(c.turn_id)
        if not spec:
            continue
        lo = pos.get(c.leaf_before, -1) if c.leaf_before else -1
        hi = pos.get(c.leaf_after)
        if hi is None:
            raise ContextConflict("turn not found in the current session")
        span = messages[lo + 1 : hi + 1]
        if "prompt" in spec:
            prompt = next((e for e in span if store.is_prompt(e)), None)
            if prompt is None:
                raise ContextConflict("couldn't locate that message in the model context")
            text = spec["prompt"]
            actions[store.entry_id(prompt)] = lambda e, t=text: store.set_prompt_text(e, t)
        if "emissions" in spec:
            em = []
            for e in span:
                for k, (name, args) in enumerate(store.tool_calls(e)):
                    if is_chat_emission(name, args):
                        em.append((store.entry_id(e), k))
            n_rows = spec["emissions"]["rows"]
            sets: dict[int, str] = {int(k): v for k, v in spec["emissions"]["set"].items()}
            targets: dict[tuple[str, int], str] = {}
            if len(em) == n_rows:
                for j, text in sets.items():
                    targets[em[j]] = text
            elif n_rows == 1 and em:
                # One display row for the whole turn (podman-exec joins
                # every send into one reply row).
                text = sets.get(0)
                if text is not None:
                    for j, ref in enumerate(em):
                        targets[ref] = text if j == 0 else ""
            else:
                raise ContextConflict(
                    "couldn't match that message to the model context unambiguously; "
                    "rewind to it instead"
                )
            for eid in {ref[0] for ref in targets}:
                per = {k: t for (i2, k), t in targets.items() if i2 == eid}

                def _apply(e: dict, per=per) -> None:
                    calls = store.tool_calls(e)
                    for k, text in per.items():
                        name, args = calls[k]
                        set_emission_text(name, args, text)

                prev = actions.get(eid)
                if prev is None:
                    actions[eid] = _apply
                else:
                    actions[eid] = lambda e, a=prev, b=_apply: (a(e), b(e))
        scrub = spec.get("scrub")
        if scrub and scrub.get("old"):
            for e in messages[hi + 1 :]:
                if store.is_prompt(e):
                    later_prompts.append((store.entry_id(e), scrub))

    for eid, scrub in later_prompts:
        # The prompt may have a space after an "@" (see core.mentions).
        forms = [
            (re.compile(re.escape(o).replace("@", "@ ?")), n) for o, n in _quoted_forms(scrub)
        ]

        def _scrub(e: dict, forms=forms) -> None:
            for container, key in store.prompt_strings(e):
                for o, n in forms:
                    container[key] = o.sub(lambda _m, n=n: n, container[key])

        prev = actions.get(eid)
        actions[eid] = _scrub if prev is None else (lambda e, a=prev, b=_scrub: (a(e), b(e)))

    def transform(e: dict) -> None:
        fn = actions.get(store.entry_id(e))
        if fn is not None:
            fn(e)

    return transform, len(actions)


def _quoted_forms(scrub: dict) -> list[tuple[str, str]]:
    """``(old, new)`` for each way a later prompt repeats the row: its line in
    the recent chat, and a reaction to it."""
    from status_site.chat_reactions import quote

    who, old, new = scrub.get("from"), scrub["old"], scrub["new"]
    forms = [(f"  {who}: {old}", f"  {who}: {new}")]
    if who == "alice":
        forms.append((f" to {quote(old)}", f" to {quote(new)}"))
    return forms


# ---------------------------------------------------------------------------
# turn_log (Layer 2) mutation


def mutate_turn_log(path: Path, *, drop_after_ts: Optional[float], scrubs: list[dict]) -> int:
    """Drop turn_log lines at/after ``drop_after_ts`` and apply scrubs.

    A scrub ``{from, old, new, start, end}`` rewrites the target turn's
    entry (``start <= ts < end``) field-wise, and in later entries only
    the quoted-chat-tail line form (``"  <from>: <old>"``) — so a short
    message like "ok" can't clobber unrelated history. Returns lines kept.
    """
    if not path.is_file():
        return 0
    kept: list[str] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        if not raw.strip():
            continue
        try:
            obj = json.loads(raw)
        except ValueError:
            kept.append(raw)
            continue
        ts = obj.get("ts")
        if drop_after_ts is not None and isinstance(ts, (int, float)) and ts >= drop_after_ts:
            continue
        changed = False
        for s in scrubs:
            old, new = s.get("old"), s.get("new")
            if not old or not isinstance(ts, (int, float)) or ts < s.get("start", 0):
                continue
            end = s.get("end")
            in_turn = end is None or ts < end
            for o, n in [(old, new)] if in_turn else _quoted_forms(s):
                for k in ("inbound", "outbound"):
                    v = obj.get(k)
                    if isinstance(v, str) and o in v:
                        obj[k] = v.replace(o, n)
                        changed = True
        kept.append(json.dumps(obj, ensure_ascii=False) if changed else raw)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text("".join(k + "\n" for k in kept), encoding="utf-8")
    os.replace(tmp, path)
    return len(kept)


# ---------------------------------------------------------------------------
# The editor


@dataclass
class EditorState:
    """Mutable daemon state the editor reads/writes. The daemon wires
    these to TurnRunner; tests pass plain closures."""

    get_session_id: Callable[[], Optional[str]]
    set_session_id: Callable[[Optional[str]], None]
    is_busy: Callable[[], bool]


class ContextEditor:
    def __init__(
        self,
        *,
        store: Optional[SessionStore],
        state_dir: Path,
        session_path: Path,
        turn_log_path: Path,
        summary_path: Optional[Path],
        state: EditorState,
        on_reset: Optional[Callable[[], None]] = None,
    ) -> None:
        self.store = store
        self.state_dir = Path(state_dir)
        self.session_path = Path(session_path)
        self.turn_log_path = Path(turn_log_path)
        self.summary_path = Path(summary_path) if summary_path else None
        self.state = state
        self.checkpoints = CheckpointLog(self.state_dir / CHECKPOINT_FILE)
        self.backup_dir = self.state_dir / BACKUP_DIR
        self._on_reset = on_reset
        self._open: Optional[Checkpoint] = None

    # -- turn hooks (called by the daemon around every non-silent turn) --
    def begin_turn(self, *, turn_id: str, kind: str, prompt: str) -> None:
        if self.store is None:
            return
        sid = self.state.get_session_id()
        try:
            leaf = self.store.leaf(sid)
        except OSError:
            leaf = None
        self._open = Checkpoint(
            turn_id=turn_id,
            kind=kind or "",
            started=time.time(),
            session_before=sid if leaf else None,
            leaf_before=leaf,
            chat_at=chat_at_from_prompt(prompt),
            harness=self.store.kind,
        )

    def end_turn(self) -> None:
        cp, self._open = self._open, None
        if cp is None or self.store is None:
            return
        sid = self.state.get_session_id()
        try:
            leaf = self.store.leaf(sid)
        except OSError:
            leaf = None
        cp.ended = time.time()
        cp.session_after = sid if leaf else None
        cp.leaf_after = leaf
        if cp.session_after and cp.session_before and cp.session_after != cp.session_before:
            # Session rolled mid-turn (stale resume → fresh session): the
            # turn starts the new session, nothing before it to keep there.
            cp.session_before, cp.leaf_before = None, None
        try:
            self.checkpoints.append(cp)
        except OSError:
            pass

    # -- public API --------------------------------------------------------
    def info(self) -> dict:
        sid = self.state.get_session_id()
        count = len(self.store.messages(sid)) if (self.store and sid) else 0
        return {
            "harness": getattr(self.store, "kind", None),
            "supported": self.store is not None,
            "busy": self.state.is_busy(),
            "session_id": sid,
            "message_count": count,
            "checkpoints": len(self.checkpoints.read()),
            "has_backup": (self.backup_dir / "meta.json").is_file(),
        }

    def plan(self, action: str, rows: list[dict], target: int, text: Optional[str] = None) -> Plan:
        if self.store is None:
            raise ContextUnsupported("this harness has no rewindable session")
        parsed = [Row.parse(r) for r in rows]
        return build_plan(
            action=action,
            rows=parsed,
            target=target,
            cps=self.checkpoints.read(),
            current_session=self.state.get_session_id(),
            store=self.store,
            new_text=text,
        )

    def apply(self, action: str, rows: list[dict], target: int, text: Optional[str] = None) -> dict:
        """Plan + mutate. Caller must hold the turn lock (or have checked
        :meth:`EditorState.is_busy` under it)."""
        plan = self.plan(action, rows, target, text)
        store = self.store
        before_sid = self.state.get_session_id()
        before_count = len(store.messages(before_sid)) if before_sid else 0
        self._snapshot(before_sid)
        cps = self.checkpoints.read()
        new_sid: Optional[str] = before_sid
        try:
            if plan.target_turn is not None:
                if plan.source_session is None or (plan.cut_before and plan.cut_entry is None):
                    new_sid = None  # nothing of that session survives
                else:
                    msgs = store.messages(plan.source_session)
                    transform, _ = make_transform(store, msgs, cps, plan.edits)
                    new_sid = store.fork(plan.source_session, plan.cut_entry, transform)
            scrubs = [s["scrub"] for s in plan.edits.values() if "scrub" in s]
            mutate_turn_log(self.turn_log_path, drop_after_ts=plan.drop_after_ts, scrubs=scrubs)
            kept = [
                c for c in cps
                if plan.drop_after_ts is None or c.started < plan.drop_after_ts
            ]
            if new_sid and new_sid != plan.source_session and plan.source_session:
                kept = _remap_checkpoints(kept, plan.source_session, new_sid, store.id_map(new_sid))
            self.checkpoints.rewrite(kept)
            if plan.drop_after_ts is not None:
                self._maybe_shelve_summary(plan.drop_after_ts)
            self._switch(new_sid)
        except Exception:
            self.restore()
            raise
        after_count = len(store.messages(new_sid)) if new_sid else 0
        return {
            "ok": True,
            "plan": plan.summary(),
            "session_before": before_sid,
            "session_after": new_sid,
            "message_count_before": before_count,
            "message_count_after": after_count,
        }

    def restore(self) -> dict:
        meta_p = self.backup_dir / "meta.json"
        if not meta_p.is_file():
            raise ContextNotFound("no rewind backup to restore")
        meta = json.loads(meta_p.read_text())
        for name, dest in (
            ("speaking-turns.jsonl", self.turn_log_path),
            (CHECKPOINT_FILE, self.checkpoints.path),
        ):
            src = self.backup_dir / name
            if src.is_file():
                shutil.copy2(src, dest)
        if self.summary_path is not None:
            src = self.backup_dir / "context-summary.md"
            if src.is_file():
                shutil.copy2(src, self.summary_path)
        self._switch(meta.get("session_id"))
        return {"ok": True, "session_id": meta.get("session_id")}

    # -- internals -------------------------------------------------------
    def _snapshot(self, sid: Optional[str]) -> None:
        """One-deep backup. The source session file itself is never
        modified (forks are new files), so recording its id is enough to
        roll back; a copy rides along in case something prunes it."""
        if self.backup_dir.exists():
            shutil.rmtree(self.backup_dir)
        self.backup_dir.mkdir(parents=True)
        for src, name in (
            (self.turn_log_path, "speaking-turns.jsonl"),
            (self.checkpoints.path, CHECKPOINT_FILE),
            (self.summary_path, "context-summary.md"),
        ):
            if src is not None and src.is_file():
                shutil.copy2(src, self.backup_dir / name)
        if sid and self.store is not None:
            p = self.store.path(sid)
            if p is not None:
                shutil.copy2(p, self.backup_dir / p.name)
        (self.backup_dir / "meta.json").write_text(
            json.dumps({"session_id": sid, "saved_at": time.time(), "harness": self.store.kind})
        )

    def _maybe_shelve_summary(self, cut_ts: float) -> None:
        """A compaction summary written after the cut describes dropped
        history; move it aside so a cold start doesn't re-inject it."""
        p = self.summary_path
        if p is None or not p.is_file():
            return
        try:
            if p.stat().st_mtime >= cut_ts:
                os.replace(p, self.backup_dir / "context-summary.shelved.md")
        except OSError:
            pass

    def _switch(self, sid: Optional[str]) -> None:
        from core import session as session_state

        self.state.set_session_id(sid)
        if sid:
            session_state.write(self.session_path, sid)
        else:
            session_state.clear(self.session_path)
        if self._on_reset is not None:
            self._on_reset()


async def handle_request(
    editor: "ContextEditor",
    turn_lock: asyncio.Lock,
    payload: dict,
    *,
    emit: Optional[Callable[..., None]] = None,
) -> tuple[int, dict]:
    """HTTP-agnostic request handler: ``(status, body)``.

    ``action``: ``info`` | ``preview`` (``op`` = the action to dry-run) |
    ``rewind`` | ``edit`` | ``delete`` | ``restore``. Mutations refuse
    with 409 while a turn holds ``turn_lock`` and otherwise hold it for
    their duration, so no turn can start against a half-switched
    session. Bodies carry ids and counts only — never message content.
    """
    action = str(payload.get("action") or "")
    try:
        if action == "info":
            return 200, editor.info()
        rows = payload.get("rows") or []
        if not isinstance(rows, list):
            raise ContextEditError("rows must be a list")
        target = payload.get("target")
        text = payload.get("text")
        if action == "preview":
            plan = editor.plan(str(payload.get("op") or ""), rows, int(target), text)
            return 200, {"ok": True, "plan": plan.summary(), "busy": turn_lock.locked()}
        if action not in ("rewind", "edit", "delete", "restore"):
            return 400, {"error": f"unknown action {action!r}"}
        if turn_lock.locked():
            raise ContextBusy("a turn is in flight; try again when it's done")
        async with turn_lock:
            if action == "restore":
                result = await asyncio.to_thread(editor.restore)
            else:
                result = await asyncio.to_thread(editor.apply, action, rows, int(target), text)
        if emit is not None:
            emit(
                "context_rewind",
                action=action,
                session_before=result.get("session_before"),
                session_after=result.get("session_after") or result.get("session_id"),
                count_before=result.get("message_count_before"),
                count_after=result.get("message_count_after"),
            )
        return 200, result
    except ContextEditError as exc:
        return exc.status, {"error": str(exc)}
    except (TypeError, ValueError) as exc:
        return 400, {"error": f"bad request: {type(exc).__name__}"}


def _remap_checkpoints(
    cps: list[Checkpoint], src: str, dst: str, ids: dict[str, str]
) -> list[Checkpoint]:
    """Point kept checkpoints of the forked session at the fork, so later
    in-place edits / rewinds resolve against the live session. Turns in
    older sessions are left alone (they still fork from their own file)."""
    out = []
    for c in cps:
        c = Checkpoint(**asdict(c))
        if c.session_before == src and c.leaf_before in ids:
            c.session_before, c.leaf_before = dst, ids[c.leaf_before]
        if c.session_after == src and c.leaf_after in ids:
            c.session_after, c.leaf_after = dst, ids[c.leaf_after]
        out.append(c)
    return out


def store_for_harness(harness: str, *, skills_cwd: Path) -> Optional[SessionStore]:
    if harness == "claude-code":
        return ClaudeSessionStore(skills_cwd)
    if harness == "pi-mono":
        from kernels.pi.kernel import _resolve_session_dir

        return PiSessionStore(Path(_resolve_session_dir()))
    return None


__all__ = [
    "ACTIONS",
    "Checkpoint",
    "CheckpointLog",
    "ClaudeSessionStore",
    "ContextBusy",
    "ContextConflict",
    "ContextEditError",
    "ContextEditor",
    "ContextNotFound",
    "ContextUnsupported",
    "EditorState",
    "PiSessionStore",
    "Plan",
    "Row",
    "assign_turns",
    "build_plan",
    "chat_at_from_prompt",
    "handle_request",
    "is_chat_emission",
    "make_transform",
    "mutate_turn_log",
    "store_for_harness",
]
