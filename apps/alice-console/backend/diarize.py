"""Who spoke when inside one voice clip → per-word speaker tags.

A clip can hold more than one person ("Turn off the lights." "And the fan!").
One whole-clip verdict would credit Katie's words to Jason, so for clips over
MIN_CLIP_S of audio (or whose speaker score is ambiguous, ``probably:<name>``)
the console also runs speaker diarization:

  1. **Segmentation**: sherpa-onnx OfflineSpeakerDiarization with pyannote
     segmentation-3.0 (MIT, 5.7 MB ONNX) + the same ERes2Net embedding model
     speaker.py uses, fast clustering (threshold CLUSTER_THRESHOLD, number of
     speakers NOT forced), min_duration_on 0.3 s / min_duration_off 0.5 s.
     → segments (start, end, local speaker). Ends are clamped to the clip.
  2. **Matching**: each local speaker's audio (its segments minus overlapped
     regions) is embedded with speaker.py and scored against the enrolled
     voiceprints with the usual length-dependent rule (``speaker.decide``).
  3. **Words**: Parakeet's word timestamps (onnx-asr ``with_timestamps()``)
     go to the segment they overlap most. A word that is mostly inside a
     region where two different voices overlap is tagged **overlapping**:
     no guess at whose it was.

When the clip turns out to hold more than one person the message becomes
per-speaker lines ("Jason: … / Katie: …"), built here on the server, and the
row's speaker is ``multiple``. A single voice changes nothing.

Overlapped words can be recovered by speech separation on the GPU box
(``SEPARATE_OVERLAPS``, backend/gpu_voice.py; see ``separate_overlaps``):
each overlapped stretch becomes one line per voice, marked "(overlapping)".
Without it (Bazzite, busy, unreachable, over budget) they stay "overlapping".

sherpa-onnx gotchas (diar-research): one OfflineSpeakerDiarization instance
is not safe across threads (one instance + a lock here), it stops every other
thread of its process while it works (so it has its own), input must be 16 kHz
mono float32, and segment ends can run past the clip (clamped).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger("alice-console.diarize")

RATE = 16000
SEG_MODEL_NAME = "pyannote-segmentation-3-0.onnx"
SEG_MODEL_URL = ("https://huggingface.co/csukuangfj/sherpa-onnx-pyannote-segmentation-3-0/"
                 "resolve/main/model.onnx")
SEG_MODEL_SHA256 = "220ad67ca923bef2fa91f2390c786097bf305bceb5e261d4af67b38e938e1079"
THREADS = 2
CLUSTER_THRESHOLD = 0.5
MIN_DURATION_ON = 0.3
MIN_DURATION_OFF = 0.5
MIN_CLIP_S = 2.0          # diarize clips longer than this (or ambiguous ones)
OVERLAP_WORD_FRAC = 0.5   # a word at least this much inside an overlap = "overlapping"
MIN_WORD_S = 0.08
OVERLAPPING = "overlapping"

# Overlapped words → GPU speech separation (backend/gpu_voice.py, aimax1 only:
# hosts without ALICE_CONSOLE_GPU_VOICE_URL skip it). The overlapped region
# is cut out, split into two voices, and each is transcribed and identified
# on its own. Busy / unreachable / slower than SEPARATE_BUDGET_S → the words
# stay tagged "overlapping".
SEPARATE_OVERLAPS = True
SEPARATE_BUDGET_S = 2.0
SEPARATE_PAD_S = 0.15     # context either side of the overlapped words
MAX_SEPARATIONS = 2       # per clip


# ─── segmenters ──────────────────────────────────────────────────────────


class SherpaDiarizer:
    """In a process of its own. ``OfflineSpeakerDiarization.process`` keeps Python's lock for as long as it
    works, some 5 s for 25 s of speech: in the console's own process nothing else ran meanwhile, no words for
    whoever was talking, no page, no answer (2026-12-30: a phone took that for a dead line, sent everything
    again, and so on without end)."""

    TIMEOUT_S = 60.0       # for a clip of MAX_STREAM_S on a busy machine; then the message goes out without
    #: All it gets of the console's environment, which holds keys.
    ENV = ("PATH", "HOME", "LANG", "LD_LIBRARY_PATH", "PYTHONPATH", "TMPDIR")

    def __init__(self, model_dir: Path, emb_model: Path) -> None:
        self._dir = model_dir
        self._emb_model = emb_model
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()   # one clip at a time

    def _start(self) -> subprocess.Popen:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        path = self._dir / SEG_MODEL_NAME
        if not path.exists():
            from .voice import _fetch

            log.info("diarize: downloading %s", SEG_MODEL_NAME)
            _fetch(SEG_MODEL_URL, path)
        h = hashlib.sha256(path.read_bytes()).hexdigest()
        if h != SEG_MODEL_SHA256:
            path.unlink(missing_ok=True)
            raise RuntimeError(f"segmentation model checksum mismatch ({h[:12]})")
        if not self._emb_model.exists():
            raise RuntimeError("speaker model not downloaded yet")
        self._proc = subprocess.Popen(
            [sys.executable, "-m", "backend.diarize", str(path), str(self._emb_model)],
            cwd=Path(__file__).resolve().parents[1], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            env={k: os.environ[k] for k in self.ENV if k in os.environ})
        return self._proc

    def _stop(self) -> None:
        p, self._proc = self._proc, None
        if p is not None:
            p.kill()
            p.wait()
            p.stdin.close()
            p.stdout.close()

    def _ask(self, samples: bytes) -> list[Any]:
        p = self._start()
        late = threading.Timer(self.TIMEOUT_S, p.kill)
        late.start()
        try:
            p.stdin.write(struct.pack("<I", len(samples)) + samples)
            p.stdin.flush()
            line = p.stdout.readline()
            if not line:
                raise RuntimeError("the diarization process is gone")
            return json.loads(line)
        except Exception:
            self._stop()                # the next clip gets a new one
            raise
        finally:
            late.cancel()

    def load(self) -> None:
        with self._lock:
            self._ask(b"")

    def segments(self, x) -> list[tuple[float, float, int]]:
        import numpy as np

        with self._lock:
            return [(float(a), float(b), int(s)) for a, b, s in
                    self._ask(np.ascontiguousarray(x, dtype="<f4").tobytes())]


def _serve(seg_model: str, emb_model: str) -> None:
    """The process of ``SherpaDiarizer``: samples in (length in bytes, then float32), a line of JSON out.
    Over when the console is: its end of the pipe closes."""
    import numpy as np
    import sherpa_onnx

    out = os.fdopen(os.dup(1), "w")
    os.dup2(2, 1)                       # whatever the library prints doesn't get between the answers
    cfg = sherpa_onnx.OfflineSpeakerDiarizationConfig(
        segmentation=sherpa_onnx.OfflineSpeakerSegmentationModelConfig(
            pyannote=sherpa_onnx.OfflineSpeakerSegmentationPyannoteModelConfig(model=seg_model),
            num_threads=THREADS, provider="cpu"),
        embedding=sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=emb_model, num_threads=THREADS, provider="cpu"),
        clustering=sherpa_onnx.FastClusteringConfig(num_clusters=-1, threshold=CLUSTER_THRESHOLD),
        min_duration_on=MIN_DURATION_ON, min_duration_off=MIN_DURATION_OFF)
    if not cfg.validate():
        raise RuntimeError("diarization config invalid")
    sd = sherpa_onnx.OfflineSpeakerDiarization(cfg)
    if sd.sample_rate != RATE:
        raise RuntimeError(f"diarization wants {sd.sample_rate} Hz")
    while len(head := sys.stdin.buffer.read(4)) == 4:
        n = struct.unpack("<I", head)[0]
        x = np.frombuffer(sys.stdin.buffer.read(n), dtype="<f4")
        res = sd.process(x).sort_by_start_time() if len(x) else []
        out.write(json.dumps([[float(s.start), float(s.end), int(s.speaker)] for s in res]) + "\n")
        out.flush()


class FakeDiarizer:
    """Tests / browser passes: each pitch is a person. 50 ms frames (only
    those within 12 dB of the loudest). A frame's pitch is its lowest strong
    peak (≥ half the loudest); another strong peak that isn't near a
    multiple of it is a second voice, so two summed tones overlap while one
    harmonic-rich, gliding voice stays one. Frame voices join a person within
    15 % of their pitch; runs under 0.25 s are dropped (min_duration_on
    stand-in)."""

    def segments(self, x) -> list[tuple[float, float, int]]:
        import numpy as np

        x = np.asarray(x, dtype="float32")
        f = RATE // 20
        n = len(x) // f
        if n == 0:
            return []
        raw = x[: n * f].reshape(n, f)
        spec = np.abs(np.fft.rfft(raw * np.hanning(f), axis=1))
        freqs = np.fft.rfftfreq(f, 1 / RATE)
        rms = np.sqrt((raw ** 2).mean(axis=1))
        loud = rms > max(0.01, float(rms.max()) * 0.25)
        pitches: list[float] = []
        frames: dict[int, list[int]] = {}
        for i in range(n):
            if not loud[i]:
                continue
            s = spec[i]
            top = float(s.max())
            strong = sorted(float(freqs[k]) for k in range(1, len(s) - 1)
                            if s[k] >= s[k - 1] and s[k] >= s[k + 1] and s[k] >= top / 2 and freqs[k] >= 60)
            here: list[float] = []
            for fk in strong:   # low to high
                # Only a voice's 2nd / 3rd harmonics are ever this strong.
                if not any(fk / v < 1.25 or (fk / v < 3.5 and abs(fk / v - round(fk / v)) < 0.2)
                           for v in here):
                    here.append(fk)
            for v in here:
                g = next((j for j, p in enumerate(pitches) if abs(v / p - 1) < 0.15), None)
                if g is None:
                    pitches.append(v)
                    g = len(pitches) - 1
                frames.setdefault(g, []).append(i)
        out = []
        for spk, fr in frames.items():
            start = prev = fr[0]
            for i in fr[1:] + [None]:
                if i is None or i > prev + 2:   # bridge one-frame gaps
                    if prev + 1 - start >= 5:   # runs under 0.25 s: edges, not a voice
                        out.append((start * 0.05, (prev + 1) * 0.05, spk))
                    if i is not None:
                        start = i
                if i is not None:
                    prev = i
        return sorted(out)


_D: dict[str, Any] = {}


def diarizer():
    from . import speaker as _speaker
    from . import voice

    if voice.VOICE_BACKEND == "off":
        return None
    if "d" not in _D:
        _D["d"] = FakeDiarizer() if voice.VOICE_BACKEND == "fake" else SherpaDiarizer(
            voice.VOICE_DIR / "diarize", voice.VOICE_DIR / "speaker" / _speaker.MODEL_NAME)
    return _D["d"]


# ─── interval helpers ────────────────────────────────────────────────────


def clamp(segs, dur: float) -> list[tuple[float, float, Any]]:
    """Segment ends past the clip (pyannote's last frame) → clip end."""
    out = []
    for a, b, s in segs:
        a, b = max(0.0, a), min(b, dur)
        if b > a:
            out.append((a, b, s))
    return out


def overlaps(segs) -> list[tuple[float, float]]:
    """Regions where segments of two different speakers overlap (merged)."""
    regs = []
    for i, (a1, b1, s1) in enumerate(segs):
        for a2, b2, s2 in segs[i + 1:]:
            if s1 != s2 and min(b1, b2) > max(a1, a2):
                regs.append((max(a1, a2), min(b1, b2)))
    regs.sort()
    merged: list[list[float]] = []
    for a, b in regs:
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return [(a, b) for a, b in merged]


def _minus(a: float, b: float, cut: list[tuple[float, float]]) -> list[tuple[float, float]]:
    parts = [(a, b)]
    for c, d in cut:
        nxt = []
        for x, y in parts:
            if d <= x or c >= y:
                nxt.append((x, y))
                continue
            if c > x:
                nxt.append((x, c))
            if d < y:
                nxt.append((d, y))
        parts = nxt
    return parts


def _ov(a: float, b: float, c: float, d: float) -> float:
    return max(0.0, min(b, d) - max(a, c))


# ─── the analysis ────────────────────────────────────────────────────────


def wanted(verdict: dict[str, Any] | None, dur_s: float) -> bool:
    """Diarize this clip? Only with speaker ID on, and for a long clip or an
    ambiguous verdict."""
    if not verdict or not verdict.get("id_on"):
        return False
    who = str(verdict.get("speaker") or "")
    return dur_s > MIN_CLIP_S or who.startswith("probably:")


def speakers(x, people: dict[str, Any]) -> dict[str, Any] | None:
    """Diarize a clip and name its voices → {segments, overlaps, labels, ms}.

    ``labels``: local speaker → {speaker, display, score?} where ``speaker``
    is an enrolled name, ``probably:<name>``, ``unknown`` or ``short`` (too
    little of that voice to tell). None when diarization isn't available."""
    import numpy as np

    from . import speaker as _speaker

    d = diarizer()
    emb_ = _speaker.embedder()
    if d is None or emb_ is None:
        return None
    x = np.asarray(x, dtype="float32")
    dur = len(x) / RATE
    t0 = time.perf_counter()
    segs = clamp(d.segments(x), dur)
    t_seg = time.perf_counter()
    local = sorted({s for _a, _b, s in segs})
    ovl = overlaps(segs)
    labels: dict[Any, dict[str, Any]] = {}
    if len(local) >= 2:
        for spk in local:
            pieces = [p for a, b, s in segs if s == spk for p in _minus(a, b, ovl)]
            audio = np.concatenate([x[int(a * RATE):int(b * RATE)] for a, b in pieces]) if pieces \
                else np.zeros(0, dtype="float32")
            sp = _speaker.speech_seconds(audio)
            scores = _speaker.score_all(emb_.embed(audio), people) if sp >= _speaker.MIN_SPEECH_S else {}
            who = _speaker.decide(scores, sp)
            lab: dict[str, Any] = {"speaker": who, "speech_s": sp}
            name = who.split(":", 1)[1] if who.startswith("probably:") else who
            if name in people:
                lab["display"] = people[name].get("display") or name.capitalize()
                lab["score"] = round(scores[name], 4)
            labels[spk] = lab
    elif local:
        labels[local[0]] = {"speaker": "same"}
    return {"segments": [(round(a, 3), round(b, 3), s) for a, b, s in segs],
            "overlaps": [(round(a, 3), round(b, 3)) for a, b in ovl], "labels": labels,
            "seg_ms": round((t_seg - t0) * 1000, 1),
            "ms": round((time.perf_counter() - t0) * 1000, 1)}


def _key(lab: dict[str, Any], spk: Any) -> str:
    """Two local speakers that are the same enrolled person are one voice;
    two unrecognized ones stay apart."""
    who = lab["speaker"]
    if who.startswith("probably:"):
        return who.split(":", 1)[1]
    if who in ("unknown", "short"):
        return f"{who}#{spk}"
    return who


def assign(words: list[tuple[str, float, float]], info: dict[str, Any]) -> list[dict[str, Any]] | None:
    """Words → per-speaker turns [{speaker, display, text}], or None when the
    clip holds one person (then the whole-clip verdict stands)."""
    labels = info.get("labels") or {}
    segs = info.get("segments") or []
    if len(labels) < 2 or not words or not segs:
        return None
    # Merge local speakers that are the same person; a "probably Jason" voice
    # next to a confident "Jason" one is Jason.
    keys = {spk: _key(lab, spk) for spk, lab in labels.items()}
    if len(set(keys.values())) < 2:
        return None
    best: dict[str, dict[str, Any]] = {}
    for spk, k in keys.items():
        lab = labels[spk]
        cur = best.get(k)
        if cur is None or (cur["speaker"].startswith("probably:") and not lab["speaker"].startswith("probably:")):
            best[k] = lab
    segs_k = [(a, b, keys[s]) for a, b, s in segs if s in keys]
    ovl = overlaps(segs_k)    # only overlaps between different people count
    tagged: list[tuple[str, str, float, float]] = []
    for w, s, e in words:
        e = max(e, s + MIN_WORD_S)
        dur = e - s
        if sum(_ov(s, e, a, b) for a, b in ovl) >= OVERLAP_WORD_FRAC * dur:
            tagged.append((OVERLAPPING, w, s, e))
            continue
        ov = [(_ov(s, e, a, b), k) for a, b, k in segs_k]
        o, k = max(ov)
        if o <= 0:   # in a gap: the nearest segment
            k = min(segs_k, key=lambda g: abs((g[0] + g[1]) / 2 - (s + e) / 2))[2]
        tagged.append((k, w, s, e))
    turns: list[dict[str, Any]] = []
    for k, w, s, e in tagged:
        if turns and turns[-1]["_k"] == k:
            turns[-1]["words"].append(w)
            turns[-1]["end"] = e
        else:
            turns.append({"_k": k, "words": [w], "start": s, "end": e})
    people_keys = {t["_k"] for t in turns if t["_k"] != OVERLAPPING}
    if len(people_keys) < 2 and not any(t["_k"] == OVERLAPPING for t in turns):
        return None
    unknown_n: dict[str, int] = {}   # numbered in order of first appearance
    for t in turns:
        if t["_k"].startswith(("unknown#", "short#")) and t["_k"] not in unknown_n:
            unknown_n[t["_k"]] = len(unknown_n) + 1
    many_unknown = len(unknown_n) > 1
    out = []
    for t in turns:
        k = t["_k"]
        if k == OVERLAPPING:
            who, disp = OVERLAPPING, "(overlapping)"
        else:
            lab = best[k]
            who = lab["speaker"]
            if who.startswith("probably:"):
                disp = f"{lab.get('display') or who[9:].capitalize()}?"
            elif who in ("unknown", "short"):
                who = "unknown"
                disp = (lab.get("display") or "Unrecognized voice") + (f" {unknown_n[k]}" if many_unknown else "")
            else:
                disp = lab.get("display") or who.capitalize()
        out.append({"speaker": who, "display": disp, "text": " ".join(t["words"]),
                    "start": round(t["start"], 3), "end": round(t["end"], 3)})
    return out


def render(turns: list[dict[str, Any]]) -> str:
    """The message text for a split clip: one "Name: words" line per turn."""
    return "\n".join(f"{t['display']}: {t['text']}" for t in turns)


def all_known(info: dict[str, Any], people: dict[str, Any]) -> bool:
    """Every voice diarization found is an enrolled person (overlap between
    them included)."""
    labels = (info or {}).get("labels") or {}
    return bool(labels) and all(lab["speaker"] in people for lab in labels.values())


# ─── overlapped words → separation (GPU) ─────────────────────────────────


def _stem_16k(wav: bytes):
    """A separation stem (8 kHz mono WAV) → 16 kHz mono float32."""
    import io
    import wave

    import numpy as np

    with wave.open(io.BytesIO(wav), "rb") as w:
        rate, ch, sw = w.getframerate(), w.getnchannels(), w.getsampwidth()
        raw = w.readframes(w.getnframes())
    if sw != 2:
        raise ValueError(f"stem sample width {sw}")
    y = np.frombuffer(raw, dtype="<i2").astype("float32") / 32768.0
    if ch > 1:
        y = y.reshape(-1, ch).mean(axis=1)
    if rate != RATE and len(y):
        t = np.arange(0, len(y) * RATE / rate) * rate / RATE
        y = np.interp(t, np.arange(len(y)), y).astype("float32")
    peak = float(np.abs(y).max()) if len(y) else 0.0
    return y * (0.5 / peak) if peak > 0 else y   # stems come back at arbitrary gain


def separate_overlaps(turns: list[dict[str, Any]], x, people: dict[str, Any],
                      separate: Callable[[bytes], list[bytes]],
                      transcribe: Callable[[Any], str]) -> tuple[list[dict[str, Any]], int]:
    """Replace each "overlapping" turn with one line per separated voice
    ("Jason (overlapping): …"). ``separate``: wav bytes → two stem WAVs;
    ``transcribe``: 16 kHz float32 → text. A stretch that fails or yields no
    words keeps its "overlapping" line. → (turns, how many were separated)."""
    import numpy as np

    from . import speaker as _speaker
    from .voice import wav_bytes

    emb_ = _speaker.embedder()
    out: list[dict[str, Any]] = []
    done = 0
    for t in turns:
        if t["speaker"] != OVERLAPPING or done >= MAX_SEPARATIONS or emb_ is None:
            out.append(t)
            continue
        a = max(0, int((t["start"] - SEPARATE_PAD_S) * RATE))
        b = min(len(x), int((t["end"] + SEPARATE_PAD_S) * RATE))
        seg = np.asarray(x[a:b], dtype="float32")
        lines = []
        for stem in separate(wav_bytes(seg, RATE)):
            y = _stem_16k(stem)
            text = transcribe(y)
            if not text:
                continue
            sp = _speaker.speech_seconds(y)
            scores = _speaker.score_all(emb_.embed(y), people) if sp >= _speaker.MIN_SPEECH_S else {}
            who = _speaker.decide(scores, sp)
            name = who.split(":", 1)[1] if who.startswith("probably:") else who
            if name in people:
                disp = people[name].get("display") or name.capitalize()
                disp = disp + "?" if who.startswith("probably:") else disp
            else:
                who, disp = "unknown", "Unrecognized voice"
            lines.append({"speaker": who, "display": f"{disp} (overlapping)", "text": text,
                          "start": t["start"], "end": t["end"], "separated": True})
        if lines:
            out.extend(lines)
            done += 1
        else:
            out.append(t)
    return out, done


if __name__ == "__main__":
    _serve(*sys.argv[1:3])
