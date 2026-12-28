"""``alice-shadow``: see :mod:`eval.pi_shadow`. Prints numbers, never talk."""

from __future__ import annotations

import argparse
import json
import sys
import time

from . import runner
from .compare import measure, report
from .events import find
from .home import EVENT_LOG, Home, SetupError, prepare


def status(home: Home) -> str:
    running = runner.is_running(home)
    try:
        state = json.loads(home.state.read_text())
    except (OSError, ValueError):
        return "running" if running else "never started"
    if running:
        lines = [f"running for {(time.time() - state['started']) / 3600:.1f} h, pid {state['pid']}"]
    elif state["running"]:
        lines = ["not running: it was killed or the container restarted"]
    else:
        lines = [f"not running: {state['stop_reason']}"]
    if running and state["current"]:
        lines.append(f"busy with {state['current']} for {time.time() - state['current_since']:.0f} s")
    counts = "  ".join(f"{k} {v}" for k, v in state["counts"].items()) or "none yet"
    lines.append(f"turns since the start: {counts}; waiting: {state['waiting']}")
    versions = state["versions"]
    lines.append("  ".join(f"{k} {versions[k]}" for k in ("pi", "alice", "pi_model", "system_prompt")))
    lines.append(f"memory {runner.memory_gb():.0f} GB free; records in {home.turns}")
    return "\n".join(lines)


def replay(home: Home, turn_id: str, newest: int | None, variant: str) -> int:
    """One past turn, now. Prints its numbers."""
    if runner.is_running(home):
        print("stop the shadow first: they would share the model and its files", file=sys.stderr)
        return 1
    setup = prepare(home)
    turn = find(EVENT_LOG, setup.reader(), turn_id)
    if turn is None:
        print("the event log has no such turn, or it was not a private one", file=sys.stderr)
        return 1
    child = runner.launch(home, turn, newest=newest, variant=variant)
    try:
        child.wait()
    except KeyboardInterrupt:
        runner.stop_child(child)
        return 1
    record = runner.last_record(home)
    if child.returncode or not record or record["turn_id"] != turn_id:
        print(f"it crashed; see {home.log}", file=sys.stderr)
        return 1
    print(record["outcome"], record["error"])
    if "pi" in record:
        shown = {k: v for k, v in record["history"].items() if k != "needed_from_cut"}
        print(json.dumps({**measure(record), "history": shown}, indent=1))
        for r in record["pi"]["requests"]:
            first = r["first"] - r["started"] if r["first"] else -1
            total = r["ended"] - r["started"] if r["ended"] else -1
            print(f"request: first token {first:.1f} s, all {total:.1f} s, {r['usage']} {r['stop']}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="alice-shadow", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name, text in (
        ("start", "follow the daemon from now on"),
        ("stop", "also ends a turn that is running"),
        ("status", "is it running, and if not, why"),
    ):
        sub.add_parser(name, help=text)
    compare = sub.add_parser("compare", help="pi and Speaking in numbers")
    compare.add_argument("--last", type=int, help="only the last N turns")
    compare.add_argument("--variant", default="", help="those of a replay, by its name")
    compare.add_argument("--json", action="store_true", help="one line per turn")
    again = sub.add_parser("replay", help="run one past turn")
    again.add_argument("turn_id")
    again.add_argument("--newest", type=int, help="with only about this many tokens of history")
    again.add_argument("--variant", default="replay", help="name to keep it apart in compare")
    sub.add_parser("serve")
    args = parser.parse_args()

    home = Home()
    try:
        if args.command == "serve":
            return runner.serve(home)
        if args.command == "replay":
            return replay(home, args.turn_id, args.newest, args.variant)
        if args.command == "start":
            print(runner.start(home))
        elif args.command == "stop":
            print(runner.stop(home))
        elif args.command == "status":
            print(status(home))
        else:
            records = [r for r in home.records() if r.get("variant", "") == args.variant]
            records = records[-args.last :] if args.last else records
            if args.json:
                for r in records:
                    numbers = measure(r) if "pi" in r else {}
                    print(json.dumps({"turn_id": r["turn_id"], "outcome": r["outcome"], **numbers}))
            else:
                print(report(records, variant=None))
    except SetupError as exc:
        print(f"not started: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
