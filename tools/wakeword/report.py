"""The numbers of a model, as Markdown.

    python report.py --scores SCORES --cutoff 0.9 --window 5 [--check check.json]"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import measure  # noqa: E402
import words  # noqa: E402

GROUPS = {"readers": "real people, reading", "kids": "real children of 6 and 7", "pocket": "Pocket TTS, never trained on",
          "supertonic": "Supertonic, never trained on", "piper": "Piper, voices kept back", "kokoro": "Kokoro, voices kept back"}  # fmt: skip


def share(k, n):
    lo, hi = measure.wilson(int(k), int(n))
    return f"{k / n:.1%} ({lo:.0%}–{hi:.0%})" if n else "–"


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--scores", type=Path, required=True)
    p.add_argument("--cutoff", type=float, required=True)
    p.add_argument("--window", type=int, required=True)
    p.add_argument("--check", type=Path)
    a = p.parse_args()
    s = measure.Scores(a.scores)
    ck = json.loads(a.check.read_text()) if a.check else None
    pk = s.peaks(a.window)
    o = measure.over(pk, a.cutoff)
    print(f"Threshold {a.cutoff}, window {a.window}.\n\n### Missed\n")
    print("| who | voices | sentences | " + " | ".join(measure.CONDITIONS) + " |\n|---|---|---|" + "---|" * len(measure.CONDITIONS))
    for g, title in GROUPS.items():
        sel = measure.select(s, true=True, group=g)
        if sel.any():
            r = []
            for c in measure.CONDITIONS:
                t = sel & measure.select(s, cond=c)
                r.append(share((~o[t]).sum(), t.sum()) if t.any() else "–")
            print(f"| {title} | {len({m['voice'] for m, k in zip(s.meta, sel, strict=True) if k})} | {t.sum()} | " + " | ".join(r) + " |")
    rd = measure.select(s, true=True, group="readers", cond="near")
    by: dict = {}
    for m, w, k in zip(s.meta, o, rd, strict=True):
        if k:
            by.setdefault(m["voice"], []).append(w)
    if by:
        v = sorted((np.mean(x), len(x)) for x in by.values())
        print(f"\nReaders one by one, near: {sum(x[0] == 1 for x in v)} of {len(v)} never missed; the worst: "
              + ", ".join(f"{x:.0%} of {n}" for x, n in v[:5]) + f"; mean over readers {np.mean([x[0] for x in v]):.1%} heard.")  # fmt: skip
    for k in ("alone", "to", "about"):
        t = measure.select(s, true=True, kind=k, cond="near")
        if t.any():
            print(f"\nSynthetic, near, {k}: woke {share(o[t].sum(), t.sum())}")
    print("\n### False alarms\n\n| recording | hours | wakes | name really said | false alarms per hour (95 %) | after the second look |\n|---|---|---|---|---|---|")
    sums = {"people talking (ami, dipco01, sbcsae)": measure.CONVERSATION, "everything": tuple(s.streams)}
    for n, names in [(n, (n,)) for n in s.streams] + list(sums.items()):
        k, h = s.rate(names, a.cutoff, a.window)
        al = [x for x in ck["alarms"] if x["stream"] in names] if ck else []
        said = sum(x["said"] for x in al)
        lo, hi = measure.poisson(k - said)
        print(f"| {n} | {h:.1f} | {k} | {said if ck else '?'} | {(k - said) / h:.2f} ({lo / h:.2f}–{hi / h:.2f}) | {sum(x['passes'] and not x['said'] for x in al) if ck else '?'} |")
    print("\n### Similar words (synthetic, near, on their own / in a sentence)\n")
    for w in words.REPORTED:
        r = []
        for k in ("sim_alone", "sim_sentence"):
            t = measure.select(s, true=False, kind=k, word=w)
            r.append(f"{o[t].sum()} of {t.sum()}")
        print(f"- {w}: {' / '.join(r)}")
    t = measure.select(s, true=False)
    for g in GROUPS:
        u = t & measure.select(s, group=g)
        if u.any():
            print(f"- all sentences without the name, {GROUPS[g]}: {share(o[u].sum(), u.sum())} woke")
    print("\n### Curve (missed near / far / quiet near / quiet far; false alarms per hour with people talking, and in everything)\n")
    print("| threshold | near | far | near_quiet | far_quiet | real readers, near | real readers, far | talk /h | all /h |\n|---|---|---|---|---|---|---|---|---|")
    for c in measure.CUTOFFS:
        q = measure.over(pk, c)
        m = [1 - q[measure.select(s, true=True, cond=k)].mean() for k in measure.PLAIN]
        m += [1 - q[measure.select(s, true=True, cond=k, group="readers")].mean() for k in ("near", "far")]
        f = [np.divide(*s.rate(n, c, a.window)) for n in sums.values()]
        print(f"| {c} | " + " | ".join(f"{v:.1%}" for v in m) + " | " + " | ".join(f"{v:.2f}" for v in f) + " |")


if __name__ == "__main__":
    main()
