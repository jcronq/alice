"""The GPU model in its own process (spawned by server.py, killed on idle).

    python worker.py sepformer

A separate process makes "unload" exact: killing it gives every byte of
VRAM back, which matters on a card shared with test ComfyUI.

Protocol: one JSON request per stdin line; JSON lines back on the
original stdout (libraries' prints are pushed to stderr → journal):

    → {"ready": true, "sr": 8000, "load_s": 4.1}                  once, after load
    ← {"op": "separate", "path": "/tmp/x.wav"}
    → {"done": true, "sr": 8000, "stems": ["<b64 wav>", "<b64 wav>"], "gen_s": 0.2}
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


ENGINES = {"sepformer": SepFormer}


def main() -> None:
    t0 = time.perf_counter()
    m = ENGINES[sys.argv[1]]()
    emit({"ready": True, "sr": m.sr, "load_s": round(time.perf_counter() - t0, 2)})
    for line in sys.stdin:
        try:
            req = json.loads(line)
            if req.get("op") != "separate":
                emit({"error": "unknown op"})
                continue
            t = time.perf_counter()
            stems = m.separate(req["path"])
            emit({"done": True, "sr": m.sr, "gen_s": round(time.perf_counter() - t, 3),
                  "stems": [base64.b64encode(s).decode() for s in stems]})
        except Exception as e:  # keep the model loaded; report and carry on
            import torch

            oom = isinstance(e, torch.cuda.OutOfMemoryError)
            if oom:
                torch.cuda.empty_cache()
            emit({"error": f"{type(e).__name__}: {e}"[:300], "oom": oom})


if __name__ == "__main__":
    main()
