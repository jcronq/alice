"""What an earlier model wakes at in the training recordings, as a set of its own for the next one.

    python mine.py --model M.tflite --long LONG --features PHRASE_FEATURES [--cutoff 0.5] [--jobs 3]

Runs over the training features only.  Every place where the model's mean of 5 passes the cutoff gives two examples that end
a little after it, in FEATURES/hard1; the next round goes to hard2, and the training takes them all.  MUSAN's speech is left out: it has no transcripts, and somebody in it may say the name."""

from __future__ import annotations

import argparse
import multiprocessing as mp
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import device  # noqa: E402

FRAMES = 230
_S: dict = {}


def start(model):
    _S["r"] = device.Runner(model)


def spots(job):
    from mmap_ninja.ragged import RaggedMmap

    folder, i, cutoff = job
    if _S.get("at") != folder:
        _S["at"], _S["m"] = folder, RaggedMmap(folder)
    f = np.asarray(_S["m"][i])
    p = _S["r"].probabilities(f)
    out, rng = [], np.random.default_rng(i)
    for k in device.detections(p, cutoff, 5, hold=15):
        for e in (k * 3 + 3, k * 3 + 3 + int(rng.integers(3, 14))):
            e = min(max(e, FRAMES), len(f))
            out.append(f[e - FRAMES : e].copy())
    return out


def main():
    from mmap_ninja.ragged import RaggedMmap

    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--model", required=True)
    p.add_argument("--long", type=Path, required=True)
    p.add_argument("--audio", type=Path, required=True)
    p.add_argument("--features", type=Path, required=True)
    p.add_argument("--cutoff", type=float, default=0.5)
    p.add_argument("--sets", default="speech,meeting,talk,music,noise,near")
    p.add_argument("--jobs", type=int, default=3)
    a = p.parse_args()
    libri = (a.audio / "librispeech-train.bin").stat().st_size // 2 // 960000  # minutes; MUSAN's come after them
    sets = {n: str(a.long / n / "training" / f"{n}_mmap") for n in ("speech", "meeting", "talk", "music", "noise")}
    sets["near"] = str(a.features / "near" / "training" / "near_mmap")
    n = 1 + max([int(d.name[4:]) for d in a.features.glob("hard[0-9]*")], default=0)
    sets = {k: v for k, v in sets.items() if k in a.sets.split(",")}
    out = a.features / f"hard{n}" / "training" / f"hard{n}_mmap"
    out.parent.mkdir(parents=True)
    with mp.get_context("spawn").Pool(a.jobs, start, (a.model,)) as pool:

        def gen():
            for n, d in sets.items():
                c, m = 0, min(len(RaggedMmap(d)), libri - 1 if n == "speech" else 10**9)
                for r in pool.imap(spots, [(d, i, a.cutoff) for i in range(m)], chunksize=16):
                    c += len(r)
                    yield from r
                print(f"{n}: {c} examples", flush=True)

        RaggedMmap.from_generator(out_dir=str(out), sample_generator=gen(), batch_size=512, verbose=False)


if __name__ == "__main__":
    main()
