"""The GPU model in its own process (spawned by server.py, killed on idle).

    python worker.py sepformer | ser

A separate process makes "unload" exact: killing it gives every byte of
VRAM back, which matters on a card shared with test ComfyUI.

Protocol: one JSON request per stdin line; JSON lines back on the
original stdout (libraries' prints are pushed to stderr → journal):

    → {"ready": true, "sr": 8000, "load_s": 4.1}                  once, after load
    ← {"op": "separate", "path": "/tmp/x.wav"}
    → {"done": true, "sr": 8000, "stems": ["<b64 wav>", "<b64 wav>"], "gen_s": 0.2}
    ← {"op": "emotion", "path": "/tmp/x.wav", "segments": [[0.0, 1.2], ...]}
    → {"done": true, "sr": 16000, "scores": [{"a":…, "v":…, "d":…} | null, ...], "gen_s": 0.1}
    → {"error": "...", "oom": false}                               on failure
"""
from __future__ import annotations

import base64
import io
import json
import os
import sys
import time
import wave

_OUT = os.fdopen(os.dup(1), "w", buffering=1)
os.dup2(2, 1)  # anything a library prints goes to the journal, not the protocol

MODEL_DIR = os.path.expanduser(os.environ.get("ALICE_VOICE_MODELS", "~/alice-voice/models"))


def emit(obj: dict) -> None:
    _OUT.write(json.dumps(obj) + "\n")
    _OUT.flush()


def wav_bytes(x, sr: int) -> bytes:
    import numpy as np

    pcm = (np.clip(np.asarray(x, dtype="float32").reshape(-1), -1.0, 1.0) * 32767).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.tobytes())
    return buf.getvalue()


class SepFormer:
    """SpeechBrain SepFormer trained on WSJ0-2mix: 2 speakers, 8 kHz."""

    REPO = "speechbrain/sepformer-wsj02mix"
    SR = 8000

    def __init__(self) -> None:
        from speechbrain.inference.separation import SepformerSeparation

        self.m = SepformerSeparation.from_hparams(
            source=self.REPO, savedir=os.path.join(MODEL_DIR, "sepformer-wsj02mix"),
            run_opts={"device": "cuda"})
        self.sr = self.SR

    def separate(self, path: str) -> list[bytes]:
        import soundfile as sf
        import torch
        import torchaudio.functional as F

        x, sr = sf.read(path, dtype="float32", always_2d=True)
        mix = torch.from_numpy(x.mean(axis=1)).unsqueeze(0)
        if sr != self.SR:
            mix = F.resample(mix, sr, self.SR)
        with torch.inference_mode():
            est = self.m.separate_batch(mix.to("cuda"))  # [1, T, 2]
        stems = []
        for i in range(est.shape[-1]):
            s = est[0, :, i].float().cpu()
            s = s / max(float(s.abs().max()), 1e-6) * 0.9  # SepFormer output is unscaled
            stems.append(wav_bytes(s.numpy(), self.SR))
        return stems


class SER:
    """Dimensional speech emotion: audeering wav2vec2-large-robust-12-ft-
    emotion-msp-dim (CC-BY-NC-SA-4.0: personal / non-commercial use).
    16 kHz in; arousal, dominance, valence out (~0-1). fp16 on the GPU."""

    REPO = "audeering/wav2vec2-large-robust-12-ft-emotion-msp-dim"
    SR = 16000
    MIN_S = 0.4

    def __init__(self) -> None:
        import torch
        import torch.nn as nn
        from transformers import Wav2Vec2FeatureExtractor
        from transformers.models.wav2vec2.modeling_wav2vec2 import (
            Wav2Vec2Model, Wav2Vec2PreTrainedModel)

        class RegressionHead(nn.Module):
            def __init__(self, config):
                super().__init__()
                self.dense = nn.Linear(config.hidden_size, config.hidden_size)
                self.dropout = nn.Dropout(config.final_dropout)
                self.out_proj = nn.Linear(config.hidden_size, config.num_labels)

            def forward(self, x):
                x = self.dropout(x)
                x = torch.tanh(self.dense(x))
                return self.out_proj(self.dropout(x))

        class EmotionModel(Wav2Vec2PreTrainedModel):
            def __init__(self, config):
                super().__init__(config)
                self.config = config
                self.wav2vec2 = Wav2Vec2Model(config)
                self.classifier = RegressionHead(config)
                self.init_weights()

            def forward(self, input_values):
                h = self.wav2vec2(input_values)[0]
                return self.classifier(torch.mean(h, dim=1))

        cache = os.path.join(MODEL_DIR, "ser")
        self.proc = Wav2Vec2FeatureExtractor.from_pretrained(self.REPO, cache_dir=cache)
        self.m = EmotionModel.from_pretrained(self.REPO, cache_dir=cache).to("cuda").half().eval()
        self.sr = self.SR

    def emotion(self, path: str, segments: list) -> list:
        import numpy as np
        import soundfile as sf
        import torch
        import torchaudio.functional as F

        x, sr = sf.read(path, dtype="float32", always_2d=True)
        y = torch.from_numpy(x.mean(axis=1))
        if sr != self.SR:
            y = F.resample(y.unsqueeze(0), sr, self.SR)[0]
        y = y.numpy()
        segs = segments or [[0.0, len(y) / self.SR]]
        out = []
        for a, b in segs[:16]:
            s = y[max(0, int(float(a) * self.SR)):max(0, int(float(b) * self.SR))]
            if len(s) < self.MIN_S * self.SR:
                out.append(None)
                continue
            iv = self.proc(s, sampling_rate=self.SR, return_tensors="np")["input_values"]
            with torch.inference_mode():
                adv = self.m(torch.from_numpy(np.asarray(iv)).to("cuda").half())[0].float().cpu().tolist()
            out.append({"a": round(adv[0], 3), "d": round(adv[1], 3), "v": round(adv[2], 3)})
        return out


ENGINES = {"sepformer": SepFormer, "ser": SER}


def main() -> None:
    t0 = time.perf_counter()
    m = ENGINES[sys.argv[1]]()
    emit({"ready": True, "sr": m.sr, "load_s": round(time.perf_counter() - t0, 2)})
    for line in sys.stdin:
        try:
            req = json.loads(line)
            t = time.perf_counter()
            if req.get("op") == "separate" and hasattr(m, "separate"):
                stems = m.separate(req["path"])
                emit({"done": True, "sr": m.sr, "gen_s": round(time.perf_counter() - t, 3),
                      "stems": [base64.b64encode(s).decode() for s in stems]})
            elif req.get("op") == "emotion" and hasattr(m, "emotion"):
                scores = m.emotion(req["path"], req.get("segments") or [])
                emit({"done": True, "sr": m.sr, "gen_s": round(time.perf_counter() - t, 3),
                      "scores": scores})
            else:
                emit({"error": "unknown op"})
        except Exception as e:  # keep the model loaded; report and carry on
            import torch

            oom = isinstance(e, torch.cuda.OutOfMemoryError)
            if oom:
                torch.cuda.empty_cache()
            emit({"error": f"{type(e).__name__}: {e}"[:300], "oom": oom})


if __name__ == "__main__":
    main()
