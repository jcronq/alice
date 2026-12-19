#!/usr/bin/env python3
"""Push-to-talk STT eval: synthetic clips → word accuracy + latency per engine.

    stt_eval.py gen  --out DIR [--kokoro-dir D]       # build the clip set once
    stt_eval.py run  --clips DIR --engine NAME [...]  # score one engine

Clips are rendered with Kokoro (several voices), then degraded the way a
phone push-to-talk press degrades them:

  * ``clean``     — leading/trailing silence as Kokoro renders it
  * ``tight``     — speech starts at sample 0 (recorder started late, no slack)
  * ``chop150`` / ``chop300`` — first 150 / 300 ms of *speech* cut off
  * ``aac``       — tight, 48 kHz mono AAC in mp4 (what iOS Safari's MediaRecorder posts)
  * ``opus``      — tight, 48 kHz mono Opus in webm (Chrome)

Word accuracy = 1 - WER over normalised words (lowercase, no punctuation).
Engines are the ones ``backend/voice.py`` can run, plus raw baselines:

  * ``whisper-old``  — the pre-fix settings (small.en, beam 1, vad_filter)
  * ``whisper``      — ``voice.FasterWhisperSTT`` as shipped
  * ``parakeet``     — ``voice.ParakeetSTT`` as shipped (onnx-asr, int8)

CPU only. Needs the console venv deps plus soundfile.
"""
from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
import time
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

UTTERANCES = [
    "hello",
    "hi alice",
    "hey alice",
    "what's the weather",
    "turn off the kitchen lights",
    "yes",
    "no thanks",
    "is the red team done",
    "what time is it",
    "remind me to call mom tomorrow at noon",
    "can you check if the build passed and tell me what failed",
    "I just finished my workout, log it as upper body day",
]
VOICES = ["af_sarah", "am_adam", "bf_emma", "am_michael"]
VARIANTS = ["clean", "tight", "chop150", "chop300", "aac", "opus"]
RATE = 24000  # Kokoro output rate


def norm_words(s: str) -> list[str]:
    s = s.lower().replace("what's", "what is").replace("i'm", "i am")
    s = re.sub(r"[^a-z0-9' ]+", " ", s)
    return [w for w in s.split() if w]


def wer(ref: str, hyp: str) -> tuple[int, int]:
    """(edit distance, reference length) over words."""
    r, h = norm_words(ref), norm_words(hyp)
    d = list(range(len(h) + 1))
    for i, rw in enumerate(r, 1):
        prev, d[0] = d[0], i
        for j, hw in enumerate(h, 1):
            cur = d[j]
            d[j] = min(d[j] + 1, d[j - 1] + 1, prev + (rw != hw))
            prev = cur
    return d[len(h)], max(1, len(r))


def speech_bounds(x: np.ndarray, rate: int) -> tuple[int, int]:
    """First / last sample above an energy threshold (10 ms frames)."""
    f = rate // 100
    n = len(x) // f
    e = np.sqrt((x[: n * f].reshape(n, f) ** 2).mean(axis=1))
    on = np.nonzero(e > max(0.01, e.max() * 0.05))[0]
    return int(on[0] * f), int((on[-1] + 1) * f)


def encode(samples: np.ndarray, rate: int, path: Path, codec: str) -> None:
    import av

    fmt = {"aac": "mp4", "libopus": "webm"}[codec]
    out = av.open(str(path), "w", format=fmt)
    st = out.add_stream(codec, rate=48000, layout="mono")
    if codec == "aac":
        st.bit_rate = 64000
    # resample 24k → 48k via PyAV's resampler
    fr = av.AudioFrame.from_ndarray((samples * 32767).astype("<i2")[None, :], format="s16", layout="mono")
    fr.sample_rate = rate
    rs = av.AudioResampler(format=st.codec_context.format.name, layout="mono", rate=48000)
    for f2 in rs.resample(fr) + rs.resample(None):
        for p in st.encode(f2):
            out.mux(p)
    for p in st.encode(None):
        out.mux(p)
    out.close()


def gen(out: Path, kokoro_dir: Path) -> None:
    import soundfile as sf
    from kokoro_onnx import Kokoro

    k = Kokoro(str(kokoro_dir / "kokoro-v1.0.onnx"), str(kokoro_dir / "voices-v1.0.bin"))
    out.mkdir(parents=True, exist_ok=True)
    manifest = []
    for ui, text in enumerate(UTTERANCES):
        for voice in VOICES:
            x, rate = k.create(text, voice=voice, speed=1.0, lang="en-us")
            x = np.asarray(x, dtype="float32")
            a, b = speech_bounds(x, rate)
            base = f"u{ui:02d}-{voice}"
            pad = int(0.25 * rate)
            variants = {
                "clean": x,
                "tight": x[a : min(len(x), b + pad)],
                "chop150": x[a + int(0.15 * rate) : min(len(x), b + pad)],
                "chop300": x[a + int(0.30 * rate) : min(len(x), b + pad)],
            }
            for v, s in variants.items():
                p = out / f"{base}-{v}.wav"
                sf.write(p, s, rate)
                manifest.append({"file": p.name, "text": text, "voice": voice, "variant": v, "secs": len(s) / rate})
            for v, codec, ext in (("aac", "aac", ".m4a"), ("opus", "libopus", ".webm")):
                p = out / f"{base}-{v}{ext}"
                encode(variants["tight"], rate, p, codec)
                manifest.append({"file": p.name, "text": text, "voice": voice, "variant": v,
                                 "secs": len(variants["tight"]) / rate})
    (out / "manifest.json").write_text(json.dumps(manifest, indent=1))
    print(f"{len(manifest)} clips → {out}")


def make_engine(name: str):
    from backend import voice

    if name == "whisper-old":
        class Old(voice.FasterWhisperSTT):
            def transcribe(self, path):
                segs, _ = self._load().transcribe(str(path), language="en", beam_size=1, vad_filter=True)
                return " ".join(s.text.strip() for s in segs).strip()
        return Old("small.en")
    if name.startswith("whisper"):
        _, _, model = name.partition(":")
        return voice.FasterWhisperSTT(model or voice.WHISPER_MODEL)
    if name.startswith("parakeet"):
        _, _, model = name.partition(":")
        return voice.ParakeetSTT(model or voice.PARAKEET_MODEL)
    if name.startswith("qwen3"):  # eval-only: torch CPU, not a shipped engine
        import torch
        from qwen_asr import Qwen3ASRModel

        _, _, model = name.partition(":")
        torch.set_num_threads(voice.CPU_THREADS)
        m = Qwen3ASRModel.from_pretrained(model or "Qwen/Qwen3-ASR-1.7B", dtype=torch.float32,
                                          device_map="cpu", max_new_tokens=64)

        class Q:
            def transcribe(self, path):
                x = voice.prepare_clip(voice.load_clip(path))
                if x is None:
                    return ""
                return voice.clean_transcript(m.transcribe(audio=(x, voice.STT_RATE), language="English")[0].text)
        return Q()
    raise SystemExit(f"unknown engine {name}")


def run(clips: Path, engine: str, variants: list[str] | None, out_json: Path | None) -> dict:
    manifest = json.loads((clips / "manifest.json").read_text())
    if variants:
        manifest = [m for m in manifest if m["variant"] in variants]
    eng = make_engine(engine)
    t = time.monotonic()
    eng.transcribe(clips / manifest[0]["file"])  # load + warm
    load_s = time.monotonic() - t
    per_var: dict[str, list[int]] = {}
    lat: list[float] = []
    rows = []
    for m in manifest:
        t = time.monotonic()
        hyp = eng.transcribe(clips / m["file"])
        dt = time.monotonic() - t
        e, n = wer(m["text"], hyp)
        acc = per_var.setdefault(m["variant"], [0, 0])
        acc[0] += e
        acc[1] += n
        if m["secs"] <= 3.2:
            lat.append(dt)
        rows.append({**m, "hyp": hyp, "err": e, "secs_stt": round(dt, 3)})
    tot_e = sum(v[0] for v in per_var.values())
    tot_n = sum(v[1] for v in per_var.values())
    res = {
        "engine": engine,
        "word_acc": round(1 - tot_e / tot_n, 4),
        "by_variant": {k: round(1 - v[0] / v[1], 4) for k, v in per_var.items()},
        "hello_hyps": sorted({r["hyp"] for r in rows if r["text"] == "hello"}),
        "lat_short_p50": round(statistics.median(lat), 3) if lat else None,
        "lat_short_max": round(max(lat), 3) if lat else None,
        "load_s": round(load_s, 2),
        "clips": len(rows),
    }
    print(json.dumps(res, indent=1))
    if out_json:
        out_json.write_text(json.dumps({"summary": res, "rows": rows}, indent=1))
    return res


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("gen")
    g.add_argument("--out", type=Path, required=True)
    g.add_argument("--kokoro-dir", type=Path, default=Path.home() / ".cache/alice-console/voice/kokoro")
    r = sub.add_parser("run")
    r.add_argument("--clips", type=Path, required=True)
    r.add_argument("--engine", required=True)
    r.add_argument("--variants", nargs="*")
    r.add_argument("--json", type=Path)
    a = ap.parse_args()
    if a.cmd == "gen":
        gen(a.out, a.kokoro_dir)
    else:
        run(a.clips, a.engine, a.variants, a.json)


if __name__ == "__main__":
    main()
