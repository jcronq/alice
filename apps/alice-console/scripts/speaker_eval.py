#!/usr/bin/env python3
"""Speaker-ID eval on Kokoro voices (CPU only): EER + threshold.

    speaker_eval.py gen --kokoro-dir ~/.cache/alice-console/voice/kokoro --out /tmp/spk-clips
    speaker_eval.py run --clips /tmp/spk-clips [--model-dir ~/.cache/alice-console/voice/speaker]

``gen`` renders every English Kokoro voice reading the 5 enrollment prompts
(backend/speaker.py PROMPTS) plus held-out test sentences from ~0.8 s to
~5 s, as 24 kHz WAVs. ``run`` puts them through the production path
(``speaker.decode`` → 16 kHz, ``speech_seconds``, ERes2Net via
``SherpaEmbedder``): each voice in turn is the enrolled target (mean of
its 5 prompt embeddings); its own test clips are genuine trials and every
other voice's are impostor trials. Reports EER and its threshold overall
and per speech-length bucket, FAR/FRR at the shipped THRESHOLD, and the
Jason/Katie stand-in pair (am_michael / af_heart).

Synthetic voices are only a proxy: Kokoro voices are far more distinct
from each other than two people in one house, and a voice reads every
sentence in an identical timbre. Real thresholds come from
speaker-scores.jsonl once Jason and Katie have enrolled.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

TESTS = [
    "Yes, do it.",                                   # ~0.8 s
    "Turn it off.",
    "What's the weather like tomorrow?",
    "Add oat milk and bananas to the grocery list.",
    "Can you move my dentist appointment to Thursday afternoon?",
    "Set the living room lights to warm white at forty percent, please.",
    "Remind me in twenty minutes to take the laundry out of the dryer before it wrinkles.",
    "I think the garage door sensor is acting up again, so check the logs from last night and tell me what you find.",
]


def english_voices(kokoro) -> list[str]:
    return sorted(v for v in kokoro.get_voices() if v[:2] in ("af", "am", "bf", "bm"))


def cmd_gen(a) -> None:
    from kokoro_onnx import Kokoro

    from backend import speaker, voice

    k = Kokoro(str(Path(a.kokoro_dir) / "kokoro-v1.0.onnx"), str(Path(a.kokoro_dir) / "voices-v1.0.bin"))
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    voices = english_voices(k)
    print(f"{len(voices)} voices")
    for v in voices:
        for kind, sents in (("enroll", speaker.PROMPTS), ("test", TESTS)):
            for i, s in enumerate(sents):
                p = out / f"{v}__{kind}{i}.wav"
                if p.exists():
                    continue
                x, rate = k.create(s, voice=v, speed=1.0, lang="en-gb" if v[0] == "b" else "en-us")
                p.write_bytes(voice.wav_bytes(x, rate))
        print(" ", v, flush=True)


def eer(gen: list[float], imp: list[float]) -> tuple[float, float]:
    """(EER, threshold at EER)."""
    best = (2.0, 0.0, 0.0)
    for t in sorted(set(gen) | set(imp)):
        far = sum(s >= t for s in imp) / len(imp)
        frr = sum(s < t for s in gen) / len(gen)
        if abs(far - frr) < best[0]:
            best = (abs(far - frr), (far + frr) / 2, t)
    return best[1], best[2]


def cmd_run(a) -> None:
    import numpy as np

    from backend import speaker

    emb = speaker.SherpaEmbedder(Path(a.model_dir))
    clips = Path(a.clips)
    voices = sorted({p.name.split("__")[0] for p in clips.glob("*.wav")})
    E: dict[str, dict[str, tuple]] = {}
    ms: list[float] = []
    for v in voices:
        E[v] = {}
        for p in sorted(clips.glob(f"{v}__*.wav")):
            x = speaker.decode(p)
            t0 = time.perf_counter()
            e = emb.embed(x)
            ms.append((time.perf_counter() - t0) * 1000)
            E[v][p.stem.split("__")[1]] = (e, speaker.speech_seconds(x), len(x) / speaker.RATE)
    cent = {v: speaker._unit(np.mean([E[v][f"enroll{i}"][0] for i in range(len(speaker.PROMPTS))], axis=0))
            for v in voices}
    trials = []  # (genuine?, score, speech_s, target, voice)
    for tgt in voices:
        for v in voices:
            for key, (e, sp, _dur) in E[v].items():
                if key.startswith("test"):
                    trials.append((v == tgt, float(np.dot(e, cent[tgt])), sp, tgt, v))
    rep: dict = {"voices": len(voices), "trials": len(trials), "threshold_shipped": speaker.THRESHOLD,
                 "embed_ms_p50": round(float(np.median(ms)), 1),
                 "embed_ms_p95": round(float(np.percentile(ms, 95)), 1),
                 "embed_ms_max_after_first": round(max(ms[1:]), 1), "embed_ms_first": round(ms[0], 1)}

    def bucket(name, sel):
        g = [s for ok, s, *_ in sel if ok]
        i = [s for ok, s, *_ in sel if not ok]
        if not g or not i:
            return
        e, t = eer(g, i)
        far = sum(s >= speaker.THRESHOLD for s in i) / len(i)
        frr = sum(s < speaker.THRESHOLD for s in g) / len(g)
        rep[name] = {"genuine": len(g), "impostor": len(i), "eer": round(e, 4), "eer_threshold": round(t, 3),
                     "far_at_shipped": round(far, 4), "frr_at_shipped": round(frr, 4),
                     "genuine_min": round(min(g), 3), "impostor_max": round(max(i), 3)}

    ided = [t for t in trials if t[2] >= speaker.MIN_SPEECH_S]  # what production scores
    bucket("all_identified", ided)
    bucket("speech_1_2s", [t for t in ided if t[2] < 2])
    bucket("speech_2s_plus", [t for t in ided if t[2] >= 2])
    bucket("below_min_not_identified", [t for t in trials if t[2] < speaker.MIN_SPEECH_S])
    pair = [t for t in ided if t[3] in ("af_heart", "am_michael") and t[4] in ("af_heart", "am_michael")]
    bucket("pair_heart_vs_michael", pair)
    same_sex = [t for t in ided if t[3][:2] == t[4][:2]]
    bucket("same_accent_and_sex_only", same_sex)
    # The shipped decision rule (length-dependent bar + "probably" band), per
    # trial against that trial's target.
    def rule(sel):
        g = [t for t in sel if t[0]]
        i = [t for t in sel if not t[0]]
        dg = [speaker.decide({t[3]: t[1]}, t[2]) for t in g]
        di = [speaker.decide({t[3]: t[1]}, t[2]) for t in i]
        return {"genuine": len(g), "impostor": len(i),
                "accepted_genuine": round(sum(d == t[3] for d, t in zip(dg, g)) / max(1, len(g)), 4),
                "probable_genuine": round(sum(d.startswith("probably:") for d in dg) / max(1, len(g)), 4),
                "false_accept": round(sum(d == t[3] for d, t in zip(di, i)) / max(1, len(i)), 4),
                "probable_impostor": round(sum(d.startswith("probably:") for d in di) / max(1, len(i)), 4)}
    rep["rule_all"] = rule(ided)
    rep["rule_short_lt_2.5s"] = rule([t for t in ided if t[2] < speaker.SHORT_CLIP_S])
    rep["rule_same_sex_accent"] = rule(same_sex)
    print(json.dumps(rep, indent=2))
    if a.json:
        Path(a.json).write_text(json.dumps(rep, indent=2))


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("gen")
    g.add_argument("--kokoro-dir", default=os.path.expanduser("~/.cache/alice-console/voice/kokoro"))
    g.add_argument("--out", required=True)
    r = sub.add_parser("run")
    r.add_argument("--clips", required=True)
    r.add_argument("--model-dir", default=os.path.expanduser("~/.cache/alice-console/voice/speaker"))
    r.add_argument("--json")
    a = ap.parse_args()
    {"gen": cmd_gen, "run": cmd_run}[a.cmd](a)


if __name__ == "__main__":
    main()
