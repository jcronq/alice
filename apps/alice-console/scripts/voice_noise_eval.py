#!/usr/bin/env python3
"""Noise / squeal / endpointing eval for console voice (CPU only).

    voice_noise_eval.py --kokoro-dir DIR --parakeet-dir DIR --vad-dir DIR \
        --speaker-dir DIR --spk-clips /tmp/spk-clips [--json out.json]

``--spk-clips`` is ``speaker_eval.py gen`` output (Kokoro voices reading the
enrollment prompts + test sentences).

1. **Silero gate** (backend/vad.py): speech seconds found in Kokoro speech
   (clean, white noise at SNR 10 and 0 dB, a squeal laid over it) vs
   synthetic baby squeals (gliding, warbling 900-2200 Hz harmonics),
   laughter-like bursts and plain noise. Pass = speech kept, non-speech
   gated (< vad.MIN_SPEECH_S).
2. **Parakeet on non-speech** without the gate: how often it invents words.
3. **Endpointing** (chat-helpers.js ``awaitsMore``, run under node): Parakeet
   transcripts of cut-off phrases ("Turn on the lights and", "…you can uh")
   vs complete ones. Recall on cut-offs, false-positive rate on complete.
4. **Speaker ID under noise** (backend/speaker.py): clean enrollment, test
   clips at SNR 10 dB and with a squeal overlay; EER + FAR/FRR at THRESHOLD.

Synthetic noise and squeals are a proxy for a real baby / TV / laughter;
the clip log (backend/clips.py) is where real ones get checked.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
REPO = Path(__file__).resolve().parents[3]

PARTIAL = ["Yeah, uh", "Yeah, uh, another idea", "if it's an unknown person then you can uh",
           "So I was thinking that maybe we could", "Turn on the lights and", "I want to check the, um",
           "but then", "and also the", "Can you, um", "Remind me to", "What about the"]
COMPLETE = ["Turn off the kitchen lights.", "What time is it?", "Yeah, that sounds good.",
            "No, it was fine. I just needed to hear it again.", "Add milk to the list.", "Okay, thanks.",
            "Lock the front door please.", "That's all for now.", "Play some jazz in the kitchen.",
            "How long until dinner?"]
SPEECH = "Remind me to call the pharmacy tomorrow morning."
VOICES = ["am_michael", "af_heart", "bf_emma", "bm_george", "af_nicole", "am_adam"]


def main() -> None:
    import numpy as np
    import onnx_asr
    from kokoro_onnx import Kokoro

    from backend import speaker, vad

    ap = argparse.ArgumentParser()
    for k in ("kokoro-dir", "parakeet-dir", "vad-dir", "speaker-dir", "spk-clips"):
        ap.add_argument("--" + k, required=True)
    ap.add_argument("--json")
    a = ap.parse_args()
    R = 16000
    rng = np.random.default_rng(0)
    K = Kokoro(f"{a.kokoro_dir}/kokoro-v1.0.onnx", f"{a.kokoro_dir}/voices-v1.0.bin")
    asr = onnx_asr.load_model("nemo-parakeet-tdt-0.6b-v3", a.parakeet_dir, quantization="int8")
    V = vad.SileroVAD(Path(a.vad_dir))

    def synth(t, v):
        x, r = K.create(t, voice=v, speed=1.0, lang="en-gb" if v[0] == "b" else "en-us")
        tt = np.arange(0, len(x) * R / r) * r / R
        return np.interp(tt, np.arange(len(x)), x).astype("float32")

    def stt(x):
        pad = np.zeros(R // 2, "float32")
        return asr.recognize(np.concatenate([pad, x, pad]), sample_rate=R)

    def squeal(sec, f0):
        t = np.arange(int(sec * R)) / R
        f = f0 * (1 + 0.5 * np.sin(2 * np.pi * 2.5 * t) + 0.3 * t)
        ph = 2 * np.pi * np.cumsum(f) / R
        env = np.minimum(1, t / 0.05) * np.minimum(1, (sec - t) / 0.1) * (0.6 + 0.4 * np.sin(2 * np.pi * 6 * t) ** 2)
        return (0.3 * env * (np.sin(ph) + 0.5 * np.sin(2 * ph) + 0.25 * np.sin(3 * ph))).astype("float32")

    def laugh(sec):
        t = np.arange(int(sec * R)) / R
        bursts = (np.sin(2 * np.pi * 5 * t) > 0.3).astype("float32")
        ph = 2 * np.pi * np.cumsum(300 + 80 * np.sin(2 * np.pi * 5 * t)) / R
        return (0.25 * bursts * (np.sin(ph) + 0.4 * rng.standard_normal(len(t)))).astype("float32")

    def with_noise(x, snr_db):
        return x + (float(np.std(x)) / 10 ** (snr_db / 20) * rng.standard_normal(len(x))).astype("float32")

    def with_squeal(x):
        s = squeal(1.0, 1400)
        o = np.zeros_like(x)
        at = min(R, max(0, len(x) - len(s)))
        o[at:at + len(s)] = s[: len(x) - at]
        return x + o

    def speech_s(x):
        return round(sum(b - a for a, b in V.segments(x)), 2)

    rep: dict = {"min_speech_s": vad.MIN_SPEECH_S}
    # 1 + 2: gate and Parakeet on non-speech
    speech_rows, nonspeech_rows = [], []
    for v in VOICES:
        x = synth(SPEECH, v)
        for name, y in (("clean", x), ("snr10", with_noise(x, 10)), ("snr0", with_noise(x, 0)),
                        ("squeal_overlay", with_squeal(x))):
            sp = speech_s(y)
            speech_rows.append({"voice": v, "cond": name, "speech_s": sp, "kept": sp >= vad.MIN_SPEECH_S})
    non = {f"squeal_{f}": squeal(1.5, f) for f in (700, 900, 1200, 1400, 1800, 2200, 3000)}
    non |= {f"squeal_short_{f}": squeal(0.5, f) for f in (1000, 2000)}
    non |= {"squeal_x3": np.concatenate([squeal(0.6, 1500), np.zeros(R // 3, "float32")] * 3),
            "laugh_1s": laugh(1.0), "laugh_2s": laugh(2.0),
            "noise_low": (0.02 * rng.standard_normal(2 * R)).astype("float32"),
            "noise_high": (0.15 * rng.standard_normal(2 * R)).astype("float32")}
    for name, y in non.items():
        sp = speech_s(y)
        nonspeech_rows.append({"clip": name, "speech_s": sp, "gated": sp < vad.MIN_SPEECH_S, "stt_ungated": stt(y)})
    rep["gate"] = {
        "speech_kept": f"{sum(r['kept'] for r in speech_rows)}/{len(speech_rows)}",
        "speech_dropped": [r for r in speech_rows if not r["kept"]],
        "nonspeech_gated": f"{sum(r['gated'] for r in nonspeech_rows)}/{len(nonspeech_rows)}",
        "nonspeech_leaked": [r for r in nonspeech_rows if not r["gated"]],
        "parakeet_ungated_invented_words": f"{sum(bool(r['stt_ungated'].strip()) for r in nonspeech_rows)}/{len(nonspeech_rows)}",
        "parakeet_ungated_examples": sorted({r["stt_ungated"] for r in nonspeech_rows if r["stt_ungated"].strip()})[:8],
    }
    # 3: endpointing (the real JS rule)
    texts = {"partial": [], "complete": []}
    for v in VOICES[:4]:
        texts["partial"] += [stt(synth(t, v)) for t in PARTIAL]
        texts["complete"] += [stt(synth(t, v)) for t in COMPLETE]
    with tempfile.TemporaryDirectory() as td:
        js = Path(td) / "e.mjs"
        mod = (REPO / "web_components/alice_chat/src/chat-helpers.js").as_uri()
        js.write_text(f"import * as ux from {json.dumps(mod)};\n"
                      f"const T = {json.dumps(texts)};\n"
                      "console.log(JSON.stringify({p: T.partial.map(ux.awaitsMore), c: T.complete.map(ux.awaitsMore)}));")
        flags = json.loads(subprocess.run(["node", str(js)], capture_output=True, text=True, check=True).stdout)
    rep["endpointing"] = {
        "cutoff_recall": f"{sum(flags['p'])}/{len(flags['p'])}",
        "complete_false_positive": f"{sum(flags['c'])}/{len(flags['c'])}",
        "missed_cutoffs": [t for t, f in zip(texts["partial"], flags["p"]) if not f],
        "false_positives": [t for t, f in zip(texts["complete"], flags["c"]) if f],
    }
    # 4: speaker ID under noise
    emb = speaker.SherpaEmbedder(Path(a.speaker_dir))
    clips = Path(a.spk_clips)
    voices = sorted({p.name.split("__")[0] for p in clips.glob("*.wav")})
    cent, tests = {}, {}
    for v in voices:
        cent[v] = speaker._unit(np.mean([emb.embed(speaker.decode(clips / f"{v}__enroll{i}.wav"))
                                         for i in range(len(speaker.PROMPTS))], axis=0))
        tests[v] = [speaker.decode(p) for p in sorted(clips.glob(f"{v}__test*.wav"))]
    from speaker_eval import eer

    for cond, f in (("snr10", lambda x: with_noise(x, 10)), ("squeal_overlay", with_squeal)):
        gen, imp = [], []
        for v in voices:
            for x in tests[v]:
                y = f(x)
                if speaker.speech_seconds(y) < speaker.MIN_SPEECH_S:
                    continue
                e = emb.embed(y)
                for tgt in voices:
                    (gen if tgt == v else imp).append(float(np.dot(e, cent[tgt])))
        e_, t_ = eer(gen, imp)
        rep[f"speaker_{cond}"] = {
            "genuine": len(gen), "impostor": len(imp), "eer": round(e_, 4), "eer_threshold": round(t_, 3),
            "far_at_shipped": round(sum(s >= speaker.THRESHOLD for s in imp) / len(imp), 4),
            "frr_at_shipped": round(sum(s < speaker.THRESHOLD for s in gen) / len(gen), 4)}
    print(json.dumps(rep, indent=2))
    if a.json:
        Path(a.json).write_text(json.dumps(rep, indent=2))


if __name__ == "__main__":
    main()
