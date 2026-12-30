#!/usr/bin/env python3
"""How many events in ``memory/events.jsonl`` have lost what was said: they hold only ``note_type``. Per month, and how
many of them could be filled again from the dailies.

Reads only ``events.jsonl`` and the dailies, changes nothing, and prints numbers: no text, no names.

    PYTHONPATH=src python scripts/count_empty_events.py [--mind ~/alice-mind] [--json]

* clear: one line of that day's daily has the event's type and its minute (one more or less), and no other event
  fits that line.
* perhaps: there are lines within ten minutes, but somebody has to look which one it is.
* no: nothing in the daily fits.
"""

from __future__ import annotations

import argparse
import datetime
import json
import pathlib
import re
import sys
from collections import Counter
from typing import Any, Optional

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from alice_thinking.note_event import ABOUT_THE_NOTE, TYPES  # noqa: E402

#: What every event has, whatever it is about.
_FRAME = {"ts", "type", "subject", "source", "data", "of", "heard", "group", "ring", "between_us", "confidential", "from_note"}
_LINE = re.compile(r"^\s*[-*]\s+\**\s*(\d{1,2}):(\d\d)\s*(?:([ap])\.?m\b)?[^—–-]*[—–-]+\s*(.*)$", re.I)
_MARK = re.compile(r"\s*\([^()]*\)\s*$")


def lost(row: dict[str, Any]) -> Optional[str]:
    """"only note_type", "only the note's header" (more of it, still nothing of what was said), or ``None``."""
    data = row.get("data")
    if data is not None and not isinstance(data, dict):
        return None
    keys = {*(data or {}), *(row.keys() - _FRAME)}
    if "note_type" not in keys or not keys <= ABOUT_THE_NOTE:
        return None
    return "only note_type" if keys == {"note_type"} else "only the note's header"


def lines_of(daily: pathlib.Path) -> list[tuple[int, str]]:
    """(minute of the day, what stands behind it) of every line with a time."""
    out = []
    if daily.is_file():
        for line in daily.read_text(encoding="utf-8", errors="replace").split("\n"):
            if m := _LINE.match(line):
                hour = int(m[1]) % 12 + (12 if m[3].lower() == "p" else 0) if m[3] else int(m[1])
                out.append((hour * 60 + int(m[2]), m[4]))
    return out


def says(kind: str, text: str) -> bool:
    """A line of this type, with something behind it."""
    m = re.match(rf"\W*{re.escape(kind)}\W*:[\s*]*(.*)$", text, re.I)
    return bool(m and _MARK.sub("", m[1]).strip())


def count(mind: pathlib.Path) -> dict[str, dict[str, int]]:
    months: dict[str, Counter[str]] = {}
    empty: list[tuple[str, str, int, str]] = []            # month, day, minute, type
    path = mind / "memory" / "events.jsonl"
    if path.is_file():
        with path.open(encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                try:
                    row = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(row, dict) or row.get("type") not in TYPES:
                    continue
                try:
                    at = datetime.datetime.fromisoformat(re.sub(r"[Zz]$", "+00:00", str(row.get("ts"))))
                    if at.tzinfo and not at.utcoffset():
                        at = at.astimezone()                # dailies go by the local day
                    month, day, minute = f"{at:%Y-%m}", f"{at:%Y-%m-%d}", at.hour * 60 + at.minute
                except ValueError:
                    month, day, minute = "without a date", "", 0
                n = months.setdefault(month, Counter())
                n["events"] += 1
                if what := lost(row):
                    n[what] += 1
                    empty.append((month, day, minute, row["type"]))

    dailies: dict[str, list[tuple[int, str]]] = {}
    fitting: list[list[tuple[str, int]]] = []
    for _month, day, minute, kind in empty:
        if day not in dailies:
            dailies[day] = lines_of(mind / "cortex-memory" / "dailies" / f"{day}.md") if day else []
        fitting.append([(day, i) for i, (at, text) in enumerate(dailies[day]) if abs(at - minute) <= 1 and says(kind, text)])
    wanted = Counter(line for lines in fitting for line in lines)
    for (month, day, minute, _kind), lines in zip(empty, fitting):
        if len(lines) == 1 and wanted[lines[0]] == 1:
            months[month]["clear"] += 1
        elif lines or any(abs(at - minute) <= 10 for at, _text in dailies[day]):
            months[month]["perhaps"] += 1
        else:
            months[month]["no"] += 1
    keys = ("events", "only note_type", "only the note's header", "clear", "perhaps", "no")
    out = {m: {k: n[k] for k in keys} for m, n in sorted(months.items())}
    out["all"] = {k: sum(n[k] for n in out.values()) for k in keys}
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--mind", type=pathlib.Path, default=pathlib.Path.home() / "alice-mind")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    if not args.mind.is_dir():
        ap.error(f"no such folder: {args.mind}")
    found = count(args.mind)
    if args.json:
        print(json.dumps(found, indent=2))
        return 0
    for month, n in found.items():
        print(f"{month}: {n['events']} events, {n['only note_type']} with only note_type, {n['only the note' + chr(39) + 's header']} with only the "
              f"note's header. From the dailies: {n['clear']} clear, {n['perhaps']} perhaps, {n['no']} no")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
