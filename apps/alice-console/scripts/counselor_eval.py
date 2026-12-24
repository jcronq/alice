#!/usr/bin/env python3
"""Score the counselor speak/hold decider (backend/counselor.py) against the
labeled windows in tests/fixtures/counselor_eval.json.

    # heuristic only (no model; what happens when the proxy is down):
    python3 apps/alice-console/scripts/counselor_eval.py --heuristic
    # the real local fast model via alice-llm-proxy — ONE sequential pass:
    ALICE_CONSOLE_LLM_PROXY_URL=http://10.20.30.177:4100 \\
    ALICE_CONSOLE_LITELLM_MASTER_KEY=… python3 apps/alice-console/scripts/counselor_eval.py

"speak" = any action but hold. A false intervention (speak on a hold case)
is the costly error; the decider is tuned for speak-precision (= hold
recall) first. Prints a label-vs-decision table + precision / recall.
Small and sequential by design: never concurrent, never repeated.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "apps" / "alice-console"))
FIXTURE = ROOT / "tests" / "fixtures" / "counselor_eval.json"

from backend import counselor, local_llm  # noqa: E402

# Fictional partners: must match "partners" in the fixture.
_WHO = {"J": "Jordan", "K": "Kim", "O": "(overlapping)"}


def load(path: Path = FIXTURE) -> tuple[list[str], list[dict]]:
    d = json.loads(path.read_text())
    return d["partners"], d["cases"]


def expand(raw_lines: list) -> list[dict]:
    out = []
    for s in raw_lines:
        af = None
        if isinstance(s, dict):
            s, af = s["l"], s.get("af")
        fresh = not s.startswith("~")
        s = s.lstrip("~")
        who, _, text = s.partition(": ")
        loud = text.endswith(" [loud]")
        text = text.removesuffix(" [loud]")
        out.append({"speaker": _WHO.get(who, who), "text": text, "loud": loud, "fresh": fresh,
                    "affect": af})
    return counselor.clean_lines(out)


# Deterministic jitter around a speaker's usual values: their earlier
# utterances in the session (what the per-speaker baseline is built from).
_JITTER = (-1.0, 0.6, -0.3, 0.9, -0.7, 0.2, 0.5, -0.4)
_SCALE = {"rms_db": 1.0, "f0": 3.0, "f0_range": 0.4, "rate": 0.2, "words": 2.0,
          "a": 0.03, "v": 0.03, "d": 0.03}


def history(baseline: dict | None) -> list[dict]:
    out = []
    for who, b in (baseline or {}).items():
        for j in _JITTER:
            out.append({"speaker": who, "affect": {k: round(v + j * _SCALE.get(k, 0), 3)
                                                    for k, v in b.items()}})
    return out


async def run_case(case: dict, partners: list[str], *, use_model: bool) -> dict:
    lines = expand(case["lines"])
    t0 = time.monotonic()
    r = await counselor.decide(
        lines, partners=partners, fresh_from=counselor.first_fresh(lines),
        since_last_s=case.get("since_last_s"), interventions=case.get("interventions", 0),
        quiet_s=case.get("quiet_s", 0.0), use_model=use_model,
        history=history(case.get("baseline")), session=case.get("session"))
    r["ms"] = round((time.monotonic() - t0) * 1000)
    return r


def score(rows: list[tuple[dict, dict]]) -> dict:
    tp = fp = fn = tn = exact = ok = 0
    for case, r in rows:
        want_speak = case["label"] != "hold"
        got_speak = r["action"] != "hold"
        tp += want_speak and got_speak
        fp += (not want_speak) and got_speak
        fn += want_speak and not got_speak
        tn += (not want_speak) and not got_speak
        exact += r["action"] == case["label"]
        ok += r["action"] == case["label"] or r["action"] in case.get("accept", [])
    div = lambda a, b: round(a / b, 3) if b else None  # noqa: E731
    return {
        "n": len(rows), "tp": tp, "fp": fp, "fn": fn, "tn": tn,
        "speak_precision": div(tp, tp + fp), "speak_recall": div(tp, tp + fn),
        "hold_precision": div(tn, tn + fn), "hold_recall": div(tn, tn + fp),
        "action_exact": div(exact, len(rows)), "action_ok": div(ok, len(rows)),
    }


async def main_async(args) -> int:
    partners, cases = load()
    use_model = not args.heuristic
    if use_model:
        local_llm.configure(os.environ.get("ALICE_CONSOLE_LLM_PROXY_URL", ""),
                            os.environ.get("ALICE_CONSOLE_LITELLM_MASTER_KEY", ""))
    rows = []
    for c in cases:                      # strictly sequential: one call at a time
        rows.append((c, await run_case(c, partners, use_model=use_model)))
    print(f"| case | label | decision | via | ok | why |")
    print("|---|---|---|---|---|---|")
    for c, r in rows:
        good = r["action"] == c["label"] or r["action"] in c.get("accept", [])
        print(f"| {c['id']} | {c['label']} | {r['action']} | {r['via']} | "
              f"{'✓' if good else '✗'} | {r['reason'][:60]} |"
              + (f" voice: {r['affect'][:70]}" if r.get("affect") else ""))
    s = score(rows)
    print()
    print(json.dumps(s, indent=1))
    if args.json:
        Path(args.json).write_text(json.dumps(
            {"score": s, "rows": [{"id": c["id"], "label": c["label"], "action": r["action"],
                                   "via": r["via"], "reason": r["reason"], "ms": r["ms"],
                                   "affect": r.get("affect", "")}
                                  for c, r in rows]}, indent=1))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--heuristic", action="store_true", help="no model (proxy-down behaviour)")
    ap.add_argument("--json", help="also write results here")
    return asyncio.run(main_async(ap.parse_args()))


if __name__ == "__main__":
    sys.exit(main())
