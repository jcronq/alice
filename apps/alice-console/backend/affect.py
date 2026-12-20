"""Counselor mode's affect stage: how things are being said, not just what.

Two parts:

1. ``prosody`` (in /transcribe, counselor clips only; numpy, CPU, a few ms):
   per diarized turn, RMS energy (dBFS over active frames), F0 median and
   range (autocorrelation pitch, 70–400 Hz, semitones p10→p90), speech rate
   (words / s) and the gap before it (a cut-in is a turn that starts < 0.15 s
   after, or before, the other voice stopped). Optional dimensional speech
   emotion per turn (arousal / valence / dominance, 0–1) from
   alice-voice-gpu's ``/emotion`` (audeering wav2vec2 MSP-dim on the 3070),
   within a time budget; off / busy / slow → prosody only.

2. ``summarize`` (in the decider): every number is read against **that
   speaker's own rolling baseline** for the session (medians of their earlier
   utterances), so a naturally loud or high-pitched voice doesn't read as
   angry. Produces flags the decider uses (``elevated``, ``rising_both``,
   ``withdrawn``, cut-ins) and one compact text line Speaking also gets, e.g.
   "Katie: energy +7 dB vs her baseline, pitch rising, aroused; Jason:
   quieter (−6 dB), shorter turns".
"""
from __future__ import annotations

import math
from typing import Any

import numpy as np

SR = 16000
FRAME_S = 0.04
HOP_S = 0.01
F0_MIN, F0_MAX = 70.0, 400.0
VOICED_R = 0.45          # normalised autocorrelation peak for a voiced frame
ACTIVE_DB = 30.0         # frames within this of the turn's loudest count as active
MIN_TURN_S = 0.25
CUT_IN_S = 0.15

# Baseline / flags
BASE_MIN = 3             # utterances before a speaker has a baseline
ELEV_DB = 6.0
ELEV_AROUSAL = 0.12
ELEV_PITCH_ST = 2.5
WITHDRAWN_DB = -5.0
FEATS = ("rms_db", "f0", "f0_range", "rate", "words", "a", "v", "d")


def _frames(y: np.ndarray, n: int, hop: int) -> np.ndarray:
    if len(y) < n:
        y = np.pad(y, (0, n - len(y)))
    count = 1 + (len(y) - n) // hop
    idx = np.arange(n)[None, :] + hop * np.arange(count)[:, None]
    return y[idx]


def prosody_one(y: np.ndarray, sr: int = SR, words: int = 0) -> dict[str, Any]:
    """Prosody of one turn (mono float32)."""
    dur = len(y) / sr
    out: dict[str, Any] = {"dur": round(dur, 3), "words": int(words)}
    if dur < MIN_TURN_S:
        return out
    n, hop = int(FRAME_S * sr), int(HOP_S * sr)
    fr = _frames(np.asarray(y, dtype=np.float32), n, hop)
    rms = np.sqrt(np.mean(fr * fr, axis=1) + 1e-12)
    db = 20 * np.log10(rms + 1e-9)
    act = db >= db.max() - ACTIVE_DB
    if not act.any():
        return out
    out["rms_db"] = round(float(20 * np.log10(np.sqrt(np.mean(rms[act] ** 2)) + 1e-9)), 2)
    # Autocorrelation pitch on active frames (FFT, normalised by lag 0).
    a = fr[act] - fr[act].mean(axis=1, keepdims=True)
    a = a * np.hanning(n)[None, :]
    spec = np.fft.rfft(a, 2 * n, axis=1)
    ac = np.fft.irfft(spec * np.conj(spec), axis=1)[:, :n]
    ac = ac / (ac[:, :1] + 1e-12)
    lo, hi = int(sr / F0_MAX), min(n - 1, int(sr / F0_MIN))
    seg = ac[:, lo:hi]
    k = np.argmax(seg, axis=1)
    peak = seg[np.arange(len(seg)), k]
    voiced = peak >= VOICED_R
    if voiced.sum() >= 3:
        f0 = sr / (k[voiced] + lo)
        out["f0"] = round(float(np.median(f0)), 1)
        st = 12 * np.log2(f0 / np.median(f0))
        out["f0_range"] = round(float(np.percentile(st, 90) - np.percentile(st, 10)), 2)
        out["voiced"] = round(float(voiced.mean()), 2)
    if words:
        out["rate"] = round(words / max(dur, 0.3), 2)
    return out


def prosody(x: np.ndarray, turns: list[tuple[float, float, int]], sr: int = SR) -> list[dict[str, Any]]:
    """Per turn (start_s, end_s, words) of one clip → prosody dicts, each with
    ``gap`` (seconds since the previous turn ended; negative = overlap)."""
    out = []
    prev_end = None
    for s, e, w in turns:
        a, b = max(0, int(s * sr)), min(len(x), int(e * sr))
        p = prosody_one(x[a:b], sr, w) if b > a else {"dur": 0.0, "words": int(w)}
        if prev_end is not None:
            p["gap"] = round(s - prev_end, 3)
        prev_end = e
        out.append(p)
    return out


# ── baseline + summary (decider side) ──

def _num(v: Any) -> float | None:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def clean_affect(raw: Any) -> dict[str, float] | None:
    if not isinstance(raw, dict):
        return None
    out = {k: _num(raw.get(k)) for k in FEATS + ("gap", "dur")}
    out = {k: v for k, v in out.items() if v is not None}
    return out or None


def _med(xs: list[float]) -> float | None:
    xs = [x for x in xs if x is not None]
    return float(np.median(xs)) if xs else None


def baselines(history: list[dict[str, Any]], partners: list[str]) -> dict[str, dict[str, float]]:
    """Per partner: median of each feature over their earlier utterances
    (only partners with ≥ BASE_MIN of them)."""
    out: dict[str, dict[str, float]] = {}
    for p in partners:
        rows = [h["affect"] for h in history
                if h.get("affect") and _who(h.get("speaker"), partners) == p]
        if len(rows) < BASE_MIN:
            continue
        out[p] = {k: m for k in FEATS if (m := _med([r.get(k) for r in rows])) is not None}
        out[p]["n"] = len(rows)
    return out


def _who(speaker: Any, partners: list[str]) -> str | None:
    s = str(speaker or "")
    if "overlap" in s.lower() and "(" in s and not s.split("(")[0].strip():
        return None
    base = s.split("(")[0].strip().rstrip("?").strip().lower()
    return next((p for p in partners if p.lower() == base), None)


def summarize(fresh: list[dict[str, Any]], history: list[dict[str, Any]],
              partners: list[str]) -> dict[str, Any]:
    """Fresh lines (each with optional ``affect``) read against each speaker's
    baseline from ``history`` → {per, flags, text}."""
    base = baselines(history, partners)
    early: set[str] = set()   # baseline from their own earlier fresh lines: read the newest one
    # Early in a session (or a long stretch Alice hasn't spoken into) every
    # utterance is still "fresh": fall back to the speaker's own earlier
    # fresh lines, so the baseline is met once they've spoken BASE_MIN times
    # before the newest one.
    for p in partners:
        if p in base:
            continue
        mine = [l for l in fresh if l.get("affect") and _who(l.get("speaker"), partners) == p]
        b = baselines(history + mine[:-1], [p]) if len(mine) >= 2 else {}
        if p in b:
            base[p] = b[p]
            early.add(p)
    per: dict[str, dict[str, Any]] = {}
    cut_ins = 0
    for i, l in enumerate(fresh):
        af = l.get("affect")
        if af and af.get("gap") is not None and af["gap"] < CUT_IN_S and i > 0 \
                and _who(fresh[i - 1].get("speaker"), partners) != _who(l.get("speaker"), partners):
            cut_ins += 1
    for p in partners:
        rows = [l["affect"] for l in fresh if l.get("affect") and _who(l.get("speaker"), partners) == p]
        if p in early:
            rows = rows[-1:]
        b = base.get(p)
        if not rows or not b:
            continue
        cur = {k: _med([r.get(k) for r in rows]) for k in FEATS}
        d: dict[str, Any] = {"n": len(rows)}
        if cur["rms_db"] is not None and "rms_db" in b:
            d["energy_db"] = round(cur["rms_db"] - b["rms_db"], 1)
        if cur["f0"] and b.get("f0"):
            d["pitch_st"] = round(12 * math.log2(cur["f0"] / b["f0"]), 1)
        if cur["f0_range"] is not None and b.get("f0_range"):
            d["range_x"] = round(cur["f0_range"] / max(b["f0_range"], 0.5), 2)
        if cur["rate"] and b.get("rate"):
            d["rate_pct"] = round(cur["rate"] / b["rate"] - 1, 2)
        if cur["words"] is not None and b.get("words"):
            d["words_x"] = round(cur["words"] / max(b["words"], 1), 2)
        for k in ("a", "v", "d"):
            if cur[k] is not None and b.get(k) is not None:
                d[k] = round(cur[k] - b[k], 2)
        # Trend within the window (newest half vs oldest half).
        if len(rows) >= 2:
            h = len(rows) // 2
            def mean(rs, k):
                xs = [r.get(k) for r in rs if r.get(k) is not None]
                return sum(xs) / len(xs) if xs else None
            for k, name in (("rms_db", "energy_trend"), ("a", "arousal_trend"), ("f0", "pitch_trend")):
                x0, x1 = mean(rows[:h], k), mean(rows[h:], k)
                if x0 is not None and x1 is not None:
                    d[name] = round((12 * math.log2(x1 / x0)) if k == "f0" and x0 > 0 and x1 > 0 else x1 - x0, 2)
        e, a_, ps = d.get("energy_db", 0), d.get("a", 0), d.get("pitch_st", 0)
        d["elevated"] = bool(e >= ELEV_DB or a_ >= ELEV_AROUSAL or (ps >= ELEV_PITCH_ST and e >= 3))
        d["rising"] = bool(d.get("energy_trend", 0) >= 3 or d.get("arousal_trend", 0) >= 0.08
                           or d.get("pitch_trend", 0) >= 2)
        d["withdrawn"] = bool(
            (e <= WITHDRAWN_DB and (d.get("rate_pct", 0) <= -0.15 or d.get("words_x", 1) <= 0.5
                                    or d.get("range_x", 1) <= 0.7))
            or (a_ <= -0.1 and d.get("d", 0) <= -0.08 and d.get("words_x", 1) <= 0.6))
        d["upset"] = bool(d.get("v", 0) <= -0.12)
        per[p] = d
    flags = {
        "elevated": [p for p, d in per.items() if d["elevated"]],
        "rising_both": len(per) == 2 and all(d["elevated"] or d["rising"] for d in per.values())
        and any(d["elevated"] for d in per.values()),
        "withdrawn": [p for p, d in per.items() if d["withdrawn"] and not d["elevated"]],
        "upset": [p for p, d in per.items() if d["upset"]],
        "cut_ins": cut_ins,
        "baseline": sorted(base),
    }
    return {"per": per, "flags": flags, "text": _text(per, flags, partners, base)}


def _sign(x: float, unit: str) -> str:
    return f"{'+' if x >= 0 else '−'}{abs(x):g}{unit}"


def _text(per, flags, partners, base) -> str:
    parts = []
    for p in partners:
        d = per.get(p)
        if not d:
            continue
        bits = []
        e = d.get("energy_db")
        if e is not None and e >= 3:
            bits.append(f"energy {_sign(e, ' dB')} vs their baseline")
        elif e is not None and e <= -3:
            bits.append(f"quieter ({_sign(e, ' dB')})")
        if d.get("pitch_st", 0) >= 1.5 or d.get("pitch_trend", 0) >= 2:
            bits.append("pitch rising" if d.get("pitch_trend", 0) >= 2 else f"pitch {_sign(d['pitch_st'], ' st')}")
        if d.get("range_x", 1) <= 0.7:
            bits.append("flat")
        if d.get("rate_pct", 0) >= 0.2:
            bits.append("talking faster")
        elif d.get("rate_pct", 0) <= -0.2:
            bits.append("slower")
        if d.get("words_x", 1) <= 0.5:
            bits.append("shorter turns")
        if d.get("a", 0) >= ELEV_AROUSAL:
            bits.append("aroused")
        elif d.get("a", 0) <= -0.1:
            bits.append("low energy")
        if d.get("v", 0) <= -0.12:
            bits.append("sounds upset")
        elif d.get("v", 0) >= 0.12:
            bits.append("sounds positive")
        if d.get("withdrawn") and not d.get("elevated"):
            bits.append("withdrawn")
        if bits:
            parts.append(f"{p}: {', '.join(bits)}")
    if flags["rising_both"]:
        parts.append("both getting more heated")
    if flags["cut_ins"] >= 2:
        parts.append(f"{flags['cut_ins']} quick cut-ins")
    if not parts:
        known = [p for p in partners if p in base]
        return "voices near their usual levels" if known else ""
    return "; ".join(parts)
