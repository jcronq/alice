#!/usr/bin/env python3
"""Track consecutive autopush ticks with unpushed commits; alert once when chronic.

Called by bin/alice-mind-autopush at the end of every tick with the number of
local commits still not on the upstream (`git rev-list --count @{u}..HEAD`
after the push attempt). State lives in inner/state/autopush-push-state.json:

    {"consecutive_ticks": N, "since": <iso>, "ahead": K, "alerted": bool}

When `ahead > 0` for >= ALERT_AFTER_TICKS consecutive ticks (~2h at the
15-min cadence) one surface is dropped in inner/surface/ — same style as the
frontmatter-quarantine chronic alert (#1082). A tick with ahead == 0 resets
the state, so the next backlog alerts afresh.

Stdlib only. Design:
cortex-memory/research/2026-12-22-autopush-push-failure-blind-spot.md
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
from pathlib import Path
from typing import Any, Optional

ALERT_AFTER_TICKS = 8
STATE_REL = "inner/state/autopush-push-state.json"
SURFACE_DIR_REL = "inner/surface"
FAILURE_LOG_REL = "inner/state/auto-commit-failures.jsonl"


def _now() -> str:
    return _dt.datetime.now().astimezone().isoformat(timespec="seconds")


def track(
    repo: Path, ahead: int, alert_after: int = ALERT_AFTER_TICKS
) -> tuple[dict[str, Any], Optional[Path]]:
    """Advance the backlog counter. Returns (state, surface path if newly alerted)."""
    state_path = repo / STATE_REL
    try:
        prev = json.loads(state_path.read_text(encoding="utf-8"))
        if not isinstance(prev, dict):
            prev = {}
    except (OSError, ValueError):
        prev = {}
    now = _now()
    if ahead <= 0:
        state: dict[str, Any] = {"consecutive_ticks": 0, "ahead": 0, "alerted": False}
    else:
        state = {
            "consecutive_ticks": int(prev.get("consecutive_ticks", 0)) + 1,
            "since": prev.get("since") or now,
            "last_seen_at": now,
            "ahead": ahead,
            "alerted": bool(prev.get("alerted", False)),
        }
    surface = None
    if ahead > 0 and state["consecutive_ticks"] >= alert_after and not state["alerted"]:
        state["alerted"] = True
        surface = write_surface(repo, state, alert_after)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, state_path)
    return state, surface


def write_surface(repo: Path, state: dict[str, Any], alert_after: int) -> Path:
    stamp = _dt.datetime.now().strftime("%Y-%m-%d-%H%M%S")
    path = repo / SURFACE_DIR_REL / f"{stamp}-autopush-push-backlog.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    context = (
        f"alice-mind has {state['ahead']} local commit(s) not on the remote for "
        f">= {alert_after} consecutive autopush ticks: git push keeps failing, "
        "so the vault backup is stalled."
    )
    path.write_text(
        "\n".join(
            [
                "---",
                "priority: action",
                f"context: {json.dumps(context)}",
                "reply_expected: false",
                "---",
                "",
                "Autopush push backlog — commits are piling up local-only.",
                "",
                f"- ahead: {state['ahead']} commit(s)",
                f"- since: {state.get('since')} ({state['consecutive_ticks']} ticks)",
                "",
                f"Push errors (`stage: push`): `{FAILURE_LOG_REL}`. "
                f"State: `{STATE_REL}`.",
                "",
            ]
        ),
        encoding="utf-8",
    )
    return path


def _cli(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--repo", required=True, type=Path)
    ap.add_argument("--ahead", required=True, type=int)
    ap.add_argument("--alert-after", type=int, default=ALERT_AFTER_TICKS)
    args = ap.parse_args(argv)
    _, surface = track(args.repo, args.ahead, args.alert_after)
    if surface is not None:
        print(f"auto-push: chronic push backlog surfaced at {surface}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
