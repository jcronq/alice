"""Mixes the clips into rooms and noise and writes microWakeWord's training features (ragged memory maps).

    python features.py --phrase "Alice" --clips CLIPS --audio AUDIO --out FEATURES [--jobs 4]

Sets: positive (the phrase has just ended), near (similar words have just been said, and sentences without the phrase
in the same voices), and speech, meeting, talk, noise, music (recordings cut into minutes)."""

from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import shutil
import sys
import zlib
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import audio  # noqa: E402
import words  # noqa: E402
from device import features  # noqa: E402

RATE = 16000
FRAMES = 230  # what a training example keeps before its last window: the model looks back 2.03 s
AUDIO, PHRASE = Path(), ""


def store(path: Path):
    return [json.loads(x) for x in open(path)], np.memmap(path.with_name(path.name.split(".")[0] + ".bin"), np.int16, "r")


class Pool:
    """Pieces of sound from stores."""

    def __init__(self, names, split):
        self.parts = []
        for n in names:
            p = AUDIO / f"{n}-{split}.jsonl"
            if p.exists() and p.stat().st_size:
                self.parts.append(store(p))

    def clip(self, rng):
        m, b = self.parts[int(rng.integers(len(self.parts)))]
        c = m[int(rng.integers(len(m)))]
        return b, c

    def take(self, n, rng):
        b, c = self.clip(rng)
        if c["n"] > n:
            at = c["off"] + int(rng.integers(0, c["n"] - n))
            return np.array(b[at : at + n], dtype=np.float32)
        return audio.fit(np.array(b[c["off"] : c["off"] + c["n"]], dtype=np.float32), n, rng)


class Rooms:
    def __init__(self, split):
        split = "train" if split != "test" else "test"
        self.r = Pool(["rirs"], split)
        self.noise = Pool(["musan_noise"], split)
        self.music = Pool(["musan_music"], split)
        self.talk = Pool(["librispeech", "peoples", "musan_speech"], split)
        self.meeting = Pool(["ami"], split)

    def rir(self, rng):
        b, c = self.r.clip(rng)
        return np.array(b[c["off"] : c["off"] + c["n"]], dtype=np.float32)

    def background(self, n, rng):
        u = rng.random() if self.noise.parts and self.music.parts else 0.7
        if u < 0.35:
            return self.noise.take(n, rng), "noise"
        if u < 0.6:
            return self.music.take(n, rng), "music"
        if u < 0.85:
            return self.talk.take(n, rng), "talk"
        return self.meeting.take(n, rng), "meeting"

    def scene(self, x, at, rng):
        """A training mix: x is a clean clip in 16 kHz floats, at = (start, end) of the words that count.
        Returns int16 and where they are now."""
        a, b = at
        if rng.random() < 0.4:
            f = float(rng.uniform(0.9, 1.12))
            x, a, b = audio.resample(x, f), int(a / f), int(b / f)
        if rng.random() < 0.5:
            x = audio.tilt(x, float(rng.uniform(-8, 6)), float(rng.uniform(-10, 6)))
        lead = int(rng.uniform(0.3, 2.4) * RATE)
        if a + lead < 2.1 * RATE:
            lead = int(2.1 * RATE) - a
        y = np.pad(x, (lead, int(0.7 * RATE)))
        if rng.random() < 0.3 and lead > 1.2 * RATE:  # somebody spoke just before
            t = self.talk.take(lead - int(rng.uniform(0.05, 0.6) * RATE), rng)
            y[: len(t)] += t * (np.abs(x).max() / max(np.abs(t).max(), 1)) * float(rng.uniform(0.3, 1.0))
        a, b = a + lead, b + lead
        if rng.random() < 0.8:
            y = audio.room(y, self.rir(rng))
        level = float(np.clip(rng.normal(-43, 7), -58, -18))
        noise = self.background(len(y), rng)[0] if rng.random() < 0.85 else None
        # a word that nobody could make out teaches the model to wake at anything: the hiss stays 10 dB below it
        floor = float(rng.uniform(-80, min(-64, level - 10)))
        return audio.mix(y, noise, level, float(rng.uniform(3, 30)), floor, rng, (a, b)), (a, b)


def crops(pcm, end, rng, n):
    """n examples whose last window ends 0.05 to 0.32 s after sample `end`."""
    f = features(pcm)
    out = []
    for _ in range(n):
        k = int((end + rng.uniform(0.05, 0.32) * RATE - 320) / 160)
        k = min(max(k, FRAMES), len(f))
        out.append(f[k - FRAMES : k])
    return out


_R: dict = {}


def rooms(split):
    if split not in _R:
        _R[split] = Rooms(split)
    return _R[split]


def example(job):
    """The examples of one clip: (set, list of features)."""
    path, line, split, what, rep = job
    c = line
    rng = np.random.default_rng(zlib.crc32(f"{path}|{c['off']}|{rep}|{PHRASE}".encode()))
    b = np.memmap(path, np.int16, "r")
    x = np.array(b[c["off"] : c["off"] + c["n"]], dtype=np.float32)
    if what == "positive":
        a, e = c["span"]
        if e - a > 1.6 * RATE:
            a = e - int(1.6 * RATE)
        if "words" not in c:  # an engine's time for the word may include the silence after it
            e = a + audio.bounds(x[a:e])[1]
        else:
            a0 = max(0, a - int(2.2 * RATE))
            x, a, e = x[a0 : e + int(1.5 * RATE)], a - a0, e - a0
        y, (_, e) = rooms(split).scene(x, (max(0, a), max(e, a + 1600)), rng)
        return what, crops(y, e, rng, 3)
    s, e = audio.bounds(x)
    if len(x) > 8 * RATE:  # a real utterance with a similar word somewhere: a random part
        at = int(rng.integers(0, len(x) - 6 * RATE))
        x, s, e = x[at : at + 6 * RATE], 0, 6 * RATE
    y, (s, e) = rooms(split).scene(x, (s, max(e, s + 1600)), rng)
    if c.get("kind") == "sim_alone":
        return what, crops(y, e, rng, 3)
    f = features(y)
    return what, [f] if len(f) > FRAMES else []


def minutes(job):
    """A minute of a recording, sometimes with noise and in a room, at some level."""
    path, off, n, split, plain = job
    rng = np.random.default_rng(zlib.crc32(f"{path}|{off}".encode()))
    x = np.array(np.memmap(path, np.int16, "r")[off : off + n], dtype=np.float32)
    r = rooms(split)
    if not plain and rng.random() < 0.5:
        x = audio.room(x, r.rir(rng))
    noise = r.background(n, rng)[0] if not plain and rng.random() < 0.4 else None
    y = audio.mix(x, noise, float(np.clip(rng.normal(-40, 8), -62, -16)), float(rng.uniform(3, 30)), float(rng.uniform(-78, -62)), rng)
    return "", [features(y)]


def start(a, p):
    global AUDIO, PHRASE
    AUDIO, PHRASE = a, p


def write(pool, fn, jobs, out: Path):
    from mmap_ninja.ragged import RaggedMmap

    if not jobs:
        return
    shutil.rmtree(out, ignore_errors=True)
    out.parent.mkdir(parents=True, exist_ok=True)
    count = [0, 0]

    def gen():
        for _, fs in pool.imap(fn, jobs, chunksize=8):
            for f in fs:
                count[0] += 1
                count[1] += len(f)
                yield f

    RaggedMmap.from_generator(out_dir=str(out), sample_generator=gen(), batch_size=512, verbose=False)
    print(f"{out}: {count[0]} examples, {count[1] / 360000:.1f} h", flush=True)


def pick(path: Path):
    """The lines of a clip store, with the word's place where align.py found one."""
    s = path.with_name(path.stem + ".span.jsonl")
    return [json.loads(x) for x in open(s if s.exists() else path)]


def called(f: Path, c) -> bool:
    """Only a name as one calls somebody by it, at the start of what is said or after a pause, teaches the model.  In the
    middle of a sentence it is short and slurred, and a model that must catch that wakes at half the language."""
    if "words" not in c:
        return c["kind"] != "about" or c["text"].startswith("Alice")
    x = np.array(np.memmap(f.with_suffix(".bin"), np.int16, "r")[c["off"] : c["off"] + c["n"]], dtype=np.float32)
    return audio.begins(x, c["span"][0])


def rhyme(c) -> bool:
    if "words" in c:
        return "alice" not in c["words"] and bool(words.RHYMES & set(c["words"]))
    return c["word"].removeprefix("hey ") in words.RHYMES or (
        c["kind"] == "natural" and any(w in c["text"].lower().replace(".", "").split() for w in words.RHYMES))  # fmt: skip


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--phrase", default="Alice")
    p.add_argument("--clips", type=Path, nargs="*", default=[])
    p.add_argument("--audio", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--jobs", type=int, default=4)
    p.add_argument("--repeat", type=int, default=2, help="mixes per wake phrase clip")
    p.add_argument("--long", action="store_true", help="the recordings, which both phrases share")
    a = p.parse_args()
    with mp.get_context("fork").Pool(a.jobs, start, (a.audio, a.phrase)) as pool:
        if a.long:
            sets = {"speech": ["librispeech", "musan_speech"], "talk": ["peoples"], "meeting": ["ami"],
                    "noise": ["musan_noise"], "music": ["musan_music"]}  # fmt: skip
            for name, stores in sets.items():
                for split, folder in (("train", "training"), ("val", "validation_ambient")):
                    if split == "val" and name not in ("talk", "meeting"):
                        continue
                    jobs = []
                    for s in stores:
                        m, _ = store(a.audio / f"{s}-{split}.jsonl")
                        size = m[-1]["off"] + m[-1]["n"] if m else 0
                        b = str(a.audio / f"{s}-{split}.bin")
                        # recordings lie back to back: a minute may span a few of them
                        jobs += [(b, o, 60 * RATE, split, split == "val") for o in range(0, size - 60 * RATE, 60 * RATE)]
                    if split == "val":  # three hours of each are enough to choose by
                        jobs = jobs[:: max(1, len(jobs) // 180)]
                    write(pool, minutes, jobs, a.out / name / folder / f"{name}_mmap")
            return
        rng = np.random.default_rng(5)
        jobs: dict = {}
        stores = [f for d in a.clips for f in sorted(d.glob("*.jsonl")) if ".span." not in f.name]
        for f in stores + [a.audio / f"words-{s}.jsonl" for s in ("train", "val")]:
            real = f.name.startswith("words-")
            for c in pick(f):
                split = c.get("split") or f.stem.split("-")[1]
                if split == "train" and rhyme(c):
                    continue
                if split == "test":
                    continue
                if real and "alice" in c["words"]:
                    if a.phrase != "Alice" or not c["span"] or "alice's" in c["text"]:
                        continue
                    what, reps = "positive", 20
                elif c.get("kind") in ("alone", "to", "about"):
                    if not c["span"]:
                        continue
                    what, reps = "positive", a.repeat
                else:
                    what, reps = "near", 2 if real else 1
                if what == "positive" and not called(f, c):
                    continue
                if split == "val":
                    reps = 1
                jobs.setdefault((what, split), []).extend((str(f.with_suffix(".bin")), c, split, what, r) for r in range(reps))
        for (what, split), js in jobs.items():
            rng.shuffle(js)
            write(pool, example, js, a.out / what / {"train": "training", "val": "validation"}[split] / f"{what}_mmap")


if __name__ == "__main__":
    main()
