"""Speaks the sentences of words.py with free voices.

    python tts.py --engine piper|kokoro|pocket|supertonic --phrase "Alice" --data DATA --out CLIPS [--jobs 4] [--scale 1.0]

Piper and Kokoro make training, validation and test clips, with whole voices held out for the last two.  Pocket TTS
and Supertonic make test clips only: no training clip ever comes from them.  Out: CLIPS/<engine>-<n>.bin, 16 kHz mono int16
back to back, and a .jsonl line per clip (offset, length, voice, split, kind, text, and where the wake phrase ends if
the engine says so)."""

from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import os
import random
import re
import sys
import zlib
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import words  # noqa: E402

RATE = 16000
ALICE = re.compile(r"[ˈˌ]?[æa]l[ɪəi]s")
# Wake phrase clips and others per voice: (positive, negative) for training, then for validation and test.
# Pocket TTS swallows the start of a line; this goes first and align.py cuts it off again.
LEAD = "Here is what I said. "
PER_VOICE = {"piper": ((5, 9), (12, 30)), "piper1": ((45, 80), (60, 150)), "kokoro": ((55, 100), (60, 150)),
             "pocket": (None, (12, 14)),
             "supertonic": (None, (60, 150))}  # fmt: skip


def to16k(x: np.ndarray, rate: int) -> np.ndarray:
    from scipy.signal import resample_poly

    x = np.asarray(x, dtype=np.float32)
    if rate != RATE:
        g = np.gcd(rate, RATE)
        x = resample_poly(x, RATE // g, rate // g)
    p = np.abs(x).max() if len(x) else 0
    return (x / p * 0.7 * 32767).astype(np.int16) if p > 0 else np.zeros(0, np.int16)


def vary(phonemes: str, rng: random.Random) -> str:
    """Two people in five say the second vowel as a schwa."""
    return ALICE.sub(lambda m: "ˈæləs" if rng.random() < 0.4 else m.group(0), phonemes)


def phrase_end(phonemes: list[str], edges: np.ndarray, phrase: str) -> tuple[float, float] | None:
    """(start, end) in samples of the first "Alice" (with its "Hey") given each phoneme's edges."""
    s, idx = "", []
    for i, p in enumerate(phonemes):
        s += p
        idx += [i] * len(p)
    m = ALICE.search(s)
    if not m:
        return None
    a = m.start()
    if phrase == "Hey Alice":
        h = s.rfind("h", 0, a)
        a = h if h >= 0 else a
    return float(edges[idx[a]]), float(edges[idx[m.end() - 1] + 1])


def one_thread():
    """onnxruntime starts a thread per core, and pins them itself: neither OMP_NUM_THREADS nor taskset holds it."""
    import onnxruntime as rt

    o = rt.SessionOptions()
    o.intra_op_num_threads = o.inter_op_num_threads = 1
    return o


class Piper:
    def __init__(self, data: Path, model: str):
        import onnxruntime as rt
        from piper_tts import PiperVoice

        real, opts = rt.SessionOptions, one_thread()
        rt.SessionOptions = lambda: opts  # Piper opens its session with the defaults
        self.v = PiperVoice.load(str(data / "piper" / f"{model}.onnx"), include_alignments=True)
        rt.SessionOptions = real

    def say(self, text, speaker, rng, phrase):
        from piper_tts import SynthesisConfig

        cfg = SynthesisConfig(speaker_id=speaker, length_scale=rng.uniform(0.75, 1.35),
                              noise_scale=rng.uniform(0.3, 0.9), noise_w_scale=rng.uniform(0.3, 1.0))  # fmt: skip
        ph = [p for s in self.v.phonemize(text) for p in s]
        ph = list(vary("".join(ph), rng))
        ids = self.v.phonemes_to_ids(ph)
        r = self.v.phoneme_ids_to_audio(ids, cfg, include_alignments=True)
        x, per_id = r if isinstance(r, tuple) else (r, None)
        x = np.asarray(x, dtype=np.float32).ravel()
        span = None
        m = ALICE.search("".join(ph))
        if per_id is not None and m:
            edge = np.concatenate([[0], np.cumsum(np.asarray(per_id).ravel())])

            def pos(k):  # ids before phoneme k
                return len(self.v.phonemes_to_ids(ph[:k])) - 1

            a = m.start()
            if phrase == "Hey Alice":
                h = "".join(ph).rfind("h", 0, a)
                a = h if h >= 0 else a
            span = (edge[min(pos(a), len(edge) - 1)], edge[min(pos(m.end()), len(edge) - 1)])
        return x, self.v.config.sample_rate, span


class Kokoro:
    def __init__(self, data: Path):
        import kokoro_onnx
        import onnxruntime as rt

        s = rt.InferenceSession(str(data / "kokoro-ts" / "model.onnx"), one_thread())
        self.k = kokoro_onnx.Kokoro.from_session(s, os.environ["KOKORO_VOICES"])

    def say(self, text, voice, rng, phrase):
        ph = self.k.tokenizer.phonemize(text, "en-gb" if voice[0] == "b" else "en-us")
        ph = "".join(c for c in vary(" ".join(ph.split()), rng) if c in self.k.tokenizer.vocab)
        toks = self.k._tokenize(ph)
        style = np.asarray(self.k._style_for(self.k.get_voice_style(voice), len(toks)), np.float32)
        x, dur = (np.asarray(r).ravel() for r in self.k.sess.run(None, {
            "input_ids": np.array([[0, *toks, 0]], np.int64), "style": style.reshape(1, -1),
            "speed": np.array([rng.uniform(0.75, 1.35)], np.float32)}))  # fmt: skip
        e = np.concatenate([[0], np.cumsum(dur)]) / dur.sum() * len(x)
        return x, 24000, phrase_end(list(ph), e[1:], phrase)


class Pocket:
    def __init__(self, data: Path):
        import sherpa_onnx as so

        d = str(next((data / "pocket" / "x").iterdir()))
        m = so.OfflineTtsPocketModelConfig(
            lm_flow=f"{d}/lm_flow.int8.onnx", lm_main=f"{d}/lm_main.int8.onnx", encoder=f"{d}/encoder.onnx",
            decoder=f"{d}/decoder.int8.onnx", text_conditioner=f"{d}/text_conditioner.onnx",
            vocab_json=f"{d}/vocab.json", token_scores_json=f"{d}/token_scores.json")  # fmt: skip
        self.t = so.OfflineTts(so.OfflineTtsConfig(model=so.OfflineTtsModelConfig(pocket=m, num_threads=1)))
        self.so, self.data, self.ref = so, data, {}

    def say(self, text, voice, rng, phrase):
        import soundfile as sf

        if voice not in self.ref:
            x, r = sf.read(self.data / "voices" / voice, dtype="float32", always_2d=True)
            self.ref = {voice: (x.mean(1)[: 12 * r], r)}
        g = self.so.GenerationConfig()
        g.reference_audio, g.reference_sample_rate = self.ref[voice]
        g.speed, g.num_steps = 1.0, 3
        a = self.t.generate(LEAD + text, g)
        return np.asarray(a.samples), a.sample_rate, None


class Supertonic:
    def __init__(self, data: Path):
        import sherpa_onnx as so

        d = str(next((data / "supertonic" / "x").iterdir()))
        m = so.OfflineTtsSupertonicModelConfig(
            duration_predictor=f"{d}/duration_predictor.int8.onnx", text_encoder=f"{d}/text_encoder.int8.onnx",
            vector_estimator=f"{d}/vector_estimator.int8.onnx", vocoder=f"{d}/vocoder.int8.onnx",
            tts_json=f"{d}/tts.json", unicode_indexer=f"{d}/unicode_indexer.bin", voice_style=f"{d}/voice.bin")  # fmt: skip
        self.t = so.OfflineTts(so.OfflineTtsConfig(model=so.OfflineTtsModelConfig(supertonic=m, num_threads=1)))
        self.so = so

    def say(self, text, voice, rng, phrase):
        g = self.so.GenerationConfig()
        g.sid, g.speed, g.num_steps = voice, rng.uniform(0.9, 1.3), 5
        g.extra = {"lang": "en"}
        a = self.t.generate(text, g)
        return np.asarray(a.samples), a.sample_rate, None


def voices(engine: str, data: Path) -> list[tuple[str, object, str, str]]:
    """(model, speaker, name, split) of every voice the engine may use."""
    if engine == "kokoro":
        return [("", v, f"kokoro/{v}", words.kokoro_split(v)) for v in sorted(np.load(os.environ["KOKORO_VOICES"]).files)]
    if engine == "pocket":
        fs = sorted(str(p.relative_to(data / "voices")) for p in (data / "voices").rglob("*.wav"))
        return [("", f, f"pocket/{f}", "test") for f in fs if "_enhanced" not in f]
    if engine == "supertonic":
        return [("", i, f"supertonic/{i}", "test") for i in range(10)]
    out = []
    for m in words.PIPER:
        c = json.loads((data / "piper" / f"{m}.onnx.json").read_text())
        n, names = c["num_speakers"], {i: s for s, i in c.get("speaker_id_map", {}).items()}
        for i in range(n):
            if "arctic" in m and names[i] not in words.ARCTIC_FREE:
                continue
            out.append((m, i if n > 1 else None, f"piper/{m}/{names.get(i, i)}", words.piper_split(m, i, n)))
    return out


def plan(engine, model, voice, name, split, phrase, scale):
    """The clips of one voice, the same on every run."""
    rng = random.Random(zlib.crc32(f"{name}|{phrase}".encode()))
    many = engine if engine != "piper" or voice is not None else "piper1"
    n_pos, n_neg = PER_VOICE[many][0 if split == "train" else 1]
    pos = words.positives(phrase, split)
    by = [[p for p in pos if p[0] == k] for k in ("alone", "to", "about")]
    by = [b for b in by if b]
    jobs = []
    for k, b in enumerate(by):
        jobs += [(kind, "", t) for kind, t in words.spread(b, round(n_pos * scale / len(by)) + (k == 0), rng)]
    neg = words.negatives(phrase, split)
    kinds = sorted({n[0] for n in neg})
    share = {"sim_alone": 3, "sim_sentence": 4, "bare": 5}
    tot = sum(share.get(k, 1) for k in kinds)
    for k in kinds:
        jobs += words.spread([n for n in neg if n[0] == k], max(1, round(n_neg * scale * share.get(k, 1) / tot)), rng)
    return [dict(voice=name, split=split, kind=k, word=w, text=t) for k, w, t in jobs]


def work(a):
    engine, phrase, data, out, n, vs, scale = a
    os.environ["OMP_NUM_THREADS"] = "1"
    made, model, tts = 0, None, None
    with open(out / f"{engine}-{n}.bin", "wb") as b, open(out / f"{engine}-{n}.jsonl", "w") as j:
        off = 0
        for m, spk, name, split in vs:
            if tts is None or m != model:
                tts = {"piper": lambda m=m: Piper(data, m), "kokoro": lambda: Kokoro(data), "pocket": lambda: Pocket(data),
                       "supertonic": lambda: Supertonic(data)}[engine]()  # fmt: skip
                model = m
            rng = random.Random(zlib.crc32(name.encode()) + 1)
            for c in plan(engine, m, spk, name, split, phrase, scale):
                try:
                    x, rate, span = tts.say(c["text"], spk, rng, phrase)
                except Exception as e:  # one bad clip must not end the run
                    print(f"{name}: {c['text']!r}: {e!r}", flush=True)
                    continue
                y = to16k(x, rate)
                if len(y) < 1600:
                    continue
                pos = c["kind"] in ("alone", "to", "about")
                c.update(off=off, n=len(y), span=[int(s * RATE / rate) for s in span] if span and pos else None)
                y.tofile(b)
                j.write(json.dumps(c) + "\n")
                off, made = off + len(y), made + 1
            print(f"{engine}-{n}: {name} {made}", flush=True)
    return made


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--engine", required=True)
    p.add_argument("--phrase", default="Alice")
    p.add_argument("--data", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--jobs", type=int, default=4)
    p.add_argument("--scale", type=float, default=1.0)
    p.add_argument("--limit", type=int, default=0, help="voices, for a try")
    a = p.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    vs = voices(a.engine, a.data)
    if a.limit:
        random.Random(1).shuffle(vs)
        vs = sorted(vs[: a.limit], key=lambda v: v[0])
    parts = [vs[i :: a.jobs] for i in range(a.jobs)]
    with mp.get_context("spawn").Pool(a.jobs) as pool:
        print(sum(pool.map(work, [(a.engine, a.phrase, a.data, a.out, i, v, a.scale) for i, v in enumerate(parts) if v])))
