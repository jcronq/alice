"""Finds where the wake phrase is in clips whose engine doesn't say, and in recordings of real people, with a speech
recogniser (Parakeet v2, CC BY 4.0), and keeps what the recogniser heard.

    python align.py --asr DIR --phrase "Alice" STORE [STORE ...]     a store is NAME.bin with NAME.jsonl

Writes NAME.span.jsonl: the store's lines with "span" (start and end of the phrase, in samples) and "heard"."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import audio  # noqa: E402
import tts  # noqa: E402

RATE = 16000
LIKE = r"(?:alice|ellis|elis|allis|alis|alys|ellice|alyss|alas|allies|callous|alice's)"
# What the recogniser writes for the last word of other phrases, for the comparison with models one can download.
OTHERS = {"Alexa": r"(?:alexa|alexia|alexis|alex)", "Okay Nabu": r"n[aeo][bv]+[a-z]*"}
PAD = 8000


def words_at(tokens: list[str], times: list[float]) -> list[tuple[str, float, float]]:
    """(word, start of its first token, start of its last token) from the recogniser's word pieces."""
    out: list[list] = []
    for t, s in zip(tokens, times, strict=False):
        if t.startswith((" ", "▁")) or not out:
            out.append([t.strip(" ▁"), s, s])
        elif re.search(r"\w", t):
            out[-1][0] += t
            out[-1][2] = s
        else:
            out[-1][0] += t
    return [(w, a, b) for w, a, b in out if w]


def s_end(x: np.ndarray, about: int, reach: int = 6400) -> int:
    """The end of the "s" that finishes the word, near sample `about`: where the energy over 3.5 kHz has dropped 12 dB
    from its peak."""
    a, b = max(0, about - 1600), min(len(x), about + reach)
    seg = np.asarray(x[a:b], dtype=np.float64)
    n = len(seg) // 160
    if n < 6:
        return b
    f = np.abs(np.fft.rfft(seg[: n * 160].reshape(n, 160) * np.hanning(160), axis=1)) ** 2
    hf = 10 * np.log10(f[:, 35:].sum(1) + 1.0)
    hf = np.convolve(np.pad(hf, 1, mode="edge"), np.ones(3) / 3, "valid")
    k = int(hf.argmax())
    while k + 1 < n and hf[k + 1] > hf.max() - 12:
        k += 1
    return a + (k + 1) * 160


def quietest(x: np.ndarray, lo: int, hi: int) -> int:
    d = audio.frames_db(x[lo:hi])
    return lo + int(d.argmin()) * 160 if len(d) else lo


def main():
    import onnx_asr

    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("stores", nargs="+", type=Path)
    p.add_argument("--asr", required=True)
    p.add_argument("--phrase", default="Alice")
    a = p.parse_args()
    m = onnx_asr.load_model("nemo-parakeet-tdt-0.6b-v2", a.asr, quantization="int8", sess_options=tts.one_thread(),
                            providers=["CPUExecutionProvider"]).with_timestamps()  # fmt: skip
    for st in a.stores:
        x = np.memmap(st.with_suffix(".bin"), dtype=np.int16, mode="r")
        n, good, spk = 0, 0, {}
        with open(st.with_name(st.stem + ".span.jsonl"), "w") as out:
            for line in open(st.with_suffix(".jsonl")):
                c = json.loads(line)
                if "words" in c:  # recordings of real people: only the wake word, at most 25 times from one reader
                    spk[c["rec"]] = spk.get(c["rec"], 0) + ("alice" in c["words"])
                    if "alice" not in c["words"] or spk[c["rec"]] > 25:
                        if "alice" not in c["words"]:
                            out.write(json.dumps(c | {"span": None, "heard": None}) + "\n")
                        continue
                y = np.array(x[c["off"] : c["off"] + c["n"]])
                r = m.recognize(np.pad(y.astype(np.float32) / 32768, (PAD, PAD)), sample_rate=RATE)
                ws = words_at(r.tokens or [], r.timestamps or [])
                lead = c.get("voice", "").startswith("pocket/")
                if lead:  # cut "Here is what I said." off
                    k = next((i for i, w in enumerate(ws[:7]) if re.fullmatch(r"(?i)said\W*|say\W*|set\W*", w[0])), None)
                    if k is None or k + 1 >= len(ws):
                        continue
                    lo, hi = (int(t * RATE) - PAD for t in (ws[k][1], ws[k + 1][1]))
                    cut = quietest(y, max(0, lo + 1600), max(lo + 3200, hi + 800))
                    c.update(off=c["off"] + cut, n=c["n"] - cut)
                    y, ws = y[cut:], [(w, s - cut / RATE, e - cut / RATE) for w, s, e in ws[k + 1 :]]
                c["heard"], c["span"] = " ".join(w for w, _, _ in ws), None
                hits = [i for i, w in enumerate(ws) if re.fullmatch(OTHERS.get(a.phrase, LIKE), re.sub(r"[^a-z']", "", w[0].lower()).strip("'"))]
                if hits and (c.get("kind") in ("alone", "to", "about") or "alice" in c.get("words", [])):
                    i = hits[0]
                    start = ws[i - 1][1] if " " in a.phrase and i else ws[i][1]
                    end = s_end(y, int(ws[i][2] * RATE) - PAD)
                    c["span"] = [max(0, int(start * RATE) - PAD - 1280), end]
                    good += 1
                n += 1
                out.write(json.dumps(c) + "\n")
                out.flush()
        print(f"{st.name}: {n} clips, the phrase found in {good}", flush=True)


if __name__ == "__main__":
    main()
