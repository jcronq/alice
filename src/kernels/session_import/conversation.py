"""A conversation in no harness's own words.

Readers turn a harness's stored session into a :class:`Conversation`; writers
turn one into another harness's session. What a reader could not carry over is
counted in ``left_out`` (names and numbers, never content).
"""

from __future__ import annotations

import datetime
import json
from collections import Counter
from dataclasses import dataclass, field, replace
from typing import Any, Iterable, Optional, Union


class SessionImportError(Exception):
    """A session that cannot be imported. The text never quotes the session."""


@dataclass(frozen=True)
class Text:
    text: str


@dataclass(frozen=True)
class Image:
    data: str  # base64
    mime: str


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    args: dict[str, Any]


Block = Union[Text, Image, ToolCall]


@dataclass(frozen=True)
class Message:
    """``id`` must stay the same each time the source is read: a second import
    recognises messages by it. ``call_id`` is set on ``tool`` messages."""

    id: str
    role: str  # "user" | "assistant" | "tool"
    blocks: tuple[Block, ...]
    at: int = 0  # ms since the epoch; 0 = unknown
    call_id: str = ""
    is_error: bool = False
    model: str = ""

    @property
    def calls(self) -> list[ToolCall]:
        return [b for b in self.blocks if isinstance(b, ToolCall)]


@dataclass
class Conversation:
    """The active branch since its last compaction, oldest first."""

    harness: str
    session_id: str
    cwd: str
    messages: list[Message]
    summary: str = ""  # the latest compaction summary, if there is one
    summary_id: str = ""
    left_out: Counter[str] = field(default_factory=Counter)


# One user message, or one assistant message and then one result per call, in
# the order of the calls. Never split.
Step = list[Message]


def steps(messages: Iterable[Message], left_out: Counter[str]) -> list[Step]:
    """Group messages into steps, each call next to its own result.

    A call without a result gets one that says so; a result without a call is
    dropped. Call ids may repeat over a session (some models number them per
    turn): a result belongs to the latest message with an open call of its id.
    """
    out: list[tuple[Message, dict[int, Message]]] = []
    open_calls: dict[str, list[tuple[dict[int, Message], int]]] = {}
    for m in messages:
        if m.role == "tool":
            waiting = open_calls.get(m.call_id)
            if waiting:
                results, n = waiting.pop(0)
                results[n] = m
            else:
                left_out["results_without_call"] += 1
            continue
        if not m.blocks:
            continue
        out.append((m, {}))
        for call in m.calls:
            open_calls[call.id] = []
        for n, call in enumerate(m.calls):
            open_calls[call.id].append((out[-1][1], n))
    grouped: list[Step] = []
    for m, results in out:
        step = [m]
        for n, call in enumerate(m.calls):
            result = results.get(n)
            if result is None:
                left_out["calls_without_result"] += 1
                result = Message(
                    id=f"{m.id}:{call.id}:none",
                    role="tool",
                    blocks=(Text("(no result was recorded for this call)"),),
                    at=m.at,
                    call_id=call.id,
                    is_error=True,
                )
            step.append(result)
        grouped.append(step)
    return grouped


_IMAGE_TOKENS = 1200


def tokens(blocks: Iterable[Block]) -> int:
    """Rough size: four bytes a token, a flat rate per image (as pi does)."""
    size = 0
    for b in blocks:
        if isinstance(b, Text):
            size += len(b.text.encode("utf-8", "replace"))
        elif isinstance(b, Image):
            size += 4 * _IMAGE_TOKENS
        else:
            size += len(b.name) + len(json.dumps(b.args, ensure_ascii=False).encode("utf-8", "replace"))
    return size // 4 + 1


def step_tokens(step: Step) -> int:
    return sum(tokens(m.blocks) for m in step)


def keep_newest(all_steps: list[Step], budget: int, left_out: Counter[str]) -> list[Step]:
    """The newest whole steps that fit ``budget`` tokens.

    When that starts in the middle of a turn, the turn's own request is kept
    as well. Only a last step that is too big by itself is shortened.
    """
    if not all_steps:
        return []
    used = 0
    start = len(all_steps)
    while start > 0:
        size = step_tokens(all_steps[start - 1])
        if used + size > budget:
            break
        used += size
        start -= 1
    if start == len(all_steps):
        left_out["shortened_steps"] += 1
        start -= 1
        kept = [_shorten(all_steps[start], budget)]
        used = step_tokens(kept[0])
    else:
        kept = all_steps[start:]
    if start and kept[0][0].role != "user":
        opening = next((i for i in range(start - 1, -1, -1) if all_steps[i][0].role == "user"), None)
        if opening is not None:
            request = all_steps[opening]
            # Room for it comes from the oldest steps, never from the last one.
            while len(kept) > 1 and used + step_tokens(request) > budget:
                used -= step_tokens(kept.pop(0))
                start += 1
            if used + step_tokens(request) <= budget:
                kept = [request, *kept]
                start -= 1
    left_out["older_messages"] += sum(len(s) for s in all_steps) - sum(len(s) for s in kept)
    return kept


def shorten_text(text: str, limit: int) -> str:
    """``text`` cut in the middle to about ``limit`` characters."""
    if len(text) <= limit:
        return text
    half = max(limit // 2, 1)
    return f"{text[:half]}\n[… {len(text) - 2 * half} characters left out …]\n{text[-half:]}"


def _shorten(step: Step, budget: int) -> Step:
    def cut(value: Any, limit: int) -> Any:
        if isinstance(value, str):
            return shorten_text(value, limit)
        if isinstance(value, list):
            return [cut(v, limit) for v in value]
        if isinstance(value, dict):
            return {k: cut(v, limit) for k, v in value.items()}
        return value

    def cut_block(b: Block, limit: int) -> Block:
        if isinstance(b, Text):
            return Text(cut(b.text, limit))
        if isinstance(b, ToolCall):
            return replace(b, args=cut(b.args, limit))
        return Text("(image left out)") if limit < 4 * _IMAGE_TOKENS else b

    limit = max(budget, 1) * 4
    while True:
        out = [replace(m, blocks=tuple(cut_block(b, limit) for b in m.blocks)) for m in step]
        if step_tokens(out) <= budget or limit < 40:
            return out
        limit //= 2


# -- helpers for readers ----------------------------------------------------


def read_jsonl(path: Any, size: int, left_out: Counter[str]) -> list[dict[str, Any]]:
    """The first ``size`` bytes of a JSONL file, one dict per line.

    The file may be in use: a last line that is only half written, or any
    other damaged one, is counted and skipped.
    """
    rows: list[dict[str, Any]] = []
    with open(path, "rb") as fh:
        while size > 0:
            line = fh.readline(size)
            if not line:
                break
            size -= len(line)
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except (ValueError, RecursionError):
                left_out["unreadable_lines"] += 1
                continue
            if isinstance(row, dict):
                rows.append(row)
    return rows


def to_ms(stamp: Any) -> int:
    """ISO text or epoch seconds → ms since the epoch; 0 when neither."""
    try:
        if isinstance(stamp, (int, float)):
            return int(stamp * 1000)
        when = datetime.datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
        if when.tzinfo is None:
            when = when.replace(tzinfo=datetime.timezone.utc)
        return int(when.timestamp() * 1000)
    except (ValueError, OverflowError):
        return 0


def data_url_image(url: Any) -> Optional[Image]:
    """An inline ``data:image/…;base64,`` URL as an image; else None."""
    if not isinstance(url, str) or not url.startswith("data:image/"):
        return None
    head, sep, data = url.partition(",")
    if not sep or not head.endswith(";base64"):
        return None
    return Image(data=data, mime=head[5:].split(";", 1)[0])


def parse_args(raw: Any) -> dict[str, Any]:
    """Tool arguments as a dict, whatever the harness stored."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {"input": raw}
    return raw if isinstance(raw, dict) else {"input": raw}
