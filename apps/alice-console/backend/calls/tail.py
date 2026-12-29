"""What the two of them said last, for the quick one: so she never starts empty.

Word for word and in one time order: the person's own chat in the console (typed, by voice, on
calls) and their direct messages on Signal. No model writes this, nothing keeps a summary up to
date. Only for a private call (:mod:`.private`); on any other the quick one gets none of it, and
isn't told that there is anything.

Left out: groups and other people; a silent turn ("…"); what was "(said in private)"; status posts of jobs;
and this call itself, which the quick one has anyway. A turn on Signal counts only if Alice's
daemon has marked it as direct (``channel`` in ``speaking-turns.jsonl``): older ones can't be told from a group.
"""
from __future__ import annotations

import json
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from .private import SAID

HOME = ZoneInfo("America/New_York")
MOST = 6000                  # characters, the newest. Measured: see docs/components/signal_calls.md
ONE = 700                    # …of one message
HOURS = 24.0
READ = 1 << 19               # bytes at the end of each file


def _rows(path: "Path | None") -> list[dict[str, Any]]:
    if path is None:
        return []
    try:
        with path.open("rb") as fh:
            fh.seek(max(0, fh.seek(0, 2) - READ))
            lines = fh.read().split(b"\n")
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def _when(at: Any) -> float:
    """Seconds, from "2026-12-29T13:03:42-0500", with a colon or a Z too: Python 3.10 reads only one of them."""
    if isinstance(at, (int, float)) and not isinstance(at, bool):
        return float(at)
    text = re.sub(r"([+-]\d\d)(\d\d)$", r"\1:\2", re.sub(r"[Zz]$", "+00:00", str(at or "")))
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return 0.0


def _worth(text: Any) -> str:
    text = " ".join(str(text or "").split())
    return "" if SAID in text or not text.strip(" .…-") else text if len(text) <= ONE else text[:ONE].rsplit(" ", 1)[0] + " …"


def tail(chat: "Path | None", turns: "Path | None", addresses: Iterable[str], name: str, *,
         before: float, most: int = MOST) -> str:
    """The last messages up to ``before`` (when this call began; what came on another channel since then,
    too), one a line. ``addresses``: their Signal number and account id."""
    said: list[tuple[float, str, str]] = []
    now, own = time.time(), set(addresses)
    for r in _rows(chat):
        at = _when(r.get("at"))
        if r.get("kind") == "status" and not r.get("written") or at >= before and (r.get("voice_mode") or r.get("by") or r.get("in_reply_to")):
            continue
        said.append((at, "you" if r.get("from") == "alice" else name, _worth(r.get("text"))))
    for r in _rows(turns):
        if r.get("channel") == "direct" and r.get("sender_number") in own:
            at = _when(r.get("ts"))
            said += [(at, name, _worth(r.get("inbound"))), (at + 0.001, "you", _worth(r.get("outbound")))]
    out: list[str] = []
    left = most
    for at, who, text in sorted((x for x in said if x[2] and now - x[0] < 3600 * HOURS), reverse=True):
        t = datetime.fromtimestamp(at, HOME)
        line = f"{t:%H:%M}{'' if t.date() == datetime.now(HOME).date() else ' yesterday'} {who}: {text}"
        if (left := left - len(line) - 1) < 0:
            break
        out.append(line)
    return "\n".join(reversed(out))
