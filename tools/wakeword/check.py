"""The second look: what woke the model, heard again by a speech recogniser, as the console does it (wake_word in its
echo.yaml): does the sentence begin with her name, and is it said to her?

    python check.py --scores SCORES --audio AUDIO --asr DIR --cutoff 0.9 --window 5 --out check.json [--each 250]

False alarms: every wake in the recordings.  One in whose surroundings the recogniser hears the name itself is no false
alarm; it is counted apart.  Scenes: a sample of the ones that woke, near and far, said to her and about her.  The
recogniser is Parakeet, as in the console."""

from __future__ import annotations

import argparse
import json
import random
import re
import sys
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve()
sys.path[:0] = [str(HERE.parent), str(HERE.parents[2] / "apps" / "alice-console")]
import audio  # noqa: E402
import measure  # noqa: E402
import tts  # noqa: E402
from backend.echo import word  # noqa: E402

RATE = 16000
NAME = re.compile(r"\b(alice|alyce|alis|allis|ellis|elis|alys)('s)?\b", re.I)


def pause(x: np.ndarray, end: int) -> float:
    """Seconds of quiet after sample `end` of a clean clip, 25 dB and more under the voice."""
    d = audio.frames_db(x[end:])
    on = np.flatnonzero(d > audio.speech_level(x) - 25)
    return float(on[0]) / 100 if len(on) else 9.0


def main():
    import onnx_asr

    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--scores", type=Path, required=True)
    p.add_argument("--audio", type=Path, required=True)
    p.add_argument("--asr", required=True)
    p.add_argument("--cutoff", type=float, required=True)
    p.add_argument("--window", type=int, required=True)
    p.add_argument("--each", type=int, default=250)
    p.add_argument("--out", type=Path, required=True)
    a = p.parse_args()
    asr = onnx_asr.load_model("nemo-parakeet-tdt-0.6b-v2", a.asr, quantization="int8", sess_options=tts.one_thread(),
                              providers=["CPUExecutionProvider"])  # fmt: skip

    def hear(x) -> str:
        x = audio.gain_to(np.asarray(x, np.float32), -26, audio.speech_level(x)) / 32768
        return asr.recognize(np.pad(x, (8000, 8000)), sample_rate=RATE)

    s = measure.Scores(a.scores)
    out: dict = {"cutoff": a.cutoff, "window": a.window, "alarms": [], "scenes": []}
    for name, st in s.streams.items():
        b = np.memmap(st["file"].replace(".jsonl", ".bin"), np.int16, "r")
        for at, _ in s.alarms(name, a.cutoff, a.window):
            wide, req = hear(b[max(0, at - 3 * RATE) : at + 2 * RATE]), hear(b[max(0, at - int(1.2 * RATE)) : at + 4 * RATE])
            out["alarms"].append(dict(stream=name, at=round(at / RATE, 1), wide=wide, request=req, said=bool(NAME.search(wide)),
                                      passes=word.meant(req, "alice")))  # fmt: skip
        print(name, sum(v["stream"] == name for v in out["alarms"]), flush=True)
    measure.set_audio(a.audio)
    woke = measure.over(s.peaks(a.window), a.cutoff)
    rng, groups = random.Random(4), {}
    for i, m in enumerate(s.meta):
        if m["true"] and m["cond"] in ("near", "far") and m["kind"] in ("to", "about", "read_start") and woke[i]:
            kind = m["kind"] if m["kind"] != "about" or m["text"].startswith("Alice") else "about, name later"
            groups.setdefault((kind, m["cond"], m["group"]), []).append(i)
    for (kind, cond, group), ids in sorted(groups.items()):
        for i in rng.sample(ids, min(a.each, len(ids))):
            m = s.meta[i]
            c = dict(off=m["off"], n=m["n"], span=m["span"], kind=m["kind"]) | ({"words": m["words"]} if m["words"] else {})
            path = str(Path(m["store"]).with_suffix(".bin"))
            y, b0, _ = measure.made((path, c, cond, "test"))
            clean = np.array(np.memmap(path, np.int16, "r")[c["off"] : c["off"] + c["n"]], dtype=np.float32)
            text = hear(y[max(0, b0 - int(0.3 * RATE)) :])
            out["scenes"].append(dict(kind=kind, cond=cond, group=group, text=m["text"], heard=text, passes=word.meant(text, "alice"),
                                      pause=pause(clean, m["span"][1])))  # fmt: skip
        r = [v for v in out["scenes"] if (v["kind"], v["cond"], v["group"]) == (kind, cond, group)]
        print(kind, cond, group, len(r), f"passes {np.mean([v['passes'] for v in r]):.0%}, a pause of 0.2 s {np.mean([v['pause'] >= 0.2 for v in r]):.0%}", flush=True)
    a.out.write_text(json.dumps(out, indent=1))


if __name__ == "__main__":
    main()
