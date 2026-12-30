#!/usr/bin/env python3
"""How many notes say whose they are (``of``), where they were heard (``heard``) and how far out
they may go (``ring``).

Reads only, and prints numbers: no names, no titles, no text.

    PYTHONPATH=src python scripts/count_note_owners.py [--mind ~/alice-mind] [--json]
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
from collections import Counter

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from core.note_fields import SYSTEM, UNKNOWN, NoteFields, read  # noqa: E402
from indexer.yaml_lite import parse_frontmatter, split_frontmatter  # noqa: E402

EVENTS = ("meal", "workout", "weight", "lift", "waist", "reminder")


def fields_of(path: pathlib.Path) -> NoteFields:
    text = path.read_text(encoding="utf-8", errors="replace")
    if path.suffix == ".json":
        doc = json.loads(text)
        return read(doc if isinstance(doc, dict) else {})
    if path.suffix == ".jsonl":
        doc = json.loads(text.strip().splitlines()[-1])
        return read(doc if isinstance(doc, dict) else {})
    if text.startswith("# note"):              # the GitHub watcher's: a header without fences
        return read(parse_frontmatter(text.split("\n\n", 1)[0]))
    return read(split_frontmatter(text)[0])


def kind(of: tuple[str, ...]) -> str:
    if not of:
        return "without"
    return "several" if len(of) > 1 else of[0] if of[0] in (SYSTEM, UNKNOWN) else "one person"


def count(mind: pathlib.Path) -> dict[str, dict[str, int]]:
    inbox, vault = mind / "inner" / "notes", mind / "cortex-memory"
    places: dict[str, list[pathlib.Path]] = {
        "waiting": [p for p in inbox.glob("*") if p.suffix in (".md", ".json", ".jsonl") and p.name[0] != "."],
        "drained": [p for p in inbox.glob(".consumed/**/*") if p.suffix in (".md", ".json", ".jsonl")],
        "failed": [p for p in inbox.glob(".failed/**/*") if p.suffix in (".md", ".json", ".jsonl")],
    }
    for p in vault.rglob("*.md"):
        inside = p.relative_to(vault).parts
        if not any(x.startswith(".") for x in inside):
            places.setdefault("vault" + (f"/{inside[0]}" if len(inside) > 1 else ""), []).append(p)
    out: dict[str, dict[str, int]] = {}
    for place, paths in sorted(places.items()):
        n: Counter[str] = Counter()
        for p in paths:
            try:
                f = fields_of(p)
            except (OSError, ValueError, IndexError):
                n["unreadable"] += 1
                continue
            n[kind(f.of)] += 1
            n.update(f"heard {h}" for h in f.heard)
            if f.ring:
                n[f"ring {f.ring}"] += 1
        out[place] = dict(n)
    out["events"] = events(mind / "memory" / "events.jsonl")
    return out


def events(path: pathlib.Path) -> dict[str, int]:
    """Meals, workouts and the like, by whether they are down for somebody."""
    n: Counter[str] = Counter()
    if path.is_file():
        with path.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and row.get("type") in EVENTS:
                    who = row.get("subject")
                    n["without" if not who else who if who in (SYSTEM, UNKNOWN) else "one person"] += 1
    return dict(n)


def main() -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    ap.add_argument("--mind", type=pathlib.Path, default=pathlib.Path.home() / "alice-mind")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    if not args.mind.is_dir():
        ap.error(f"no such folder: {args.mind}")
    found = count(args.mind)
    if args.json:
        print(json.dumps(found, indent=2))
        return 0
    for place, n in found.items():
        without = n.get("without", 0)
        have = sum(v for k, v in n.items() if k not in ("without", "unreadable") and not k.startswith(("heard ", "ring ")))
        more = ", ".join(f"{v} {k}" for k, v in sorted(n.items()) if k != "without")
        print(f"{place}: {have} with, {without} without" + (f"  ({more})" if more else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
