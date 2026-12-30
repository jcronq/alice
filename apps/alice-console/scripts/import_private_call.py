#!/usr/bin/env python3
"""Put the words of one private call where the console looks for them (backend/calls/kept.py).

For a call from before the console kept them itself. Run it on the console's machine, as the user
the console runs as:

    venv/bin/python scripts/import_private_call.py --person <console login id> \\
        --chat <folder>/chat.jsonl --hers <folder>/hers.json [--log <live chat log>] [--write]

``--chat``: the call's lines of the chat log, one JSON object a line, as they were: his with his words
and ``client_id`` or ``id``, hers with ``(said in private)`` and ``id``. ``--hers``: a JSON list of her
real words, one for each line of hers with the marker, in that order. If the numbers differ, nothing
is written: a wrong pairing would put words under the wrong message.

``--log``: the chat log the console reads. Only read: says how many of the lines have the marker there.
The words appear only in place of the marker.

Without ``--write`` it only says what it would do. It never prints a word of the call. The
originals are left as they are. Running it again replaces what it wrote before.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.calls.kept import Kept  # noqa: E402
from backend.calls.private import SAID  # noqa: E402
from backend.calls.tail import _when  # noqa: E402

FOLDER = "~/.local/share/alice-console/private-calls"      # as in systemd/alice-console.service


class Wrong(Exception):
    pass


def rows_of(path: Path) -> list[dict[str, Any]]:
    out = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            raise Wrong(f"line {n} of the chat lines is no JSON") from None
        if not isinstance(row, dict) or not (row.get("id") or row.get("client_id")):
            raise Wrong(f"line {n} of the chat lines has no id")
        out.append(row)
    if not out:
        raise Wrong("there are no chat lines")
    return out


def pair(rows: list[dict[str, Any]], hers: Any) -> list[tuple[str, str, str, Any]]:
    """Key, whose, words and time of every line that has some."""
    if not isinstance(hers, list) or not all(isinstance(x, str) and x.strip() for x in hers):
        raise Wrong("her words have to be a JSON list of texts, none of them empty")
    marked = [r for r in rows if r.get("from") == "alice" and str(r.get("text") or "").strip() == SAID]
    if len(marked) != len(hers):
        raise Wrong(f"{len(marked)} lines of hers have the marker, but there are {len(hers)} texts of hers")
    words, out = iter(hers), []
    for r in rows:
        mine, text = r.get("from") == "alice", str(r.get("text") or "").strip()
        if mine:
            text = next(words) if text == SAID else text
        elif text == SAID:
            raise Wrong("a line of his has only the marker: these aren't the originals")
        if text:
            out.append((str(r.get("id") or r.get("client_id")), "alice" if mine else "them", text, r.get("at")))
    return out


def marked_in(log: Path, keys: set[str]) -> tuple[int, int]:
    """Of these lines: how many are in the chat log, and how many of them with the marker."""
    there = marked = 0
    with log.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and str(row.get("id") or row.get("client_id")) in keys:
                there += 1
                marked += row.get("text") == SAID
    return there, marked


def main(argv: "list[str] | None" = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--person", required=True, help="as they sign in to the console")
    ap.add_argument("--chat", type=Path, required=True)
    ap.add_argument("--hers", type=Path, required=True)
    ap.add_argument("--log", type=Path)
    ap.add_argument("--to", type=Path, default=Path(os.environ.get("ALICE_CONSOLE_PRIVATE_DIR") or FOLDER))
    ap.add_argument("--write", action="store_true")
    a = ap.parse_args(argv)
    try:
        rows = rows_of(a.chat)
        try:
            hers = json.loads(a.hers.read_text(encoding="utf-8"))
        except ValueError:
            raise Wrong("her words are no JSON") from None
        lines = pair(rows, hers)
    except (OSError, UnicodeDecodeError) as e:
        print(f"Can't read it: {type(e).__name__}", file=sys.stderr)
        return 1
    except Wrong as e:
        print(f"Nothing was written: {e}.", file=sys.stderr)
        return 1
    his = sum(by == "them" for _, by, _, _ in lines)
    print(f"{len(lines)} messages: {his} of theirs, {len(lines) - his} of hers.")
    if a.log is not None:
        there, marked = marked_in(a.log, {key for key, *_ in lines})
        print(f"In the chat log: {there} of them, {marked} with the marker"
              + ("." if marked == len(lines) else ". Only where the marker stands do the words appear."))
    if not a.write:
        print("Nothing was written. Add --write to do it.")
        return 0
    kept, folder = Kept(a.to.expanduser()), a.to.expanduser()
    # The same lines are always the same call.
    call = "import-" + hashlib.sha256("\n".join(key for key, *_ in lines).encode()).hexdigest()[:32]
    if not kept.delete(a.person, call):
        print("What is there from last time can't be replaced.", file=sys.stderr)
        return 1
    for key, by, text, at in lines:
        kept.put(a.person, call, key, text, by, at=_when(at) or None)
    # Nothing of it is for a turn of hers.
    kept.done(a.person, [call])
    back = [{"id": key, "text": SAID} for key, *_ in lines]
    kept.fill(a.person, back)
    if [r["text"] for r in back] != [text for _, _, text, _ in lines]:
        kept.delete(a.person, call)
        print(f"It can't be read back from {folder}, so nothing was kept.", file=sys.stderr)
        return 1
    print(f"Written to {folder / a.person / (call + '.jsonl')} ({datetime.now():%H:%M}), and read back.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
