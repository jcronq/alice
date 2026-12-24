"""Run the same tasks on Claude and on a ChatGPT plan and compare.

    python -m tests.harness_compare --out results.json \\
        --run claude=claude-code/claude-opus-5-5 \\
        --run chatgpt=pi/openai/gpt-6.2-sol [--repeat 3] [--only memory]

Run it in a fresh container of the Alice image, signed in to both, with
nothing else mounted: the models get a shell. It refuses to start where a
real Alice lives. Costs about 40 turns per side per repeat.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import pathlib
import shutil
import statistics
import sys
import tempfile
import time
import traceback

import pytest

from tests.conftest import make_cfg
from tests.harness_compare.tasks import TASKS, Task
from tests.house import House

SCAFFOLD = pathlib.Path(__file__).resolve().parents[2] / "templates" / "mind-scaffold"
LIVE_SIGNS = ("/home/alice/alice-mind/cortex-memory", "/state/worker/speaking.log")


def model_config(spec: str) -> dict:
    harness, _, model = spec.partition("/")
    if harness == "pi":
        return {"harness": "pi-mono", "backend": "pi", "model": model}
    if harness == "claude-code":
        return {"harness": "claude-code", "backend": "subscription", "model": model}
    raise SystemExit(f"unknown harness in {spec!r}: use claude-code/<model> or pi/<provider>/<model>")


def run_one(task: Task, speaking: dict) -> dict:
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="alice-compare-"))
    patch = pytest.MonkeyPatch()
    started = time.monotonic()
    house = None
    checks: dict[str, bool] = {}
    error = None
    try:
        patch.setenv("STATUS_DIR", str(tmp / "status"))
        patch.setenv("ALICE_PI_SESSION_DIR", str(tmp / "sessions"))
        patch.setenv("ALICE_PI_MCP_CONFIG", str(tmp / "none.json"))
        cfg = make_cfg(tmp)
        shutil.copytree(SCAFFOLD, cfg.mind_dir, dirs_exist_ok=True)
        house = House(cfg, patch, tmp, speaking)
        checks = asyncio.run(task.run(house))
        # The daemon apologises on a silent model's behalf. That's no answer.
        if house.events("fallback_reply_sent"):
            checks["replied herself"] = False
    except Exception as exc:  # noqa: BLE001 — a crash is a result
        error = f"{type(exc).__name__}: {exc}"
        traceback.print_exc()
    finally:
        patch.undo()
    usage = {"input": 0, "cached": 0, "output": 0}
    if house is not None and cfg.event_log_path.exists():
        for row in house.events("result"):
            u = row.get("usage") or {}
            usage["input"] += (u.get("input_tokens") or 0) + (u.get("cache_creation_input_tokens") or 0)
            usage["cached"] += u.get("cache_read_input_tokens") or 0
            usage["output"] += u.get("output_tokens") or 0
    result = {
        "task": task.name, "kind": task.kind, "checks": checks, "error": error,
        "passed": bool(checks) and all(checks.values()) and not error,
        "seconds": round(time.monotonic() - started, 1), "usage": usage,
        "sent": house.signal.sent if house else [],
    }
    shutil.rmtree(tmp, ignore_errors=True)
    return result


def table(results: dict[str, list[dict]]) -> str:
    names = list(results)
    lines = ["| Task | " + " | ".join(names) + " |", "|---|" + "---|" * len(names)]
    for task in TASKS:
        cells = []
        for name in names:
            rows = [r for r in results[name] if r["task"] == task.name]
            if not rows:
                cells.append("")
                continue
            failed = sorted({c for r in rows for c, ok in r["checks"].items() if not ok})
            crashed = [r["error"] for r in rows if r["error"]]
            text = f"{sum(r['passed'] for r in rows)}/{len(rows)}"
            why = failed or crashed[:1]
            cells.append(text + (f" ({'; '.join(why)})" if why else ""))
        if any(cells):
            lines.append(f"| {task.name} | " + " | ".join(cells) + " |")
    total = ["**Total**"]
    speed = ["Median seconds"]
    tokens = ["Tokens in / cached / out"]
    for name in names:
        rows = results[name]
        total.append(f"{sum(r['passed'] for r in rows)}/{len(rows)}")
        speed.append(str(statistics.median(r["seconds"] for r in rows)) if rows else "")
        tokens.append(" / ".join(str(sum(r["usage"][k] for r in rows)) for k in ("input", "cached", "output")))
    return "\n".join(lines + ["| " + " | ".join(row) + " |" for row in (total, speed, tokens)])


def main() -> int:
    ap = argparse.ArgumentParser(prog="python -m tests.harness_compare")
    ap.add_argument("--run", action="append", required=True, metavar="NAME=HARNESS/MODEL")
    ap.add_argument("--out", type=pathlib.Path, required=True)
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--only", help="a task name or kind")
    args = ap.parse_args()
    live = [p for p in LIVE_SIGNS if os.path.exists(p)]
    if live:
        print(f"A real Alice lives here ({live[0]}). Use a fresh container.", file=sys.stderr)
        return 2
    results: dict[str, list[dict]] = {}
    for run in args.run:
        name, _, spec = run.partition("=")
        speaking = model_config(spec)
        results[name] = []
        for task in TASKS:
            if args.only and args.only not in (task.name, task.kind):
                continue
            for _ in range(args.repeat):
                row = run_one(task, speaking)
                results[name].append(row)
                print(name, task.name, "pass" if row["passed"] else "FAIL", flush=True)
                args.out.write_text(json.dumps(results, indent=2))
    print("\n" + table(results))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
