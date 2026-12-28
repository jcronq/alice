"""What a session begins with after it was condensed, in three ways.

=============  ============================================================
``speaking``   her summary and the newest turns in short, in front of the
               first prompt, as the daemon puts them there
``pi-prompt``  the same, with the summary pi wrote on the same request
``pi-own``     what pi's own compaction leaves: its summary, then the newest
               messages word for word
=============  ============================================================

``speaking`` is the session as it is, so an ordinary shadow turn. For the other
two, everything said since the roll stays the same; only the beginning changes.

``summary`` is for any turn (``replay --from-summary``): as if the session had
been condensed right before it. pi then has no example of Speaking's way to
answer but in the newest turns.
"""

from __future__ import annotations

import json
import pathlib
import re
from dataclasses import replace
from typing import Any, Callable, Optional

from alice_speaking.domain.turn_log import TurnLog
from alice_speaking.pipeline.compaction import build_summary_preamble
from alice_speaking.turn_runner import SUMMARY_TAIL_TURNS
from kernels.session_import.conversation import Step, Text
from kernels.session_import.pi_store import PiStore
from kernels.session_import.source import Draft, Source, create_file, file_fingerprint

from .history import History, write_pi_session
from .home import Home

SPEAKING, PI_PROMPT, PI_OWN = "speaking", "pi-prompt", "pi-own"
SUMMARY = "summary"
METHODS = (SPEAKING, PI_PROMPT, PI_OWN)

_HEAD = build_summary_preamble("", []).strip()
_LAST_REPLY = "\n[alice] "
_REPLY_MAX = 400  # what render_for_prompt leaves of one
#: How the daemon's prompts begin. The preamble ends where one of them does.
_PROMPT = re.compile(
    r"\n\n(?=\[(?:SOUL PAGE|Cut-off requests|Internal|Signal|CLI|group:)"
    r"|\[[^\]\n]{1,40}'s conversation|Background (?:task|command) )"
)


class NoStart(RuntimeError):
    """This beginning can't be made. The text never quotes the session."""


def text_file(home: Home, compaction: str, method: str) -> pathlib.Path:
    return home.condensed / compaction / f"{method}.md"


def own_session(home: Home, compaction: str) -> pathlib.Path:
    return home.condensed / compaction / "pi-own-session.jsonl"


# -- the daemon's preamble ----------------------------------------------------


def with_summary(text: str, real: str, new: str) -> Optional[str]:
    """``text`` with another summary in place of hers, or None if it isn't there."""
    at = text.find(f"{_HEAD}\n\n{real}")
    if at < 0:
        return None
    at += len(_HEAD) + 2
    return text[:at] + new + text[at + len(real) :]


def without_preamble(text: str, real: str) -> Optional[str]:
    """``text`` without her summary and the newest turns behind it."""
    at = text.find(f"{_HEAD}\n\n{real}")
    if at < 0:
        return None
    rest = text[at + len(_HEAD) + 2 + len(real) :]
    if rest.startswith("\n\n---\nRecent turns:\n"):
        last = rest.rfind(_LAST_REPLY)
        end = _PROMPT.search(rest, max(last, 0))
        if last < 0 or end is None or end.start() - last > len(_LAST_REPLY) + _REPLY_MAX:
            raise NoStart("it is not clear where the newest turns end in the first prompt")
        rest = rest[end.start() :]
    return text[:at] + rest.removeprefix("\n\n")


def _change_first(
    steps: list[Step], prompt: str, change: Callable[[str], Optional[str]]
) -> Optional[tuple[list[Step], str]]:
    """The beginning is in the session's first message, or in the prompt when
    this is the first turn."""
    if not steps:
        changed = change(prompt)
        return None if changed is None else ([], changed)
    first = steps[0][0]
    for n, block in enumerate(first.blocks):
        if isinstance(block, Text) and (changed := change(block.text)) is not None:
            blocks = (*first.blocks[:n], Text(changed), *first.blocks[n + 1 :])
            return [[replace(first, blocks=blocks), *steps[0][1:]], *steps[1:]], prompt
    return None


# -- the pi session for a turn ------------------------------------------------


def session_from(
    home: Home, start: str, past: History, prompt: str, cwd: str
) -> tuple[Optional[Source], str]:
    """The session and prompt of a turn as if Speaking had been condensed the
    ``start`` way. Which time it was follows from the summary in the session."""
    for real_file in home.condensed.glob(f"*/{SPEAKING}.md"):
        real = real_file.read_text().strip()
        if _change_first(past.steps, prompt, lambda t: with_summary(t, real, real)) is None:
            continue
        name = real_file.parent.name
        wanted = own_session(home, name) if start == PI_OWN else text_file(home, name, start)
        if not wanted.is_file():
            raise NoStart(f"there is no {start} summary for this session")
        if start == PI_OWN:
            changed = _change_first(past.steps, prompt, lambda t: without_preamble(t, real))
            assert changed is not None
            return after_own(wanted, changed[0], cwd), changed[1]
        new = wanted.read_text().strip()
        changed = _change_first(past.steps, prompt, lambda t: with_summary(t, real, new))
        assert changed is not None
        return write_pi_session(replace(past, steps=changed[0]), cwd), changed[1]
    raise NoStart("the session does not begin with a summary the shadow has")


def as_if_condensed(mind: pathlib.Path, at: float, prompt: str, summary: str) -> str:
    """``prompt`` as the first one of a new session, as the daemon would have
    put it at that time."""
    log = TurnLog(mind / "inner" / "state" / "speaking-turns.jsonl")
    before = [t for t in log.tail(10_000) if t.ts < at]
    return f"{build_summary_preamble(summary, before[-SUMMARY_TAIL_TURNS:])}\n\n{prompt}"


def after_own(path: pathlib.Path, steps: list[Step], cwd: str) -> Source:
    """pi's condensed session, and ``steps`` behind it."""
    source = Source("pi", path.stem, path, file_fingerprint(path))
    return PiStore().write(Draft("claude-code", cwd, "", steps, after=source))


def keep_own(session: pathlib.Path, to: pathlib.Path) -> dict[str, Any]:
    """Save what pi still uses of a session it has just condensed: the entry
    with the summary and the messages it kept. Returns that entry."""
    header, *rows = [json.loads(line) for line in session.read_text().splitlines()]
    at = max(i for i, r in enumerate(rows) if r.get("type") == "compaction")
    first = next(i for i, r in enumerate(rows) if r["id"] == rows[at]["firstKeptEntryId"])
    kept = [{**rows[first], "parentId": None}, *rows[first + 1 : at + 1]]
    to.unlink(missing_ok=True)
    create_file(to, (json.dumps(r, ensure_ascii=False) for r in [header, *kept]))
    return {**rows[at], "kept": sum(r.get("type") == "message" for r in kept)}
