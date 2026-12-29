"""Measures a quantised streaming model the way the Echo would run it.

    python measure.py score  --model M.tflite --phrase "Alice" --clips CLIPS --audio AUDIO --out SCORES [--split test]

check.py lets the recogniser look again at what woke, report.py writes the numbers down.

score runs every scene and every hour of recordings once and keeps each inference's probability, so that any
threshold and window can be looked at afterwards.  Test scenes use held-out voices, sentences, rooms and noises."""

from __future__ import annotations

import argparse
import json
import math
import multiprocessing as mp
import sys
import zlib
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import audio  # noqa: E402
import device  # noqa: E402

RATE = 16000
INF = 480  # samples per inference at a stride of 3 windows
# Speech level and signal-to-noise ratio.  hassmic's own notes measured on a Dot 2 (docs/re-vad.md:138-140,
# docs/re-whisper.md:303-305): a normal voice at -38 to -46 dBFS, a quiet one at -47 to -49, whispers at -50 to -52, an
# empty room between -62 and -77.
# room: which measured rooms, by how much of the sound comes straight from the mouth (see far_away).
CONDITIONS = {
    "near": dict(level=-42, snr=20, noise="noise", room="near"),
    "far": dict(level=-46, snr=14, noise="noise", room="far"),
    "near_quiet": dict(level=-48, snr=12, noise="noise", room="near"),
    "far_quiet": dict(level=-53, snr=7, noise="noise", room="far"),
    "tv": dict(level=-42, snr=5, noise="tv", room="any"),
    "cry": dict(level=-42, snr=5, noise="cry", room="any"),
    "motor": dict(level=-42, snr=5, noise="motor", room="any"),
}
PLAIN = ("near", "far", "near_quiet", "far_quiet")
LEAD = int(2.6 * RATE)
TAIL = int(1.2 * RATE)
STREAMS = {
    "test": ["ami", "dipco01", "sbcsae", "peoples", "librispeech", "musan_speech", "musan_music", "musan_noise", "kids", "cry", "motor"],
    "val": ["ami", "peoples", "librispeech", "musan_music"],
}
CONVERSATION = ("ami", "dipco01", "sbcsae")  # people talking with each other, unscripted

SAID = ("alone", "to", "about")
CALLED = ("alone", "to", "read_start")  # what the model is for; "about" and "read_inside" are looked at apart

_S: dict = {}


def straight(rir: np.ndarray) -> float:
    """dB of the first 5 ms against the rest."""
    x, k = rir.astype(np.float64), int(np.abs(rir).argmax())
    return 10 * math.log10((x[max(0, k - 16) : k + 80] ** 2).sum() / max((x[k + 80 :] ** 2).sum(), 1.0))


def a_room(r, want, rng):
    """A room of the wanted kind: near is 4 dB and more straight from the mouth, far is 0 dB and less.  (The corpus's own
    recordings called near average +8 dB, those called far -2.)"""
    for _ in range(200):
        h = r.rir(rng)
        if want == "any" or (straight(h) >= 4 if want == "near" else straight(h) <= 0):
            break
    return h


def store(path: Path):
    span = path.with_name(path.stem + ".span.jsonl")
    m = [json.loads(x) for x in open(span if span.exists() else path)]
    return m, np.memmap(path.with_suffix(".bin"), np.int16, "r")


def scene(x, span, cond, key, split):
    """A clean clip in a measured room with held-out noise: int16, and the word's place in it."""
    from features import Pool, Rooms

    if ("rooms", split) not in _S:
        _S["rooms", split] = Rooms(split)
        _S["cry", split], _S["motor", split] = Pool(["cry"], "test"), Pool(["motor"], "test")
    r = _S["rooms", split]
    rng = np.random.default_rng(zlib.crc32(key.encode()))
    c = CONDITIONS[cond]
    y = np.pad(x, (LEAD, TAIL))
    y = audio.room(y, a_room(r, c["room"], rng))
    a, b = span[0] + LEAD, span[1] + LEAD
    if c["noise"] == "tv":
        n = (r.talk if rng.random() < 0.6 else r.music).take(len(y), rng)
        n = audio.room(n, r.rir(rng))
    elif c["noise"] in ("cry", "motor"):
        n = audio.room(_S[c["noise"], split].take(len(y), rng), r.rir(rng))
    else:
        n = r.noise.take(len(y), rng)
    return audio.mix(y, n, c["level"], c["snr"], -70.0, rng, (a, max(b, a + 1600))), (a, b)


def runner():
    if "m" not in _S:
        _S["m"] = device.Runner(_S["model"])
    return _S["m"]


def made(job):
    """The sound of a scene, and where the word is in it."""
    path, c, cond, split = job
    x = np.array(np.memmap(path, np.int16, "r")[c["off"] : c["off"] + c["n"]], dtype=np.float32)
    s = c.get("span") or list(audio.bounds(x))
    if len(x) > 9 * RATE and c.get("span"):  # a long reading: from 3 s before the word to 2 s after
        a = max(0, s[0] - 3 * RATE)
        x, s = x[a : s[1] + 2 * RATE], [s[0] - a, s[1] - a]
    y, (a, b) = scene(x, s, cond, f"{Path(path).name}|{c['off']}|{cond}", split)
    if c.get("kind") in ("alone", "to", "about") and "words" not in c:
        b = a + audio.bounds(x[s[0] : s[1]])[1]
    return y, a, b


def one_scene(job):
    y, a, b = made(job)
    return runner().probabilities(device.features(y)), a / INF, b / INF


def one_hour(job):
    path, off, n = job
    x = np.array(np.memmap(path, np.int16, "r")[off : off + n], dtype=np.float32)
    # every ten minutes brought to a normal voice's level at the Echo
    y = np.clip(np.rint(audio.gain_to(x, -42, audio.speech_level(x))), -32768, 32767).astype(np.int16)
    return runner().probabilities(device.features(y))


def start(model):
    _S["model"] = model


def group(voice: str) -> str:
    return voice.split("/")[0]


def set_audio(a):
    import features

    features.AUDIO = a


def score(a):
    set_audio(a.audio)
    start(a.model)
    jobs, meta = [], []
    stores = [f for d in a.clips for f in sorted(d.glob("*.jsonl")) if ".span." not in f.name]
    rng = np.random.default_rng(3)
    for f in stores + [a.audio / f"words-{a.split}.jsonl"] + ([a.audio / "kids-test.jsonl"] if a.split == "test" else []):
        m, _ = store(f)
        for c in m:
            real = "words" in c
            if not real and c["split"] != a.split:
                continue
            if c.get("src") == "kids" and not c["wake"]:  # they are in the streams
                continue
            kind = c.get("kind") or ("read" if "alice" in c["words"] else "similar_read")
            true = kind in SAID or (kind == "read" and a.phrase == "Alice")
            if kind == "read" and not true:
                kind = "bare"
            if true and not c.get("span") or "alice's" in c["text"].lower():
                continue
            if kind == "read":  # called, as it were, or in the middle of a sentence
                y = np.array(np.memmap(f.with_suffix(".bin"), np.int16, "r")[c["off"] : c["off"] + c["n"]], dtype=np.float32)
                kind = "read_start" if audio.begins(y, c["span"][0]) else "read_inside"
            if real and not true and c["n"] > 30 * RATE:
                continue
            for cond in CONDITIONS if true and a.split == "test" else PLAIN if true else ("near",):
                jobs.append((str(f.with_suffix(".bin")), c, cond, a.split))
                meta.append(dict(true=true, kind=kind, word=c.get("word", ""), words=c.get("words"), text=c["text"], cond=cond,
                                 group="kids" if c.get("src") == "kids" else "readers" if real else group(c["voice"]), voice=c["rec"] if real else c["voice"],
                                 store=str(f), off=c["off"], heard=c.get("heard"), n=c["n"], span=c.get("span")))  # fmt: skip
    order = rng.permutation(len(jobs))
    a.out.mkdir(parents=True, exist_ok=True)
    with mp.get_context("fork").Pool(a.jobs) as pool:
        res = [None] * len(jobs)
        for i, r in zip(order, pool.imap(one_scene, [jobs[i] for i in order], chunksize=16), strict=True):
            res[i] = r
        off = np.concatenate([[0], np.cumsum([len(r[0]) for r in res])])
        np.savez(a.out / "scenes.npz", p=np.concatenate([r[0] for r in res]), off=off, a=[r[1] for r in res], b=[r[2] for r in res])
        (a.out / "scenes.json").write_text(json.dumps(meta))
        print(f"{len(jobs)} scenes", flush=True)
        for s in STREAMS[a.split]:
            f = a.audio / f"{s}-{a.split}.jsonl"
            if not f.exists():
                continue
            m, b = store(f)
            m = [c for c in m if not c.get("wake")]  # sentences whose transcript has the wake word are no false alarms
            size, parts, at = 600 * RATE, [], None
            for c in m:  # neighbours joined, cut into ten minutes
                if at and at[0] + at[1] == c["off"] and at[1] < size:
                    at[1] += c["n"]
                else:
                    if at:
                        parts.append(at)
                    at = [c["off"], c["n"]]
            parts += [at] if at else []
            cut = [(str(f.with_suffix(".bin")), o + k, min(size, n - k)) for o, n in parts for k in range(0, n, size) if n - k > 5 * RATE]
            ps = pool.map(one_hour, cut, chunksize=1)
            np.savez(a.out / f"stream-{s}.npz", p=np.concatenate(ps), n=[len(p) for p in ps], off=[c[1] for c in cut], source=str(f))
            print(f"{s}: {sum(c[2] for c in cut) / RATE / 3600:.1f} h", flush=True)


# ---------------------------------------------------------------- reading the scores


def poisson(k: int, conf: float = 0.95) -> tuple[float, float]:
    """The exact interval for the mean of a Poisson count."""
    from scipy.stats import chi2

    q = (1 - conf) / 2
    return (chi2.ppf(q, 2 * k) / 2 if k else 0.0), float(chi2.ppf(1 - q, 2 * k + 2) / 2)


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if not n:
        return 0.0, 1.0
    p, d = k / n, 1 + z * z / n
    m, h = p + z * z / (2 * n), z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return (m - h) / d, (m + h) / d


class Scores:
    def __init__(self, d: Path):
        z = np.load(d / "scenes.npz")
        self.p, self.off, self.a, self.b = z["p"], z["off"], z["a"], z["b"]
        self.meta = json.loads((d / "scenes.json").read_text())
        self.streams = {}
        for f in sorted(d.glob("stream-*.npz")):
            z = np.load(f)
            e = np.concatenate([[0], np.cumsum(z["n"])])
            self.streams[f.stem[7:]] = dict(parts=[z["p"][i:j] for i, j in zip(e[:-1], e[1:], strict=True)], off=z["off"], file=str(z["source"]),
                                            hours=len(z["p"]) * INF / RATE / 3600)  # fmt: skip

    def probs(self, i):
        return self.p[self.off[i] : self.off[i + 1]]

    def peaks(self, window: int) -> np.ndarray:
        """Per scene the highest window mean: for a true wake from the word's start to a second after its end, for the
        others anywhere after the first second."""
        out = np.zeros(len(self.meta))
        for i, m in enumerate(self.meta):
            p = self.probs(i)
            if m["true"]:
                out[i] = device.peak(p, window, max(device.HOLD, int(self.a[i])), int(self.b[i] + RATE / INF) + 1)
            else:
                out[i] = device.peak(p, window, device.HOLD)
        return out

    def alarms(self, name: str, cutoff: float, window: int) -> list[tuple[int, int]]:
        """(sample in the store, part) of every wake in a stream."""
        s = self.streams[name]
        return [(int(o + (i + 1) * INF), k) for k, (p, o) in enumerate(zip(s["parts"], s["off"], strict=True))
                for i in device.detections(p, cutoff, window)]  # fmt: skip

    def rate(self, names, cutoff, window) -> tuple[int, float]:
        names = [n for n in names if n in self.streams]
        return sum(len(self.alarms(n, cutoff, window)) for n in names), sum(self.streams[n]["hours"] for n in names)


def over(peaks: np.ndarray, cutoff: float) -> np.ndarray:
    return peaks > int(np.float32(cutoff) * 255)


def select(s: Scores, **want) -> np.ndarray:
    return np.array([all((m[k] in v) if isinstance(v, (tuple, list, set)) else m[k] == v for k, v in want.items()) for m in s.meta], bool)


CUTOFFS = [0.5, 0.6, 0.7, 0.75, 0.8, 0.85, 0.88, 0.9, 0.92, 0.94, 0.95, 0.96, 0.97, 0.98, 0.99]


def curve(s: Scores, window: int, streams, cutoffs=CUTOFFS):
    pk = s.peaks(window)
    rows = []
    for c in cutoffs:
        k, h = s.rate(streams, c, window)
        r = dict(cutoff=c, alarms=k, hours=h)
        for cond in CONDITIONS:
            t = select(s, true=True, kind=CALLED, cond=cond)
            r[cond] = float(1 - over(pk[t], c).mean()) if t.any() else float("nan")
        rows.append(r)
    return rows


def choose(val: Scores, windows=(3, 4, 5, 6, 8, 10), target=0.5, step=0.01) -> tuple[float, int, float]:
    """The threshold and window with the fewest misses (near and far, normal and quiet) on the validation set at no more than
    `target` false alarms an hour there."""
    best = None
    for w in windows:
        pk = val.peaks(w)
        t = select(val, true=True, kind=CALLED, cond=PLAIN)
        for c in np.arange(0.5, 0.991, step):
            k, h = val.rate(STREAMS["val"], c, w)
            if k / h <= target:
                miss = 1 - over(pk[t], c).mean()
                if best is None or miss < best[0] - 1e-9:
                    best = (miss, round(float(c), 2), w)
                break
    return best[1:] + (best[0],) if best else (0.99, 10, 1.0)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("what", choices=["score"])
    p.add_argument("--model", required=True)
    p.add_argument("--phrase", default="Alice")
    p.add_argument("--clips", type=Path, nargs="*", default=[])
    p.add_argument("--audio", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--split", default="test", choices=["val", "test"])
    p.add_argument("--jobs", type=int, default=4)
    score(p.parse_args())
