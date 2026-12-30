#!/usr/bin/env python3
"""Autopush step for alice-mind: no new vault note is dated in the future.

Runs from ``bin/alice-mind-autopush`` after the frontmatter repair pass and
before ``git commit``. In the evening (from 19:00 EST / 20:00 EDT) it is
already tomorrow in UTC, and the agents that write notes keep copying the UTC
date from file names into ``created:``. A prompt rule did not stop it, so the
date is corrected here.

* Only markdown files of the vault (``cortex-memory/`` and ``cortex-memory-research/``) that are new in this commit.
  ``created`` never changes on a note that is already committed, also not when
  the note is renamed.
* A ``created:`` date later than today's local date becomes today's. Only the
  ten characters of the date change. Anything unclear is left alone.
* Each correction goes to stderr and to the frontmatter repair log.
* A note whose ``.<name>.lock`` a worker holds right now is held back until
  the next cycle: once committed, its date could no longer be corrected.

"Local" is the system time zone (``TZ`` in the container, set from
``ALICE_TZ``), the same clock as the autopush commit messages.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import re
import sys
from pathlib import Path
from typing import Any, Optional

import yaml

from _autopush_frontmatter_repair import (
    MD_SUFFIXES,
    REPAIR_LOG_REL,
    _append_jsonl,
    _atomic_write,
    _git,
    _git_paths,
    _try_vault_lock,
    split_frontmatter,
)

#: As in ``src/indexer/folders.py``.
VAULT_DIRS = ("cortex-memory", "cortex-memory-research")

# `created: 2026-12-25`, optionally quoted, optionally followed by a time/zone.
_CREATED_RE = re.compile(
    r"""^(created[ \t]*:[ \t]+["']?)(\d{4}-\d{2}-\d{2})(?=["'\sT]|$)(.*)$""", re.DOTALL
)
_TIME_WITH_OFFSET_RE = re.compile(
    r"[T \t]+(\d{2}:\d{2}(?::\d{2})?)(?:\.\d+)?[ \t]*(Z|UTC|[+-]\d{2}:\d{2})"
)


def _is_ahead(date: str, rest: str, today: _dt.date) -> bool:
    """True if ``date`` (followed by ``rest`` on its line) is after ``today``."""
    if _dt.date.fromisoformat(date) <= today:
        return False
    m = _TIME_WITH_OFFSET_RE.match(rest)
    if m:
        # An explicit offset names an exact moment: 01:30Z tomorrow is this
        # evening here, and correct as it stands.
        offset = "+00:00" if m.group(2) in ("Z", "UTC") else m.group(2)
        moment = _dt.datetime.fromisoformat(f"{date}T{m.group(1)}{offset}")
        return moment.astimezone().date() > today
    return True


def _created(fm: list[str]) -> Optional[str]:
    """The date part of ``created`` as YAML reads it, or None."""
    try:
        doc = yaml.safe_load("".join(fm))
    except (yaml.YAMLError, ValueError):  # ValueError: e.g. 2026-13-40
        return None
    return str(doc.get("created"))[:10] if isinstance(doc, dict) else None


def correct_text(text: str, today: _dt.date) -> Optional[tuple[str, str, str]]:
    """Return ``(new_text, old_line, new_line)``, or None to leave it alone."""
    split = split_frontmatter(text)
    if split is None or not split[2]:
        return None
    head, fm, tail = split
    hits = [i for i, line in enumerate(fm) if re.match(r"created[ \t]*:", line)]
    if len(hits) != 1:
        return None
    m = _CREATED_RE.match(fm[hits[0]])
    if m is None or _created(fm) != m.group(2):
        return None
    if not _is_ahead(m.group(2), m.group(3), today):
        return None
    new_line = m.group(1) + today.isoformat() + m.group(3)
    new_fm = [*fm[: hits[0]], new_line, *fm[hits[0] + 1 :]]
    if _created(new_fm) != today.isoformat():
        return None
    return "".join([*head, *new_fm, *tail]), fm[hits[0]].rstrip(), new_line.rstrip()


def new_vault_notes(repo: Path) -> list[str]:
    """Staged notes that HEAD does not have. ``-M``: a rename is not new."""
    out = _git(
        repo,
        *("diff", "--cached", "--name-only", "-z", "-M", "--diff-filter=A"),
        *("--", *VAULT_DIRS),
    )
    return [p for p in out.decode().split("\0") if p.lower().endswith(MD_SUFFIXES)]


def process_file(repo: Path, rel: str, now: _dt.datetime) -> Optional[dict[str, Any]]:
    """Correct and re-stage one note. Returns the log record, None if it is fine."""
    path = repo / rel
    if path.is_symlink():
        return None
    record = {"ts": now.isoformat(timespec="seconds"), "file": rel, "field": "created"}
    with _try_vault_lock(path) as got:
        # Bytes, not read_text(): that would turn CRLF line ends into LF.
        text = path.read_bytes().decode("utf-8")
        result = correct_text(text, now.date())
        if result is None:
            return None
        new_text, before, after = result
        record |= {"rule": "created-date-ahead", "before": before, "after": after}
        if not got:
            _git_paths(repo, ["reset", "-q", "HEAD"], [rel])
            return {**record, "action": "deferred", "error": "vault lock held"}
        _atomic_write(path, new_text)
        try:
            _git_paths(repo, ["add"], [rel])
        except Exception:
            # The old date is what gets committed now, and a committed date
            # stays: don't leave a different one in the working tree.
            _atomic_write(path, text)
            raise
    return {**record, "action": "repaired"}


def run(repo: Path, now: Optional[_dt.datetime] = None) -> int:
    now = (now or _dt.datetime.now()).astimezone()
    records = []
    for rel in new_vault_notes(repo):
        try:
            record = process_file(repo, rel, now)
        except Exception as exc:  # noqa: BLE001 — one odd note must not stop the rest
            print(
                f"auto-push: created-date check skipped {rel}: {exc}", file=sys.stderr
            )
            continue
        if record:
            records.append(record)
            print(
                f"auto-push: {record['action']} {rel} [created] date ahead of local "
                f"day: {record['before']!r} -> {record['after']!r}",
                file=sys.stderr,
            )
    _append_jsonl(repo / REPAIR_LOG_REL, records)
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--repo", type=Path, required=True)
    raise SystemExit(run(ap.parse_args().repo.resolve()))
