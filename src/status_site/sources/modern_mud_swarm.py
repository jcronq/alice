"""Modern MUD swarm — tonight's swarm-run dashboard.

Renders a snapshot of ongoing jcronq/modern-mud swarm activity:
merged-tonight count, open PRs with CI roll-up, issues closed by
issue-ops (dupe/stale closures without a corresponding PR merge),
open-issue count + delta vs the pre-swarm baseline, and an optional
workers roster.

The body is written on a cron cadence by
``/home/cronqj/bin/modern-mud-swarm-tracker.sh`` into
``$STATUS_DIR/modern-mud-swarm.md`` — the status-site process never
calls ``gh`` itself, same deterministic read-only pattern as
``known_issues``. We append the staleness footer here so the frontend
``.stale`` hinting works when the cron stops firing.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from status_site.sources.common import staleness_footer

SOURCE_NAME = "modern-mud-swarm"


def render(data_path: Path, *, now: datetime | None = None) -> str:
    """Return the panel body (no heading, no markers).

    Missing / empty file → one-line placeholder plus the footer so
    staleness still reports truthfully on first page load before the
    tracker has fired.
    """
    try:
        body = data_path.read_text(errors="replace").strip()
    except OSError:
        body = ""
    if not body:
        body = "*(tracker has not populated yet — awaiting first poll)*"
    return body + "\n\n" + staleness_footer(SOURCE_NAME, now=now)
