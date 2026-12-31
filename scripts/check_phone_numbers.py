#!/usr/bin/env python3
"""Fail when a tracked text file contains a phone number that could be real.

This repo is public. Fixtures, docs and examples use numbers that can never
be assigned: exchange-555 lines ``0100``-``0199`` (e.g. ``+1 555 555 0100``),
or anything in the unassigned area codes 555 and 999. Real numbers belong in
private config (``principals.yaml``, ``alice.env``).

    python3 scripts/check_phone_numbers.py              # every tracked file
    python3 scripts/check_phone_numbers.py --staged     # the git index
    python3 scripts/check_phone_numbers.py FILE [...]

Output masks the number, so CI logs don't repeat it.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

# NANP: optional +1, area code and exchange both start 2-9, any of the usual
# separators or none.
_NANP = re.compile(
    r"(?<![\w.])(?:\+?1[-. ]?)?\(?([2-9]\d{2})\)?[-. ]?([2-9]\d{2})[-. ]?(\d{4})(?!\w)"
)
# E.164 outside North America.
_INTL = re.compile(r"(?<![\w.])\+(?!1)\d{8,15}(?!\w)")

_UNASSIGNED_AREA_CODES = {"555", "999"}
#: Digit strings that are public or aren't phone numbers.
_ALLOWED = {
    "8007997233",  # National Domestic Violence Hotline
    "8004224453",  # Childhelp National Child Abuse Hotline
    "2147483647",  # 2**31 - 1
}
_SKIP_NAMES = {"uv.lock", "package-lock.json"}
_SKIP_SUFFIXES = {".svg"}


def find_numbers(text: str) -> list[tuple[int, str]]:
    """``(line number, masked number)`` for each possibly real number."""
    hits: list[tuple[int, str]] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        for m in _NANP.finditer(line):
            area, exchange, last = m.groups()
            if area in _UNASSIGNED_AREA_CODES or area + exchange + last in _ALLOWED:
                continue
            if exchange == "555" and last.startswith("01"):
                continue
            hits.append((lineno, f"{area}-***-****"))
        for m in _INTL.finditer(line):
            hits.append((lineno, m.group(0)[:3] + "*" * 6))
    return hits


def _git(root: Path, *args: str) -> bytes:
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True
    ).stdout


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    root = Path(__file__).resolve().parent.parent
    staged = "--staged" in args
    paths = [a for a in args if a != "--staged"]
    if staged:
        out = _git(root, "diff", "--cached", "--name-only", "-z", "--diff-filter=ACMR")
        paths = [p for p in out.decode().split("\0") if p]
    elif not paths:
        paths = [p for p in _git(root, "ls-files", "-z").decode().split("\0") if p]

    bad = 0
    for name in paths:
        path = Path(name)
        if path.name in _SKIP_NAMES or path.suffix in _SKIP_SUFFIXES:
            continue
        try:
            raw = _git(root, "show", f":{name}") if staged else (root / path).read_bytes()
            text = raw.decode("utf-8")
        except (OSError, UnicodeDecodeError, subprocess.CalledProcessError):
            continue  # deleted, submodule or binary
        for lineno, masked in find_numbers(text):
            bad += 1
            print(f"{name}:{lineno}: possible real phone number {masked}", file=sys.stderr)
    if bad:
        print(
            "Use a fictional number (+1 555 555 0100 to 0199), or read the real "
            "one from private config.",
            file=sys.stderr,
        )
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
