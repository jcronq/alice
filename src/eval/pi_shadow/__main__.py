"""``alice-shadow``: see :mod:`eval.pi_shadow`. Prints numbers, never talk."""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from dataclasses import replace
from typing import Any, Optional

from . import arms, batch, claude, condense, runner
from .compare import answer_of, latest, measure, report, rules_of, tally
from .events import Job, find, find_compaction, read_since
from .home import EVENT_LOG, Home, Setup, SetupError, prepare
from .policy import RULES
from .starts import PI_OWN, PI_PROMPT, SUMMARY


def messages(home: Home, since: float) -> str:
    """The owner's messages since then against pi's tries."""
    try:
        reader = Setup.load(home).reader()
        state = json.loads(home.state.read_text())
    except (OSError, ValueError):
        return "his messages: not known before the first start"
    read_since(EVENT_LOG, reader, since)
    waiting = reader.running()
    if runner.is_running(home):
        waiting |= {*state.get("waiting_ids", ()), state["current"]}
    return tally(reader.messages, latest(home.records()), waiting)


def status(home: Home) -> str:
    running = runner.is_running(home)
    if running and home.batch.exists():
        b = json.loads(home.batch.read_text())
        return f"a batch is running for {(time.time() - b['began']) / 60:.0f} min: turn {b['number']} of {b['of']}"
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
    lines.append(f"since the start, {messages(home, state['started'])}")
    versions = state["versions"]
    lines.append("  ".join(f"{k} {versions[k]}" for k in ("pi", "alice", "pi_model", "system_prompt")))
    lines.append(f"memory {runner.memory_gb():.0f} GB free; records in {home.turns}")
    return "\n".join(lines)


def replay(
    home: Home, turn_id: str, newest: Optional[int], variant: str, from_summary: bool = False, harness: str = "pi"
) -> int:
    """One past turn, now. Prints its numbers."""
    if runner.is_running(home):
        print("stop the shadow first: they would share the model and its files", file=sys.stderr)
        return 1
    setup = prepare(home)
    turn = find(EVENT_LOG, setup.reader(), turn_id)
    if turn is None:
        print("the event log has no such turn, or it was not a private one", file=sys.stderr)
        return 1
    if from_summary:
        turn, variant = replace(turn, start=SUMMARY), variant or "from-summary"
    if harness == claude.VARIANT:
        if from_summary:
            print("--from-summary is for pi only", file=sys.stderr)
            return 1
        claude.freeze(home, setup)
        # Part of a history is not the third arm of anything.
        variant = variant or (f"{harness}-newest" if newest else harness)
    record = _run(home, turn, newest=newest, variant=variant or "replay", harness=harness)
    if record is None:
        return 1
    _print(record)
    return 0


def replay_condensing(home: Home, turn_id: str, *, again: bool) -> int:
    """A past time Speaking condensed her session, then the owner's first turn
    after it from each of the three summaries."""
    if runner.is_running(home):
        print("stop the shadow first: they would share the model and its files", file=sys.stderr)
        return 1
    setup = prepare(home)
    job, turn = find_compaction(EVENT_LOG, setup.reader(), turn_id)
    if job is None:
        print("the event log has no such compaction", file=sys.stderr)
        return 1
    if again or not (home.condensed / job.turn_id / "record.json").is_file():
        if _run(home, job) is None:
            return 1
    print(condense.report(home, job.turn_id))
    if turn is None:
        print("he wrote nothing since then")
        return 0
    for start, variant in (("", "after-speaking"), (PI_PROMPT, ""), (PI_OWN, "")):
        record = _run(home, replace(turn, start=start), variant=variant)
        if record is None:
            return 1
        print(f"\nthe first turn, {record['variant']}: ", end="")
        _print(record)
    return 0


def _run(home: Home, job: Job, **options: Any) -> Optional[dict[str, Any]]:
    child = runner.launch(home, job, **options)
    try:
        child.wait()
    except KeyboardInterrupt:
        runner.stop_child(child)
        return None
    record = runner.last_record(home)
    if child.returncode or not record or record["turn_id"] != job.turn_id:
        print(f"it crashed; see {home.log}", file=sys.stderr)
        return None
    return record


def _print(record: dict[str, Any]) -> None:
    print(record["outcome"], record["error"])
    if answer := answer_of(record):
        shown = {k: v for k, v in record["history"].items() if k != "needed_from_cut"}
        print(json.dumps({**measure(record), "history": shown}, indent=1))
        for r in answer["requests"]:
            first = r["first"] - r["started"] if r["first"] else -1
            total = r["ended"] - r["started"] if r["ended"] else -1
            print(f"request: first token {first:.1f} s, all {total:.1f} s, {r['usage']} {r['stop']}")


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
    compare.add_argument("--rules", type=int, default=RULES, help="turns under this version of the test's rules")
    compare.add_argument("--json", action="store_true", help="one line per turn")
    again = sub.add_parser("replay", help="run one past turn")
    again.add_argument("turn_id")
    again.add_argument("--newest", type=int, help="with only about this many tokens of history")
    again.add_argument("--variant", help="name to keep it apart in compare")
    again.add_argument(
        "--from-summary", action="store_true",
        help="pi condenses the session first and answers from that: how much is imitation of Speaking?",
    )
    again.add_argument(
        "--harness", choices=("pi", claude.VARIANT), default="pi",
        help="claude-code: Claude Code as Speaking runs it, with pi's model",
    )
    many = sub.add_parser("batch", help="Claude Code with pi's model on all turns pi has had; goes on where it was stopped")
    many.add_argument("--last", type=int, help="only the last N of those that are left")
    many.add_argument(
        "--harness", choices=("pi", claude.VARIANT), default=claude.VARIANT,
        help="pi: pi once more, on its turns under older rules of the test",
    )
    many.add_argument("--list", action="store_true", help="only say how many are left")
    past = sub.add_parser("condense", help="run one past time Speaking condensed her session")
    past.add_argument("turn_id", help="compact-…, or last")
    past.add_argument("--again", action="store_true", help="also when its summaries are there already")
    shown = sub.add_parser("condensed", help="the summaries in numbers, and where to read them")
    shown.add_argument("turn_id", nargs="?")
    sub.add_parser("serve")
    args = parser.parse_args()

    home = Home()
    try:
        if args.command == "serve":
            return runner.serve(home)
        if args.command == "replay":
            return replay(home, args.turn_id, args.newest, args.variant, args.from_summary, args.harness)
        if args.command == "batch":
            if args.list:
                todo = batch.left(list(home.records()), args.harness)
                print(f"{len(todo)} turns in {len({r['session_id'] for r in todo})} sessions; "
                      f"pi took {sum(r['pi']['seconds'] for r in todo) / 60:.0f} min for them")
                return 0
            return batch.run(home, last=args.last, harness=args.harness)
        if args.command == "condense":
            return replay_condensing(home, args.turn_id, again=args.again)
        if args.command == "condensed":
            print(condense.report(home, args.turn_id))
        elif args.command == "start":
            print(runner.start(home))
        elif args.command == "stop":
            print(runner.stop(home))
        elif args.command == "status":
            print(status(home))
        else:
            records = [r for r in latest(home.records()) if r.get("variant", "") == args.variant]
            other = Counter(rules_of(r) for r in records if answer_of(r) and rules_of(r) != args.rules)
            records = [r for r in records if not answer_of(r) or rules_of(r) == args.rules]
            records = records[-args.last :] if args.last else records
            for rules, n in sorted(other.items()):
                print(f"left out: {n} turns under rules {rules} (--rules {rules}); these had rules {args.rules}", file=sys.stderr)
            if args.json:
                for r in records:
                    numbers = measure(r) if answer_of(r) else {}
                    print(json.dumps({"turn_id": r["turn_id"], "outcome": r["outcome"], **numbers}))
            else:
                live = [r["at"] for r in records if r["ran_at"] - r["at"] < 86400]
                if live and not args.variant:
                    print(f"since the first of these, {messages(home, min(live))}")
                print(report(records, variant=None))
                same = [r for r in home.records() if rules_of(r) == args.rules]
                if not args.variant and (three := arms.report(same)):
                    print(f"\n{three}\n  to read: {arms.write_side_by_side(home, same)}")
    except SetupError as exc:
        print(f"not started: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
