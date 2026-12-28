"""Server-side speech check for voice clips: Silero VAD (MIT) via sherpa-onnx.

The browser's energy VAD decides when Jason starts and stops; it can't tell
a word from a baby's squeal, laughter or the TV. Parakeet makes words out
of those ("Yeah, yeah, yeah, yeah." from a squeal, in scripts/voice_noise_eval.py).
So before STT every clip goes through Silero:

  * less than MIN_SPEECH_S of speech → noise: no STT, no message
  * otherwise the clip is trimmed to Silero's speech segments (± PAD_S),
    so a squeal in the middle of a sentence never reaches the recogniser

CPU, 1 thread, ~15-35 ms per clip. Model (~0.6 MB) downloads once into
``ALICE_CONSOLE_VOICE_DIR/vad/`` and is sha256-checked.
"""
from __future__ import annotations

import hashlib
import logging
import threading
from pathlib import Path
from typing import Any

log = logging.getLogger("alice-console.vad")

RATE = 16000
MODEL_NAME = "silero_vad.onnx"
MODEL_URL = "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/silero_vad.onnx"
MODEL_SHA256 = "9e2449e1087496d8d4caba907f23e0bd3f78d91fa552479bb9c23ac09cbb1fd6"
MIN_SPEECH_S = 0.3   # less than this much speech in a clip = not a message
PAD_S = 0.3          # kept around each speech segment when trimming
# Silero speech probability. 0.2, not the usual 0.5: on Kokoro speech at SNR 10/0 dB
# 0.5 lost real words (a breathy voice), 0.2 kept 72/72 and still let 0/13
# squeal / laugh / noise clips through (scripts/voice_noise_eval.py).
THRESHOLD = 0.2


class SileroVAD:
    def __init__(self, model_dir: Path) -> None:
        self._dir = model_dir
        self._cfg = None
        self._net = None
        self._lock = threading.Lock()

    def _load(self):
        with self._lock:
            if self._cfg is None:
                import sherpa_onnx

                path = self._dir / MODEL_NAME
                if not path.exists():
                    from .voice import _fetch

                    log.info("vad: downloading %s", MODEL_NAME)
                    _fetch(MODEL_URL, path)
                h = hashlib.sha256(path.read_bytes()).hexdigest()
                if h != MODEL_SHA256:
                    path.unlink(missing_ok=True)
                    raise RuntimeError(f"vad model checksum mismatch ({h[:12]})")
                cfg = sherpa_onnx.VadModelConfig()
                cfg.silero_vad.model = str(path)
                cfg.silero_vad.threshold = THRESHOLD
                cfg.silero_vad.min_silence_duration = 0.25
                cfg.silero_vad.min_speech_duration = 0.1
                cfg.sample_rate = RATE
                cfg.num_threads = 1
                cfg.provider = "cpu"
                self._cfg = cfg
        return self._cfg

    def segments(self, x) -> list[tuple[float, float]]:
        import numpy as np
        import sherpa_onnx

        cfg = self._load()
        x = np.asarray(x, dtype="float32")
        # A detector per clip: the stateful model must not carry one clip's
        # context into the next (and clips may be checked concurrently).
        vad = sherpa_onnx.VoiceActivityDetector(cfg, buffer_size_in_seconds=max(30, len(x) / RATE + 2))
        w = cfg.silero_vad.window_size
        for i in range(0, len(x) - w + 1, w):
            vad.accept_waveform(x[i:i + w])
        vad.flush()
        out = []
        while not vad.empty():
            seg = vad.front
            out.append((seg.start / RATE, (seg.start + len(seg.samples)) / RATE))
            vad.pop()
        return out


    def stream(self):
        """For sound as it comes: 512 samples (16 kHz, float32) → how likely
        they are a voice. Keeps the state of its one stream; under a millisecond."""
        import numpy as np
        import onnxruntime as rt

        self._load()                      # there, and the right file
        if self._net is None:
            so = rt.SessionOptions()
            so.intra_op_num_threads = so.inter_op_num_threads = 1
            self._net = rt.InferenceSession(str(self._dir / MODEL_NAME), so, providers=["CPUExecutionProvider"])
        h = c = np.zeros((2, 1, 64), "float32")

        def step(x) -> float:
            nonlocal h, c
            p, h, c = self._net.run(None, {"x": np.asarray(x, "float32")[None], "h": h, "c": c})
            return float(p[0, 0])

        return step


class FakeVAD:
    """Tests / browser passes: 30 ms energy frames (no model). Stands in for
    Silero's squeal rejection: a clip whose spectral centroid is above
    FAKE_SQUEAL_HZ is not speech."""

    FAKE_SQUEAL_HZ = 2500

    def stream(self):
        return lambda x: float(bool(self.segments(x)))

    def segments(self, x) -> list[tuple[float, float]]:
        import numpy as np

        x = np.asarray(x, dtype="float32")
        f = RATE * 30 // 1000
        n = len(x) // f
        if n == 0:
            return []
        fr = x[: n * f].reshape(n, f)
        rms = np.sqrt((fr ** 2).mean(axis=1))
        spec = np.abs(np.fft.rfft(fr, axis=1))
        freqs = np.fft.rfftfreq(f, 1 / RATE)
        cent = (spec * freqs).sum(axis=1) / np.maximum(spec.sum(axis=1), 1e-9)
        on = (rms > max(0.001, float(rms.max()) * 0.1)) & (cent <= self.FAKE_SQUEAL_HZ)
        out, start = [], None
        for i, v in enumerate(list(on) + [False]):
            if v and start is None:
                start = i
            elif not v and start is not None:
                out.append((start * 0.03, i * 0.03))
                start = None
        return out


_VAD: dict[str, Any] = {}


def vad():
    from . import voice

    if voice.VOICE_BACKEND == "off":
        return None
    if "v" not in _VAD:
        _VAD["v"] = FakeVAD() if voice.VOICE_BACKEND == "fake" else SileroVAD(voice.VOICE_DIR / "vad")
    return _VAD["v"]


def analyze(x) -> dict[str, Any]:
    """→ {speech_s, segments, noise} for a 16 kHz clip."""
    v = vad()
    segs = v.segments(x) if v is not None else []
    sp = round(sum(b - a for a, b in segs), 2)
    return {"speech_s": sp, "segments": [(round(a, 2), round(b, 2)) for a, b in segs],
            "noise": sp < MIN_SPEECH_S}


def speech_after(segments: list[tuple[float, float]], t: float) -> float:
    """Seconds of speech at or after ``t`` (where a resumed utterance begins)."""
    return round(sum(max(0.0, b - max(a, t)) for a, b in segments), 2)


def kept_spans(n: int, segments: list[tuple[float, float]], pad: float = PAD_S) -> list[list[int]]:
    """The sample ranges ``trim`` keeps of an ``n``-sample clip."""
    spans: list[list[int]] = []
    for a, b in segments:
        s, e = max(0, int((a - pad) * RATE)), min(n, int((b + pad) * RATE))
        if spans and s <= spans[-1][1]:
            spans[-1][1] = max(spans[-1][1], e)
        else:
            spans.append([s, e])
    return spans


def trim(x, segments: list[tuple[float, float]], pad: float = PAD_S):
    """Keep only the speech segments (± pad, overlapping spans merged)."""
    import numpy as np

    x = np.asarray(x, dtype="float32")
    if not segments:
        return x
    return np.concatenate([x[s:e] for s, e in kept_spans(len(x), segments, pad)])


def to_trimmed(t: float, spans: list[list[int]] | None) -> float:
    """A time in the original clip → the same moment in the trimmed clip
    (a time inside a cut-out stretch → the join where it was cut)."""
    if not spans:
        return t
    off = 0.0
    for s, e in spans:
        a, b = s / RATE, e / RATE
        if t < a:
            return round(off, 3)
        if t < b:
            return round(off + t - a, 3)
        off += b - a
    return round(off, 3)
