#!/usr/bin/env python3
"""How many recordings in the primary owner's folder came from somebody else's login?

Until recordings had a folder per person (backend/clips.py), everybody's went into the
owner's. This only counts, and changes nothing:

    count_foreign_clips.py [--clips DIR] [--status DIR] [--clusters FILE]

A recording doesn't say who was signed in. A message that was made from one does: its row in
``.chat-<person>.jsonl`` has the recording's id. So this reads the names of the sound files
and, of each chat row, the id alone; no sound is opened, and no words are kept or printed.
A recording that never became a message (dropped, cancelled) or whose row has been deleted
can't be told: those are "not known". A message put together from several recordings names one.
"""
from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path

ID = r"\d{8}T\d{6}-[0-9a-f]{8}"
#: Taken out of the line as it stands, so that the message around it isn't even parsed.
IN_ROW = re.compile(rb'"voice_clip"\s*:\s*"(' + ID.encode() + rb')"')
THREAD = re.compile(r"\.chat-([a-z][a-z0-9_]{0,31})\.jsonl")
NOT_PEOPLE = {"trace", "status", "reactions"}       # files beside the chats


def ids_in(log: Path) -> set[str]:
    try:
        with log.open("rb") as fh:
            return {m[1].decode() for line in fh for m in [IN_ROW.search(line)] if m}
    except OSError:
        return set()


def count(clips: Path, status: Path, clusters: Path | None = None) -> dict:
    kept = {p.stem for p in clips.glob("*/*.wav") if re.fullmatch(ID, p.stem)}
    others = {m[1]: ids_in(p) & kept for p in sorted(status.glob(".chat-*.jsonl"))
              if (m := THREAD.fullmatch(p.name)) and m[1] not in NOT_PEOPLE}
    others = {who: ids for who, ids in others.items() if ids}
    theirs = set().union(*others.values())
    own = ids_in(status / ".chat.jsonl") & kept - theirs
    try:
        samples = {c.get("best_clip") for c in json.loads(clusters.read_text())["clusters"].values()} if clusters else set()
    except (OSError, ValueError, KeyError, AttributeError):
        samples = set()
    return {"recordings": len(kept), "owner": len(own),
            "others": {who: {"count": len(ids), "first": min(ids)[:8], "last": max(ids)[:8]} for who, ids in others.items()},
            "not_known": len(kept - theirs - own),
            "samples_of_others": len(samples & theirs)}


def main() -> None:
    share = Path.home() / ".local/share/alice-console"
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--clips", type=Path, default=Path(os.environ.get("ALICE_CONSOLE_VOICE_CLIPS_DIR") or share / "voice-clips"))
    ap.add_argument("--status", type=Path, default=Path.home() / "alice-mind/inner/status", help="where the chats are")
    ap.add_argument("--clusters", type=Path, default=Path.home() / ".config/alice-console/voice-clusters.json",
                    help="voice-clusters.json, for the samples under 'Who is this?'")
    a = ap.parse_args()
    for d in (a.clips, a.status):
        if not d.is_dir():
            raise SystemExit(f"no such folder: {d}")
    print(json.dumps(count(a.clips, a.status, a.clusters), indent=2))


if __name__ == "__main__":
    main()
