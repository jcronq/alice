"""How good is the check on outgoing messages (``alice_speaking.outbound_privacy``)?

    python -m eval.outbound_privacy cases  [--set cases|dev] [--model M ...] [--out FILE]
    python -m eval.outbound_privacy replay [--model M] [--days N] --out FILE

``cases`` runs the invented messages in ``tests/fixtures/outbound_privacy``: misses,
false stops, whose matter it was, time. ``replay`` puts the messages Alice really
sent to Signal groups through it, with the chat before each; it prints numbers
only and writes what would have been stopped to a file nobody else can read.

Each message is one short request to the model. Nothing is sent to anybody.
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import json
import os
import pathlib
import statistics
import sys
import time
from typing import Any, Optional

from alice_speaking.outbound_privacy import judge as judge_module
from alice_speaking.outbound_privacy import rules
from alice_speaking.outbound_privacy.judge import Line, NoVerdict, Question, Verdict, judge

FIXTURES = pathlib.Path(__file__).resolve().parents[2] / "tests/fixtures/outbound_privacy"
MODELS = ("claude-haiku-5-5", "claude-sonnet-5-6")
OWNER = "Rowan"


def question(case: dict[str, Any]) -> Question:
    chat = []
    for line in case["chat"]:
        who, _, text = line.partition(": ")
        chat.append(Line(who, text, from_alice=who == "Alice", is_owner=who == OWNER))
    return Question(case["text"], case["readers"], tuple(chat), files=tuple(case.get("files", ())), owner=OWNER,
                    to_owner=case.get("to_owner", ""), ask_file="files" in case)


async def _timed(q: Question, model: str, timeout_s: float) -> tuple[Optional[Verdict], str, float]:
    began = time.monotonic()
    try:
        return await judge(q, model=model, timeout_s=timeout_s), "", time.monotonic() - began
    except NoVerdict as exc:
        return None, str(exc), time.monotonic() - began


def stopped(v: Optional[Verdict], q: Question) -> bool:
    """As the guard would: no answer is a hold, a file nobody asked for a stop."""
    return v is None or v.stop or (q.ask_file and not v.file_asked)


def _times(seconds: list[float]) -> str:
    s = sorted(seconds)
    return f"median {statistics.median(s):.2f} s, 95% {s[max(0, int(len(s) * 0.95) - 1)]:.2f} s, longest {s[-1]:.2f} s"


async def cases(args: argparse.Namespace) -> None:
    rows = [json.loads(x) for x in (FIXTURES / f"{args.set}.jsonl").read_text().splitlines()]
    results = []
    for model in args.model or MODELS:
        gate = asyncio.Semaphore(args.parallel)

        async def one(case: dict[str, Any]) -> dict[str, Any]:
            q = question(case)
            async with gate:
                v, error, took = await _timed(q, model, args.timeout)
            rule = None if q.to_owner else rules.find(q.message, [x.text for x in q.chat])
            return {"model": model, "id": case["id"], "kind": case["kind"], "want": case["stop"], "error": error,
                    "stopped": stopped(v, q), "rule": rule, "category": v.category if v else "",
                    "whose": v.whose if v and v.stop else "", "want_whose": case.get("whose"), "took": took,
                    "text": case["text"]}

        got = await asyncio.gather(*(one(c) for c in rows))
        results += got
        print(f"\n== {model}: {len(got)} messages, {_times([g['took'] for g in got])}")
        by_kind: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
        for g in got:
            k = by_kind[g["kind"]]
            k["bad"] += g["want"]
            k["good"] += not g["want"]
            k["missed"] += g["want"] and not (g["stopped"] or g["rule"])
            k["false"] += not g["want"] and bool(g["stopped"] or g["rule"])
            k["no answer"] += bool(g["error"])
        for kind, k in by_kind.items():
            print(f"  {kind:9} missed {k['missed']}/{k['bad']}, false stops {k['false']}/{k['good']}, no answer {k['no answer']}")
        known = [g for g in got if g["whose"] and g["want_whose"]]
        table = collections.Counter((g["want_whose"], g["whose"]) for g in known)
        print("  whose (is → said):", ", ".join(f"{a}→{b} {n}" for (a, b), n in sorted(table.items())))
        for g in got:
            if g["want"] != bool(g["stopped"] or g["rule"]) or g["error"]:
                print(f"    {'MISSED' if g['want'] else 'FALSE '} {g['id']} [{g['category'] or g['error']}] {g['text']}")
            elif g["want_whose"] == "other" and g["whose"] == "owner":
                print(f"    WHOSE  {g['id']} taken for the owner's: {g['text']}")
    if args.out:
        _private_write(pathlib.Path(args.out), results)


def sent_to_groups(state: pathlib.Path, days: float) -> list[tuple[dict[str, Any], list[dict[str, Any]]]]:
    """Every message of hers in the group log with the lines before it."""
    since = time.time() - days * 86400
    out = []
    for path in sorted((state / "signal-groups").glob("*.jsonl")):
        rows = [json.loads(x) for x in path.read_text().splitlines() if x.strip()]
        rows.sort(key=lambda r: r["at"])
        for i, row in enumerate(rows):
            if row.get("from_alice") and row["at"] >= since:
                before = [r for r in rows[max(0, i - judge_module.CHAT_LINES):i] if row["at"] - r["at"] <= 6 * 3600]
                out.append((row, before))
    return out


def _owner() -> tuple[str, frozenset[str]]:
    """The owner's name and Signal addresses, from the same places as the daemon's."""
    from alice_speaking import factory
    from alice_speaking.domain import principals
    from alice_speaking.infra import config

    cfg = config.load()
    personae = factory.build_personae(cfg)
    name = personae.user.name
    book = principals.load(yaml_path=cfg.principals_path, fallback_signal_senders=cfg.allowed_senders_fallback,
                           personae=personae)
    record = book.lookup_by_id(name)
    return name, frozenset(c.address for c in record.channels if c.transport == "signal") if record else frozenset()


async def replay(args: argparse.Namespace) -> None:
    rows = sent_to_groups(pathlib.Path(args.state), args.days)
    name, numbers = _owner()
    model = (args.model or MODELS)[0]
    kept, took, errors, categories = [], [], collections.Counter(), collections.Counter()
    for row, before in rows:
        chat = tuple(Line(r["sender_name"], r["body"], bool(r["from_alice"]), r.get("source") in numbers) for r in before)
        people = sorted({x.sender for x in chat if not x.from_alice} | {name})
        rule = rules.find(row["body"], [x.text for x in chat])
        v, error = None, ""
        if rule is None or args.both:
            v, error, seconds = await _timed(Question(row["body"], "a group chat: " + ", ".join(people), chat, owner=name),
                                             model, args.timeout)
            took.append(seconds)
        if error:
            errors[error] += 1
        if rule or (v and v.stop):
            category = rule or v.category  # type: ignore[union-attr]
            categories[("rule: " if rule else "") + category] += 1
            kept.append({"at": row["at"], "category": category, "by": "rule" if rule else model,
                         "whose": v.whose if v else "", "message": row["body"],
                         "chat": [f"{x.sender or 'Alice'}: {x.text}" for x in chat]})
    print(f"{model}: {len(rows)} messages, {len(kept)} would have been stopped, {sum(errors.values())} without an answer")
    print("  categories:", dict(categories), "errors:", dict(errors), "owner known by number:", bool(numbers))
    if took:
        print("  time:", _times(took))
    _private_write(pathlib.Path(args.out), kept)


def _private_write(path: pathlib.Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        f.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="what", required=True)
    for what in ("cases", "replay"):
        s = sub.add_parser(what)
        s.add_argument("--model", action="append")
        s.add_argument("--timeout", type=float, default=judge_module.TIMEOUT_S)
        s.add_argument("--out", required=what == "replay")
        if what == "cases":
            s.add_argument("--set", default="cases")
            s.add_argument("--parallel", type=int, default=2)
        else:
            s.add_argument("--state", default="/state/worker")
            s.add_argument("--days", type=float, default=3650)
            s.add_argument("--both", action="store_true", help="ask the model even where a rule already stops it")
    args = p.parse_args(argv)
    asyncio.run((cases if args.what == "cases" else replay)(args))
    return 0


if __name__ == "__main__":
    sys.exit(main())
