"""Speaking's session at one of its turns: what was there before, the prompt, and
what Speaking did with it.

Claude Code only ever adds to a session file, so any earlier moment can be read
again: it is the file up to where the turn's prompt begins. A shadow turn can
therefore run at any time after the real one and still see what Speaking saw.

The conversion itself is :mod:`kernels.session_import`. Two things differ:

* Nothing is cut while it fits (``MAX_HISTORY_TOKENS``). When it doesn't, the
  beginning moves in steps of ``CUT_STEP_TOKENS``, always to the same place for
  the same history. The importer's own rule (the newest half of the window)
  starts somewhere else each turn, and the model would read everything again.
* Call ids the importer would replace at random are replaced the same way every
  time, for the same reason.
"""

from __future__ import annotations

import hashlib
import json
import pathlib
import re
from collections import Counter
from dataclasses import dataclass, field, replace
from typing import Any, Optional

from kernels.session_import.claude_code import ClaudeCodeReader
from kernels.session_import.conversation import (
    Conversation,
    Message,
    SessionImportError,
    Step,
    Text,
    ToolCall,
    step_tokens,
    steps,
    to_ms,
)
from kernels.session_import.pi_store import PiStore
from kernels.session_import.source import Draft, Source

#: By the importer's rough count (4 bytes a token).
MAX_HISTORY_TOKENS = 700_000
CUT_STEP_TOKENS = 200_000


@dataclass(frozen=True)
class Place:
    """Where a turn is in the session file."""

    path: pathlib.Path
    start: int  # the prompt's line begins here
    end: int  # the next turn's prompt, or the end of the file
    uuid: str
    prompt: str


@dataclass
class SpeakingTurn:
    text: str  # the last thing said; on Signal nobody reads it
    calls: list[tuple[ToolCall, str, bool]]  # call, result, is_error
    joined: int  # messages that came in while the turn ran


@dataclass
class History:
    steps: list[Step]
    summary: str
    tokens: int
    messages: int
    cut_tokens: int = 0
    cut_messages: int = 0
    left_out: dict[str, int] = field(default_factory=dict)  # by the importer
    cut: list[Step] = field(default_factory=list, repr=False)


def _prompt_of(row: dict[str, Any]) -> Optional[str]:
    """The text of a row that opens a turn, else None."""
    if row.get("type") != "user" or row.get("isSidechain") or row.get("isMeta"):
        return None
    if row.get("isCompactSummary"):
        return None
    content = (row.get("message") or {}).get("content")
    if isinstance(content, list):
        if any(not isinstance(b, dict) or b.get("type") != "text" for b in content):
            return None
        content = "\n".join(b["text"] for b in content)
    return content if isinstance(content, str) and content else None


def find_turn(path: pathlib.Path, *, marker: str, after: float, before: float) -> Optional[Place]:
    """The prompt with ``marker`` in it that was written between two times."""
    found: Optional[tuple[int, str, str]] = None
    at = 0
    with path.open("rb") as fh:
        for line in fh:
            start, at = at, at + len(line)
            if b'"user"' not in line or not line.endswith(b"\n"):
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            prompt = _prompt_of(row) if isinstance(row, dict) else None
            if prompt is None:
                continue
            if found:
                return Place(path, found[0], start, found[1], found[2])
            when = to_ms(row.get("timestamp")) / 1000
            if after - 1 <= when <= before + 1 and marker in prompt:
                found = (start, str(row["uuid"]), prompt)
    return Place(path, found[0], at, found[1], found[2]) if found else None


def _read(path: pathlib.Path, size: int) -> Conversation:
    return ClaudeCodeReader().read(Source("claude-code", path.stem, path, f"{size}:0"))


def _plain(message: Message) -> str:
    return "\n".join(b.text for b in message.blocks if isinstance(b, Text))


def speaking_turn(place: Place) -> SpeakingTurn:
    messages = _read(place.path, place.end).messages
    begin = next((i for i, m in enumerate(messages) if m.id == place.uuid), None)
    if begin is None:
        raise SessionImportError("the turn is not part of the conversation any more")
    text, calls, joined = "", [], 0
    for step in steps(messages[begin + 1 :], Counter()):
        if step[0].role == "user":
            joined += 1
            continue
        text = _plain(step[0]) or text
        for call, result in zip(step[0].calls, step[1:]):
            calls.append((call, _plain(result), result.is_error))
    return SpeakingTurn(text, calls, joined)


def history_before(
    place: Place, *, limit: int = MAX_HISTORY_TOKENS, newest: Optional[int] = None
) -> History:
    """Everything before the turn. ``newest``: only about that many tokens, to
    compare answers with a long and a short memory."""
    try:
        conv = _read(place.path, place.start)
    except SessionImportError:  # the first turn of a session
        return History([], "", 0, 0)
    left_out: Counter[str] = Counter(conv.left_out)
    everything = _same_ids(steps(conv.messages, left_out))
    sizes = [step_tokens(s) for s in everything]
    start = _newest(sizes, newest) if newest else _cut(everything, sizes, limit)
    kept, cut = everything[start:], everything[:start]
    summary = conv.summary.strip()
    if cut:
        note = f"[{sum(map(len, cut))} older messages did not fit and were left out.]"
        summary = f"{summary}\n\n{note}" if summary else note
    return History(
        steps=kept,
        summary=summary,
        tokens=sum(sizes[start:]) + len(summary) // 4,
        messages=sum(map(len, kept)),
        cut_tokens=sum(sizes[:start]),
        cut_messages=sum(map(len, cut)),
        left_out={k: v for k, v in sorted(left_out.items()) if v},
        cut=cut,
    )


def _cut(everything: list[Step], sizes: list[int], limit: int) -> int:
    over = sum(sizes) - limit
    if over <= 0:
        return 0
    step = min(CUT_STEP_TOKENS, limit)
    drop = -(-over // step) * step  # in whole steps, so it stays put for a while
    passed = 0
    for i, size in enumerate(sizes):
        # A history that starts with a request reads like one.
        if passed >= drop and everything[i][0].role == "user":
            return i
        passed += size
    return _newest(sizes, limit)


def _newest(sizes: list[int], budget: int) -> int:
    start, used = len(sizes), 0
    while start > 0 and used + sizes[start - 1] <= budget:
        start -= 1
        used += sizes[start]
    return start


def _same_ids(all_steps: list[Step]) -> list[Step]:
    seen: set[str] = set()
    out: list[Step] = []
    for step in all_steps:
        ids: list[str] = []
        blocks = []
        for n, b in enumerate(step[0].blocks):
            if isinstance(b, ToolCall):
                call_id = b.id
                if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", call_id) or call_id in seen:
                    digest = hashlib.sha256(f"{step[0].id}:{n}:{b.id}".encode()).hexdigest()
                    call_id = f"call_{digest[:20]}"
                seen.add(call_id)
                ids.append(call_id)
                b = replace(b, id=call_id)
            blocks.append(b)
        results = [replace(m, call_id=i) for m, i in zip(step[1:], ids)]
        out.append([replace(step[0], blocks=tuple(blocks)), *results])
    return out


def write_pi_session(history: History, cwd: str) -> Optional[Source]:
    """As a new pi session in ``ALICE_PI_SESSION_DIR``."""
    if not history.steps and not history.summary:
        return None
    return PiStore().write(Draft("claude-code", cwd, history.summary, history.steps))


# -- did the history stay the same? ------------------------------------------


def fingerprints(history: History) -> list[str]:
    """One short hash per message, in order, of what the model gets to see."""
    out = [hashlib.sha256(history.summary.encode()).hexdigest()[:12]]
    for step in history.steps:
        for m in step:
            seen = repr((m.role, m.call_id, m.is_error, m.blocks))
            out.append(hashlib.sha256(seen.encode("utf-8", "replace")).hexdigest()[:12])
    return out


def same_beginning(before: list[str], now: list[str]) -> int:
    return next((i for i, (a, b) in enumerate(zip(before, now)) if a != b), min(len(before), len(now)))


# -- did the answer need what was cut? ---------------------------------------

_SPECIFIC = re.compile(
    r"(?:[~/][\w.@+-]+(?:/[\w.@+-]+)+)"  # a path
    r"|(?:\b(?=[\w-]*\d)[\w-]{5,}\b)"  # an id, a date, a longer number
    r"|(?:#\d+)"
    r"|(?:(?<=[a-z,;] )[A-Z][\w'-]{3,})"  # a name in the middle of a sentence
)


def _specifics(text: str) -> set[str]:
    return set(_SPECIFIC.findall(text))


def _all_text(all_steps: list[Step]) -> str:
    parts = []
    for step in all_steps:
        for m in step:
            for b in m.blocks:
                if isinstance(b, Text):
                    parts.append(b.text)
                elif isinstance(b, ToolCall):
                    parts.append(json.dumps(b.args, ensure_ascii=False))
    return "\n".join(parts)


def needed_from_cut(history: History, prompt: str, turn: SpeakingTurn) -> list[str]:
    """Names, ids and paths in what Speaking said and did that stood only in the
    part pi did not get. A hint that pi could not have known; no proof."""
    if not history.cut:
        return []
    said = "\n".join([turn.text, *(json.dumps(c.args, ensure_ascii=False) for c, _, _ in turn.calls)])
    # What Speaking found out during the turn, pi could have found out too.
    results = "\n".join(r for _, r, _ in turn.calls)
    known = "\n".join([prompt, history.summary, results, _all_text(history.steps)])
    old = _all_text(history.cut)
    return sorted(w for w in _specifics(said) if w in old and w not in known)
