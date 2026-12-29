#!/usr/bin/env python3
"""Make Alice's listening sounds (assets/listening/) out of her regular voice. Run once, by hand.

    pip install kokoro-onnx praat-parselmouth scipy
    python make_listening_sounds.py --out apps/alice-console/assets/listening

Kokoro can't do them as they are: it reads "mhm" as a word ("come hum", "him") and never
breathes. But when it says "hum" there is a tenth of a second of closed lips in it, and that is
her voice humming. That piece is stretched and given the melody of a listener's hum (Praat's
overlap-add, so the timbre stays hers). The breath is noise through the shape of her own "h".

Every file is mono, 24 kHz, and equally loud: LEVEL_DB under her normal speech.
"""
from __future__ import annotations

import argparse
import json
import wave
from pathlib import Path

import numpy as np

RATE = 24000
VOICE = "af_heart"
LEVEL_DB = -10.0           # so much softer than she talks
MODELS = Path.home() / ".cache/alice-console/voice/kokoro"

# name → kind, and how it is put together. Pitch in Hz along the sound; her own is about 200.
HUMS = {
    # a rise: "go on"
    "mm-hm-1": ("mm-hm", [("m", .15, (196, 192), 1.0), ("gap", .07), ("m", .23, (204, 218, 232), 1.0)]),
    "mm-hm-2": ("mm-hm", [("m", .13, (190, 188), .8), ("gap", .06), ("m", .20, (200, 210, 218), 1.0)]),
    "mm-hm-3": ("mm-hm", [("m", .17, (204, 197), 1.0), ("gap", .08), ("m", .26, (206, 214, 214), .9)]),
    # level or falling a little: "I hear you", no yes in it
    "mm-1": ("mm", [("m", .26, (200, 194, 184), 1.0)]),
    "mm-2": ("mm", [("m", .21, (194, 192, 188), 1.0)]),
    "mm-3": ("mm", [("m", .32, (196, 201, 184), 1.0)]),
    # before an answer: thinking
    "hm-1": ("hm", [("h", .06), ("m", .32, (196, 186, 178), 1.0)]),
    "hm-2": ("hm", [("h", .05), ("m", .38, (190, 178, 186), 1.0)]),
    "hm-3": ("hm", [("h", .07), ("m", .27, (202, 192, 182), 1.0)]),
}
BREATHS = {"breath-1": (.34, 1.0), "breath-2": (.28, 1.1), "breath-3": (.42, .92)}
OHS = {"oh-1": (.95, .92), "oh-2": (1.1, .86)}       # how long, how high, against Kokoro's "oh"


def level(x: np.ndarray) -> float:
    """dB of the loudest 50 ms."""
    n = int(.05 * RATE)
    return float(10 * np.log10(np.convolve(x**2, np.ones(n) / n, "same").max() + 1e-12))


def fade(x: np.ndarray, a: float, b: float) -> np.ndarray:
    x, n, m = x.copy(), int(a * RATE), int(b * RATE)
    x[:n] *= np.sin(np.linspace(0, np.pi / 2, n)) ** 2
    x[len(x) - m:] *= np.cos(np.linspace(0, np.pi / 2, m)) ** 2
    return x


class Maker:
    def __init__(self) -> None:
        import onnxruntime as rt
        from kokoro_onnx import Kokoro

        so = rt.SessionOptions()
        so.intra_op_num_threads = 4
        so.add_session_config_entry("session.intra_op.allow_spinning", "0")
        self._k = Kokoro.from_session(
            rt.InferenceSession(str(MODELS / "kokoro-v1.0.onnx"), so, providers=["CPUExecutionProvider"]),
            str(MODELS / "voices-v1.0.bin"))
        self.speech = self.say("I looked at the calendar, and tomorrow morning is free.", False)
        self.hum = self.closed(self.say("hˈʌmmmm."))
        self.puff = self.say("hhhhh, ")
        self.rng = np.random.default_rng(7)

    def say(self, what: str, phonemes: bool = True, speed: float = .9) -> np.ndarray:
        x, _ = self._k.create(what, voice=VOICE, speed=speed, is_phonemes=phonemes, lang="en-us")
        return np.asarray(x, "float64")

    @staticmethod
    def closed(x: np.ndarray) -> np.ndarray:
        """The longest stretch with the lips closed: loud, and nearly nothing over 700 Hz."""
        w, h = int(.03 * RATE), int(.005 * RATE)
        ok = []
        for i in range(0, len(x) - w, h):
            y = x[i:i + w] * np.hanning(w)
            s = np.abs(np.fft.rfft(y)) ** 2
            ok.append((y**2).mean() > 10 ** -2.8 and s[np.fft.rfftfreq(w, 1 / RATE) > 700].sum() < .03 * s.sum())
        best = run = end = 0
        for i, v in enumerate([*ok, False]):
            run = run + 1 if v else 0
            if run > best:
                best, end = run, i
        if best * h < .06 * RATE:
            raise SystemExit("no closed hum in this rendering")
        return x[(end - best + 1) * h:end * h + w]

    def tone(self, x: np.ndarray, secs: float, hz: "tuple[float, ...] | float") -> np.ndarray:
        """The same voice, ``secs`` long, on this melody (or: so much higher)."""
        import parselmouth
        from parselmouth.praat import call

        snd = parselmouth.Sound(x, RATE)
        man = call(snd, "To Manipulation", 0.005, 120, 400)
        if isinstance(hz, tuple):
            tier = call("Create PitchTier", "p", 0, snd.duration)
            # A held note isn't quite steady.
            for i, t in enumerate(np.linspace(0, 1, 9)):
                f = np.interp(t, np.linspace(0, 1, len(hz)), hz) * (1 + .006 * self.rng.standard_normal())
                call(tier, "Add point", t * snd.duration, float(f))
        else:
            tier = call(man, "Extract pitch tier")
            call(tier, "Multiply frequencies", 0, snd.duration, hz)
        call([tier, man], "Replace pitch tier")
        dur = call("Create DurationTier", "d", 0, snd.duration)
        call(dur, "Add point", 0, secs / snd.duration)
        call([dur, man], "Replace duration tier")
        return call(man, "Get resynthesis (overlap-add)").values[0]

    def noise(self, n: int, shape: np.ndarray, shift: float = 1.0) -> np.ndarray:
        """Noise with the (smoothed) spectrum of ``shape``: her throat without her voice."""
        w = 1024
        f = np.fft.rfftfreq(w, 1 / RATE)
        win = np.lib.stride_tricks.sliding_window_view(np.pad(shape, (0, max(0, w - len(shape)))), w)[::256] * np.hanning(w)
        env = np.sqrt((np.abs(np.fft.rfft(win, axis=1)) ** 2).mean(0))
        env = np.convolve(np.pad(env, 5, mode="edge"), np.ones(11) / 11, "valid")
        z = np.fft.rfft(self.rng.standard_normal(n))
        fz = np.fft.rfftfreq(n, 1 / RATE)
        return np.fft.irfft(z * np.interp(fz / shift, f, env) * (fz > 150), n)

    def hum_of(self, parts: list[tuple]) -> np.ndarray:
        """Pieces laid over each other by 25 ms."""
        lap, out = int(.025 * RATE), np.zeros(0)
        for p in parts:
            if p[0] == "m":
                x = fade(self.tone(self.hum, p[1] + .05, p[2]) * p[3], .035, .07)
            else:                                  # air through the nose
                x = self.noise(int((p[1] + .05) * RATE), self.hum)
                x += .25 * self.noise(len(x), self.puff[:int(.12 * RATE)])
                x = fade(x / (np.abs(x).max() + 1e-9) * np.abs(self.hum).max() * .16, .025, .025)
            n = max(0, len(out) - lap)
            y = np.zeros(max(len(out), n + len(x)))
            y[:len(out)] += out
            y[n:n + len(x)] += x
            out = y
        return out

    def breath(self, secs: float, shift: float) -> np.ndarray:
        """Breathing in: it grows, and stops quickly."""
        n = int(secs * RATE)
        t = np.linspace(0, 1, n)
        return self.noise(n, self.puff[int(.03 * RATE):int(.11 * RATE)], shift) * t**.8 * np.clip((1 - t) / .18, 0, 1)

    def finish(self, x: np.ndarray, extra_db: float = 0.0) -> np.ndarray:
        x = fade(x, .012, .03)
        return x * 10 ** ((level(self.speech) + LEVEL_DB + extra_db - level(x)) / 20)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=Path, required=True)
    out = ap.parse_args().out
    out.mkdir(parents=True, exist_ok=True)
    m, files = Maker(), []

    def keep(name: str, kind: str, x: np.ndarray, extra_db: float = 0.0) -> None:
        x = m.finish(x, extra_db)
        with wave.open(str(out / f"{name}.wav"), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(RATE)
            w.writeframes((np.clip(x, -1, 1) * 32767).astype("<i2").tobytes())
        files.append({"id": name, "kind": kind, "ms": round(len(x) / RATE * 1000)})

    for name, (kind, parts) in HUMS.items():
        keep(name, kind, m.hum_of(parts))
    for name, (secs, shift) in BREATHS.items():
        keep(name, "breath", m.breath(secs, shift), -8)       # a breath is softer still
    oh = m.say("ˈO, ")
    on = np.flatnonzero(np.convolve(oh**2, np.ones(480) / 480, "same") > 10 ** -4.2)
    oh = oh[on[0] + int(.03 * RATE):min(on[-1], on[0] + int(.35 * RATE))]       # without the hard start
    for name, (longer, higher) in OHS.items():
        keep(name, "oh", fade(m.tone(oh, len(oh) / RATE * longer, higher), .03, .12))
    (out / "sounds.json").write_text(json.dumps({"voice": VOICE, "sounds": files}, indent=1) + "\n")
    print(f"{len(files)} sounds; her speech {level(m.speech):.1f} dB, these {level(m.speech) + LEVEL_DB:.1f}")


if __name__ == "__main__":
    main()
