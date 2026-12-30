#!/usr/bin/env python3
"""Make Alice's listening sounds (assets/listening/) from real people. Run once, by hand.

    pip install kokoro-onnx praat-parselmouth scipy librosa soundfile pyarrow requests
    python make_listening_sounds.py --out apps/alice-console/assets/listening [--seed-vc DIR]

Her own voice (Kokoro) can't do most of them: hums made out of it sounded bored, and breaths made of
noise sounded like noise. So the performance is human, out of openly licensed recordings, and
only its colour becomes hers. A few "oh" are her own: "kokoro" in ``sources.json``, the first word
cut out of a sentence of hers. ``sources.json``, next to the sounds, names every recording, the
place in it, its licence and what was done to it. Two ways, for hums:

  - by hand: pitch moved to her height (Praat's overlap-add, so the melody and the throat stay
    the person's), then a filter that gives it the average spectrum of her own closed-lips "m";
  - "convert": first through Seed-VC, a voice converter that keeps the melody, with her voice as
    the example. It is GPL-3.0 and not part of this repo: clone github.com/Plachtaa/seed-vc and
    install its requirements, and say where with --seed-vc. The same filter comes after, but not
    for an "oh", which has open lips. Every recorded "oh" goes this way: fitted to an average spectrum,
    even that of her own "oh", it turned into an "mm". lips() measures that, and the script stops
    at an "oh" that isn't open.

A breath is only cleaned of the room, cut, and made a little shorter. Every file is
mono, 24 kHz, and as loud as her speech (LEVEL_DB under it), a breath BREATH_DB below that. They
are played as they are, next to her speech, so nothing may turn either of them up or down alone.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import sys
import tarfile
import tempfile
import wave
from pathlib import Path

import numpy as np

RATE = 24000
VOICE = "af_heart"
HER_HZ = 196.0              # the middle of her pitch
LEVEL_DB = -1.0             # against her speech. At -10 (loudest moment) they were far too quiet for him
BREATH_DB = -8.0
SPOKEN = "Good catch. I'm matching its volume to my voice."
MODELS = Path.home() / ".cache/alice-console/voice/kokoro"
HF = "https://huggingface.co/datasets/"
LJ = "https://data.keithito.com/data/speech/LJSpeech-1.1.tar.bz2"
WIN = 1024
FREQ = np.fft.rfftfreq(WIN, 1 / RATE)

# What she says as the example for the converter, by the name used in sources.json.
REFERENCES = {
    "really": "Oh, really? Tell me more about that! I love hearing how your mornings on the mountain go, "
              "and what the children made of all that snow.",
    "muffins": "Hmm, my mum made warm homemade muffins on Monday morning, and we were humming along to "
               "something on the radio. It was lovely, honestly.",
    "no-way": "No way! And then what happened? I was wondering whether you would go back for it, or simply "
              "leave it lying there in the rain.",
}
CLOSED = ("hˈʌmmmm.", "mˈʌmmm mˈAmmm.", "ɪt sˈimmmz fˈImmm.", "ðə hˈOmmm ɪz wˈɔɹmmm.", "kˈʌmmm hˈOmmm.", "tˈImmm.")
OPEN_DB = (1.5, -3.0, 1.0, -5.5)   # see lips()


def level(x: np.ndarray) -> float:
    """dB of what is heard: the mean of all 50 ms that are over 3 % of the loudest."""
    n = int(.05 * RATE)
    e = np.convolve(x**2, np.ones(n) / n, "same")
    return float(10 * np.log10(e[e > e.max() * .03].mean() + 1e-12))


def fade(x: np.ndarray, a: float, b: float, sr: int = RATE) -> np.ndarray:
    x, n, m = x.copy(), int(a * sr), int(b * sr)
    x[:n] *= np.sin(np.linspace(0, np.pi / 2, n)) ** 2
    x[len(x) - m:] *= np.cos(np.linspace(0, np.pi / 2, m)) ** 2
    return x


def soft_end(x: np.ndarray) -> np.ndarray:
    """Nothing over 1.5 kHz in the last 32 ms. Where a recording was cut while the voice still sounded there is a
    tiny click, and the converter makes one out of noise after the voice. Below that nothing changes."""
    from scipy.signal import butter, sosfiltfilt

    high = sosfiltfilt(butter(4, 1500, "highpass", fs=RATE, output="sos"), x)
    t = (np.arange(len(x)) - len(x)) / RATE
    return x - high * np.sin(np.clip((t + .05) / .018, 0, 1) * np.pi / 2) ** 2


def lips(x: np.ndarray) -> tuple[float, ...]:
    """How open the mouth is in the middle 60 % of the voiced part, at RATE. Energy over that of
    80-350 Hz, in dB: 350-700 Hz; 700-1400 Hz; both, in the most closed moments. Last, 700-1400 Hz
    over all below it: a voice over 330 Hz has nothing under 350, and any "mm" would pass."""
    n, f = int(.04 * RATE), np.fft.rfftfreq(8192, 1 / RATE)
    s = np.lib.stride_tricks.sliding_window_view(x, n)[::RATE // 200] * np.hanning(n)
    p = np.abs(np.fft.rfft(s, 8192, axis=1)) ** 2
    e = p.sum(1)
    own = np.fft.irfft(p, axis=1)[:, RATE // 600:RATE // 110].max(1) / (e / 4096 + 1e-12)     # does it repeat?
    on = np.flatnonzero((own > .3) & (e > e.max() * .03))
    if len(on) < 5:
        return (-99.,) * 4
    cut = round((on[-1] - on[0]) * .2)
    p = p[on[0] + cut:on[-1] - cut + 1]
    low, mid, high = (p[:, (f >= a) & (f < b)].sum(1) + 1e-12 for a, b in ((80, 350), (350, 700), (700, 1400)))
    return tuple(float(10 * np.log10(v)) for v in (
        mid.sum() / low.sum(), high.sum() / low.sum(), np.quantile((mid + high) / low, .15),
        high.sum() / (low + mid).sum()))


def is_open(x: np.ndarray) -> bool:
    """An "oh", not an "mm". The limits lie under the three approved "oh"; of 345 real mm and hm none passes,
    nor any of 90 moved up to 380 Hz. Only for recordings: her own "oh" are darker and don't pass either, and
    six of them were kept by the person they are for."""
    return all(a > b for a, b in zip(lips(x), OPEN_DB))


def at_rate(x: np.ndarray, sr: int, to: int = RATE) -> np.ndarray:
    import librosa

    return x if sr == to else librosa.resample(x, orig_sr=sr, target_sr=to)


def quieter_room(x: np.ndarray, hop: int, quantile: float, over: float, width: float) -> np.ndarray:
    """What is there even in the quietest moments, turned down."""
    import librosa
    from scipy.ndimage import gaussian_filter1d

    s = librosa.stft(x, n_fft=512, hop_length=hop)
    m = np.abs(s)
    keep = np.clip((m - over * np.quantile(m, quantile, axis=1, keepdims=True)) / (m + 1e-9), .13, 1)
    return librosa.istft(s * gaussian_filter1d(keep, width, axis=1), hop_length=hop, length=len(x))


def no_rumble(x: np.ndarray, hz: float) -> np.ndarray:
    from scipy.signal import butter, sosfiltfilt

    return sosfiltfilt(butter(4, hz, "highpass", fs=RATE, output="sos"), x)


def active(x: np.ndarray, below_db: float) -> np.ndarray:
    """Without the silence around it (10 ms are left)."""
    e = np.convolve(x**2, np.hanning(480) / 240, "same")
    on = np.flatnonzero(e > e.max() * 10 ** (-below_db / 10))
    return x[max(0, on[0] - 240):on[-1] + 240]


# ---- the recordings

def fetch(src: dict, cache: Path) -> tuple[np.ndarray, int]:
    """The clip a sound is cut from. Whole files are kept in ``cache``: they are big."""
    import soundfile as sf

    if src["corpus"] == "ljspeech":
        path = cache / "LJSpeech-1.1/wavs" / f"{src['clip']}.wav"
        if not path.exists():
            import urllib.request

            with urllib.request.urlopen(LJ) as r, tarfile.open(fileobj=r, mode="r|bz2") as t:
                for m in t:
                    if m.name.endswith(f"/{src['clip']}.wav"):
                        t.extract(m, cache, filter="data")
                        break
        x, sr = sf.read(path, always_2d=True)
    else:
        import pyarrow.parquet as pq

        where, key = {"ami": (f"edinburghcstr/ami/resolve/main/ihm/{src['shard']}.parquet", "audio_id"),
                      "hifitts": (f"MikhailT/hifi-tts/resolve/main/data/{src['shard']}.parquet", "file")}[src["corpus"]]
        path = cache / f"{src['shard']}.parquet"
        if not path.exists():
            import urllib.request

            urllib.request.urlretrieve(HF + where, path)
        rows = pq.read_table(path, columns=[key, "audio"], filters=[(key, "=", src["clip"])]).to_pylist()
        x, sr = sf.read(io.BytesIO(rows[0]["audio"]["bytes"]), always_2d=True)
    x = x.mean(1)[int(src["start"] * sr):int(src["end"] * sr)]
    return x.astype("float64"), sr


# ---- her voice

class Her:
    def __init__(self) -> None:
        import onnxruntime as rt
        from kokoro_onnx import Kokoro

        so = rt.SessionOptions()
        so.intra_op_num_threads = 4
        so.add_session_config_entry("session.intra_op.allow_spinning", "0")
        self._k = Kokoro.from_session(
            rt.InferenceSession(str(MODELS / "kokoro-v1.0.onnx"), so, providers=["CPUExecutionProvider"]),
            str(MODELS / "voices-v1.0.bin"))
        self.level = level(self.say(SPOKEN, False, 1.0))
        self.colour = np.mean([colour(m) for m in (self.closed(self.say(p, True, .8)) for p in CLOSED)
                               if len(m) > .07 * RATE], axis=0)

    def say(self, what: str, phonemes: bool, speed: float) -> np.ndarray:
        x, _ = self._k.create(what, voice=VOICE, speed=speed, is_phonemes=phonemes, lang="en-us")
        return np.asarray(x, "float64")

    def first_oh(self, says: str, speed: float) -> np.ndarray:
        """The "oh" a sentence of hers begins with, to where the voice first stops."""
        import parselmouth

        x = np.pad(self.say(says, False, speed), 2400)
        pitch = parselmouth.Sound(x, RATE).to_pitch_ac(.005, 110, pitch_ceiling=550)
        t, on = pitch.xs(), pitch.selected_array["frequency"] > 0
        a = b = int(np.flatnonzero(on)[0])
        while on[b:b + 4].any():
            b += 1
        return np.pad(x[max(0, int((t[a] - .03) * RATE)):int((t[min(b, len(t) - 1)] + .05) * RATE)], 480)

    @staticmethod
    def closed(x: np.ndarray) -> np.ndarray:
        """The longest stretch with the lips closed: loud, and nearly nothing over 700 Hz."""
        w, h, ok = int(.03 * RATE), int(.005 * RATE), []
        for i in range(0, len(x) - w, h):
            s = np.abs(np.fft.rfft(x[i:i + w] * np.hanning(w))) ** 2
            loud = ((x[i:i + w] * np.hanning(w)) ** 2).mean() > 10 ** -3.4
            ok.append(loud and s[np.fft.rfftfreq(w, 1 / RATE) > 700].sum() < .06 * s.sum())
        best = run = end = 0
        for i, v in enumerate([*ok, False]):
            run = run + 1 if v else 0
            if run > best:
                best, end = run, i
        return x[(end - best + 1) * h:end * h + w] if best else np.zeros(0)


def colour(x: np.ndarray) -> np.ndarray:
    """Average spectrum of the loud part, too coarse to show the melody."""
    s = np.lib.stride_tricks.sliding_window_view(np.pad(x, WIN // 2), WIN)[::240] * np.hanning(WIN)
    p = np.abs(np.fft.rfft(s, axis=1)) ** 2
    e = p.sum(1)
    p = p[e > e.max() * .1]
    k = np.hanning(15)
    return np.convolve(np.pad((p / p.sum(1, keepdims=True)).mean(0), 7, mode="edge"), k / k.sum(), "valid")


def coloured(x: np.ndarray, want: np.ndarray, strength: float) -> np.ndarray:
    """``x`` with this average spectrum."""
    from scipy.ndimage import gaussian_filter1d

    g = np.where(FREQ < 150, 0, 10 * np.log10(want / colour(x)))
    g -= g[(FREQ > 150) & (FREQ < 900)][:8].mean()
    g = np.clip(gaussian_filter1d(g, 3), -18, 18) * strength
    top = np.searchsorted(FREQ, 4200)
    g = np.clip(np.where(FREQ > 4200, g[top] - (FREQ - 4200) / 1000 * 6, g), -40, 18)
    h = np.fft.irfft(10 ** (g / 20) * np.exp(-1j * np.pi * np.arange(len(FREQ))), WIN) * np.hanning(WIN)
    return np.convolve(x, h, "full")[WIN // 2:WIN // 2 + len(x)]


def melody_moved(x: np.ndarray, factor: float, longer: float) -> np.ndarray:
    """The same melody ``factor`` higher and ``longer`` in time."""
    import parselmouth
    from parselmouth.praat import call

    snd = parselmouth.Sound(x, RATE)
    man = call(snd, "To Manipulation", .005, 110, 600)
    tier = call(man, "Extract pitch tier")
    call(tier, "Multiply frequencies", 0, snd.duration, factor)
    call([tier, man], "Replace pitch tier")
    dur = call("Create DurationTier", "d", 0, snd.duration)
    call(dur, "Add point", 0, longer)
    call([dur, man], "Replace duration tier")
    return call(man, "Get resynthesis (overlap-add)").values[0]


# ---- the converter

class Converter:
    """Seed-VC with the melody as an input, on the GPU if there is one."""

    def __init__(self, folder: Path) -> None:
        import torch

        os.chdir(folder)
        sys.path.insert(0, str(folder))
        import inference

        self.t, self.dev = torch, inference.device
        self.model, self.words, self.f0, self.vocoder, self.speaker, self.mel, _ = inference.load_models(
            argparse.Namespace(f0_condition=True, fp16=False, checkpoint=None, config=None))

    def _look(self, x: np.ndarray, factor: float = 1.0):
        import torchaudio

        a = self.t.tensor(at_rate(x, RATE, 44100)).float()[None].to(self.dev)
        a16, mel = torchaudio.functional.resample(a, 44100, 16000), self.mel(a)
        f0 = self.t.from_numpy(self.f0(a16[0], thred=.03) * factor).float()[None].to(self.dev)
        cond = self.model.length_regulator(self.words(a16), ylens=self.t.LongTensor([mel.size(2)]).to(self.dev),
                                           n_quantizers=3, f0=f0)[0]
        return a16, mel, cond

    def __call__(self, x: np.ndarray, reference: np.ndarray, factor: float, cfg: float, seed: int) -> np.ndarray:
        import torchaudio

        with self.t.no_grad():
            r16, mel, r_cond = self._look(reference)
            bank = torchaudio.compliance.kaldi.fbank(r16, num_mel_bins=80, dither=0, sample_frequency=16000)
            style = self.speaker((bank - bank.mean(0, keepdim=True))[None])
            pad = np.zeros(int(.4 * RATE))
            _, _, cond = self._look(np.concatenate([pad, x / np.abs(x).max() * .5, pad]), factor)
            both = self.t.cat([r_cond, cond], 1)
            self.t.manual_seed(seed)
            out = self.model.cfm.inference(both, self.t.LongTensor([both.size(1)]).to(self.dev), mel, style, None, 40,
                                           inference_cfg_rate=cfg)[:, :, mel.size(-1):]
            y = at_rate(self.vocoder(out.float()).squeeze().cpu().numpy().astype("float64"), 44100, RATE)
        return y[len(pad):len(pad) + len(x)]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--sources", type=Path, help="default: sources.json in --out")
    ap.add_argument("--seed-vc", type=Path, help="a checkout of Seed-VC; without it those sounds are left as they are")
    ap.add_argument("--cache", type=Path, default=Path(tempfile.gettempdir()) / "listening-sources")
    a = ap.parse_args()
    out, cache = a.out.resolve(), a.cache.resolve()
    sources = json.loads((a.sources or out / "sources.json").read_text())["sounds"]
    cache.mkdir(parents=True, exist_ok=True)
    clips = {s["id"]: fetch(s, cache) for s in sources if s["corpus"] != "kokoro"}
    her = Her()
    convert = Converter(a.seed_vc.resolve()) if a.seed_vc else None
    files = []
    for s in sources:
        own, oh = s["corpus"] == "kokoro", s["kind"].split(".")[0] == "oh"
        x, sr = (None, RATE) if own else clips[s["id"]]
        path = out / f"{s['id']}.wav"
        if oh and not own and "convert" not in s:
            raise SystemExit(f"{s['id']}: a recorded 'oh' needs the converter, see above")
        if s["kind"] == "breath":
            import librosa

            x = active(no_rumble(quieter_room(at_rate(x, sr), 64, .12, 1.3, 2), 150), 26)
            if s["longer"] != 1:
                x = librosa.effects.time_stretch(x, rate=1 / s["longer"], n_fft=512, hop_length=64)
            x = fade(x, .05, .04)
        elif own:
            x = fade(active(no_rumble(her.first_oh(s["says"], s["speed"]), 110), 30), .012, .09)
        elif "convert" in s and convert is None:
            if not path.exists():
                raise SystemExit(f"{s['id']} needs --seed-vc")
            print("left as it is:", s["id"])
            x = None
        else:
            up = HER_HZ / s["speaker_hz"]
            if "convert" in s:
                c = s["convert"]
                x = convert(fade(at_rate(x, sr), .015, .015), her.say(REFERENCES[c["reference"]], False, 1.0),
                            up, c["cfg"], c["seed"])
                x = np.pad(fade(x, .005, .015), int(.03 * RATE))       # cut while there was sound: a click
                if s["longer"] != 1:
                    x = melody_moved(x, 1, s["longer"])
                x = x if oh else coloured(x, her.colour, .8)
            else:
                x = at_rate(quieter_room(np.pad(fade(x, .005, .015, sr), int(.03 * sr)), 128, .08, 1.6, 1), sr)
                x = coloured(melody_moved(x, up, s["longer"]), her.colour, 1.0)
            x = fade(active(no_rumble(x, 110), 30), .012, .09 if oh else .05)
            if s.get("soft_end"):
                x = soft_end(x)
            if oh and not is_open(x):
                raise SystemExit(f"{s['id']} sounds like an 'mm': {np.round(lips(x), 1)} dB, wanted over {OPEN_DB}")
        if x is not None:
            x = x * 10 ** ((her.level + LEVEL_DB + (BREATH_DB if s["kind"] == "breath" else 0) - level(x)) / 20)
            x *= min(1, .95 / np.abs(x).max())
            with wave.open(str(path), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(RATE)
                w.writeframes((np.clip(x, -1, 1) * 32767).astype("<i2").tobytes())
        with wave.open(str(path)) as w:
            files.append({"id": s["id"], "kind": s["kind"], "ms": round(w.getnframes() / RATE * 1000)})
    (out / "sounds.json").write_text(json.dumps({"voice": VOICE, "sounds": files}, indent=1) + "\n")
    print(f"{len(files)} sounds; her speech {her.level:.1f} dB, these {her.level + LEVEL_DB:.1f}")


if __name__ == "__main__":
    main()
