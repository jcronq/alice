"""How a model does on real recordings: those of record.py, or any folder of folders of WAV files.

    python measure_recordings.py --model alice.tflite --manifest alice.json --folder ~/wake-recordings

A folder per person, files named <kind>-<number>.wav (near, far, quiet, about; anything else is a kind of its own).
Each file is run as recorded, and again brought to the level the Echo's microphones give (a normal voice -42 dBFS, a
quiet one -50).  Reads the files, writes nothing."""

from __future__ import annotations

import argparse
import json
import sys
import wave
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import audio  # noqa: E402
import device  # noqa: E402

RATE = 16000


def read(f: Path) -> np.ndarray:
    with wave.open(str(f), "rb") as w:
        if w.getsampwidth() != 2:
            raise ValueError(f"{f.name}: 16-bit WAV files only")
        x = np.frombuffer(w.readframes(w.getnframes()), "<i2").reshape(-1, w.getnchannels()).mean(1)
        r = w.getframerate()
    if r != RATE:
        from scipy.signal import resample_poly

        g = np.gcd(r, RATE)
        x = resample_poly(x, RATE // g, r // g)
    return x.astype(np.float32)


def with_lead(x: np.ndarray, seconds: float = 2.6) -> np.ndarray:
    """The recording after some seconds of its own room: the quietest half second, there and back again, so that the
    front end has heard the room before the word comes, as on an Echo that is always listening."""
    k = RATE // 2
    if len(x) < k:
        return np.pad(x, (int(seconds * RATE), 0))
    d = audio.frames_db(x)
    m = np.convolve(d, np.ones(50) / 50, "valid")
    a = int(m.argmin()) * 160
    q = x[a : a + k]
    loop = np.concatenate([q, q[::-1]])
    n = int(seconds * RATE)
    return np.concatenate([np.tile(loop, n // len(loop) + 1)[:n], x])


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--model", required=True)
    p.add_argument("--manifest", type=Path, required=True)
    p.add_argument("--folder", type=Path, required=True)
    p.add_argument("--each", action="store_true", help="a line per file")
    a = p.parse_args()
    m = json.loads(a.manifest.read_text())["micro"]
    cut, win = m["probability_cutoff"], m["sliding_window_size"]
    r = device.Runner(a.model)
    rows: dict = {}
    for f in sorted(a.folder.expanduser().rglob("*.wav")):
        kind, who = f.stem.rsplit("-", 1)[0], f.parent.name
        x = read(f)
        res = []
        for level in (None, -50 if kind == "quiet" else -42):
            y = x if level is None else audio.gain_to(x, level, audio.speech_level(x))
            y = np.clip(np.rint(with_lead(y)), -32768, 32767).astype(np.int16)
            q = r.probabilities(device.features(y))
            res += [bool(device.detections(q, cut, win)), device.peak(q, win, device.HOLD) / 255]
        rows.setdefault((who, kind), []).append((res, audio.speech_level(x)))
        if a.each:
            print(f"{who}/{f.name}: {'woke' if res[0] else 'no'} (peak {res[1]:.2f}), at the Echo's level {'woke' if res[2] else 'no'} ({res[3]:.2f})")
    print(f"threshold {cut}, window {win}\n{'who':12}{'kind':10}{'takes':>6}{'woke':>8}{'at Echo level':>15}{'recorded at':>13}")
    for (who, kind), v in rows.items():
        print(f"{who:12}{kind:10}{len(v):>6}{sum(r[0] for r, _ in v):>8}{sum(r[2] for r, _ in v):>15}{np.median([d for _, d in v]):>9.0f} dBFS")
    print("near, far and quiet should wake.  'about' wakes too when the sentence begins with the name: the model can't tell to her from about her.")


if __name__ == "__main__":
    main()
