#!/usr/bin/env python3
"""How well does voice ID work over a phone? (synthetic voices, CPU only)

    call_voice_eval.py gen --kokoro-dir ~/.cache/alice-console/voice/kokoro --out /tmp/call-clips
    call_voice_eval.py run --clips /tmp/call-clips [--json out.json]
    call_voice_eval.py talk --clips /tmp/call-clips     # one or two people, the whole pipeline, times

``gen`` is ``speaker_eval.py gen`` plus more short sentences, read at different
speeds. ``run`` enrols every voice as with the console's microphone and, for
comparison, as from a call; puts the test sentences through a phone (below) and
then through what a call does with them: ``audio.to_stt``, Silero's trim, ERes2Net.
Each voice is compared with every other, and with the bars for calls (``speaker.PHONE``).
``talk`` uses made-up households of four and guests, and ``voice.transcribe_file`` as it is.

The phone: a room (image sources in a box, by distance and echo), its noise, what
a phone's own noise suppression leaves of it, and Opus exactly as Signal sets it
(RingRTC ``AudioEncoderConfig``: 32 kbit/s CBR, 60 ms packets, DTX, voip).

Computer voices are easier to tell apart than people in one house, and a voice
always sounds the same. Good for comparing settings and for a lower bound of the
errors, no more. Voices of the same sex and accent are reported on their own.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

MORE = [
    ("I think so.", 1.0), ("Not right now, thanks.", 1.1), ("Okay, that sounds good to me.", 0.95),
    ("Who is coming over tonight?", 1.1), ("Can you turn the music down a little?", 1.0),
    ("Wait, what did she say about the car?", 0.9), ("I'll be home in about ten minutes.", 1.15),
    ("Tell him I already fed the fish this morning.", 1.0),
    ("We should probably leave before it starts to snow.", 0.9),
    ("Do we have any onions left, or should I stop at the store on the way back?", 1.05),
]
# name: (metres from the phone, echo RT60 s, signal to noise dB, noise suppression, packets lost)
PHONES = {
    "at the ear": (0.12, 0.35, 30, True, 0.0),
    "speaker, 1 m": (1.0, 0.4, 20, True, 0.0),
    "speaker, 3 m": (3.0, 0.5, 12, True, 0.0),
    "speaker, 3 m, 3% lost": (3.0, 0.5, 12, True, 0.03),
    "speaker, 4 m, loud echo": (4.0, 0.8, 8, True, 0.0),
}
CONSOLE = (0.4, 0.35, 30, False, None)          # the console's microphone: a room, no phone
RATE = 48000


# ─── the phone ───────────────────────────────────────────────────────────


def room(dist: float, rt60: float, rng) -> np.ndarray:
    """Impulse response of a box-shaped room at 48 kHz (image sources)."""
    size = np.array([5.0, 4.0, 2.5]) * rng.uniform(0.9, 1.2, 3)
    mic = size * rng.uniform(0.3, 0.7, 3)
    for _ in range(200):
        d = rng.normal(size=3) * (1, 1, 0.3)
        src = mic + d / np.linalg.norm(d) * dist
        if np.all(src > 0.2) and np.all(src < size - 0.2):
            break
    else:                                        # it doesn't fit: as far as the room allows
        src = np.clip(src, 0.2, size - 0.2)
    vol = size.prod()
    area = 2 * (size[0] * size[1] + size[0] * size[2] + size[1] * size[2])
    beta = np.sqrt(np.exp(-0.161 * vol / (area * rt60)))       # Eyring
    n = int(rt60 * RATE)
    h = np.zeros(n + 1)
    order = [int(np.ceil(343 * rt60 / (2 * s))) for s in size]
    grid = np.stack(np.meshgrid(*[np.arange(-o, o + 1) for o in order], indexing="ij"), -1).reshape(-1, 3)
    for p in np.ndindex(2, 2, 2):
        p = np.array(p)
        r = np.linalg.norm((1 - 2 * p) * src + 2 * grid * size - mic, axis=1)
        k = np.rint(r / 343 * RATE).astype(int)
        ok = k < n
        amp = beta ** (np.abs(grid - p).sum(1) + np.abs(grid).sum(1)) / np.maximum(r, 0.05)
        np.add.at(h, k[ok], amp[ok])
    return h / np.abs(h).max()


def _fft_convolve(x, h):
    n = 1 << int(np.ceil(np.log2(len(x) + len(h))))
    return np.fft.irfft(np.fft.rfft(x, n) * np.fft.rfft(h, n), n)[: len(x) + len(h) // 2]


def suppress(x: np.ndarray, floor: float = 0.1) -> np.ndarray:
    """What a phone does to noise: a spectral gate (Wiener, 20 ms)."""
    w, hop = 960, 480
    win = np.hanning(w + 1)[:w]
    n = (len(x) - w) // hop + 1
    F = np.fft.rfft(np.stack([x[i * hop:i * hop + w] * win for i in range(n)]), axis=1)
    P = np.abs(F) ** 2
    P = (P + np.roll(P, 1, 0) + np.roll(P, -1, 0)) / 3
    noise = np.percentile(P, 10, axis=0) * 2
    F *= np.maximum(1 - noise / np.maximum(P, 1e-12), floor)
    out = np.zeros(len(x))
    for i, f in enumerate(np.fft.irfft(F, w, axis=1)):
        out[i * hop:i * hop + w] += f
    return out


def opus(x: np.ndarray, lost: float, rng) -> np.ndarray:
    import av

    enc = av.codec.CodecContext.create("libopus", "w")
    enc.sample_rate, enc.layout, enc.format, enc.bit_rate = RATE, "mono", "s16", 32000
    enc.options = {"application": "voip", "vbr": "off", "frame_duration": "60", "dtx": "1",
                   "fec": "1", "compression_level": "9", "packet_loss": "0"}
    enc.open()
    dec = av.codec.CodecContext.create("libopus", "r")
    dec.sample_rate, dec.layout = RATE, "mono"
    dec.extradata = enc.extradata
    out, step = [], 2880
    x = np.concatenate([x, np.zeros(-len(x) % step + step, "<i2")]).astype("<i2")
    for i in range(0, len(x), step):
        f = av.AudioFrame.from_ndarray(x[None, i:i + step], format="s16", layout="mono")
        f.sample_rate, f.pts = RATE, i
        for p in enc.encode(f):
            if lost and rng.random() < lost:     # worse than the real thing, which fills the gap in
                out.append(np.zeros(step))
                continue
            for g in dec.decode(p):
                a = g.to_ndarray()
                out.append(a.reshape(-1) if a.dtype.kind == "f" else a.reshape(-1) / 32768.0)
    y = np.concatenate(out)
    return np.clip(np.rint(y * 32767), -32768, 32767).astype("<i2")


def upsample(x: np.ndarray, rate: int) -> np.ndarray:
    n = int(len(x) * RATE / rate)
    X = np.fft.rfft(x)
    Y = np.zeros(n // 2 + 1, complex)
    Y[: len(X)] = X[: len(Y)]
    return np.fft.irfft(Y, n) * n / len(x)


def through(x: np.ndarray, how: tuple, rng) -> np.ndarray:
    """A clean voice (48 kHz) → what the console gets (48 kHz int16)."""
    dist, rt60, snr, ns, lost = how
    y = _fft_convolve(np.concatenate([np.zeros(RATE // 2), x, np.zeros(RATE // 2)]),
                      room(dist * rng.uniform(0.8, 1.2), rt60, rng))
    pink = np.fft.rfft(rng.normal(size=len(y)))
    pink[1:] /= np.sqrt(np.arange(1, len(pink)))
    pink[: int(80 * len(y) / RATE)] = 0           # no phone hears below this
    pink = np.fft.irfft(pink, len(y))
    loud = np.sqrt(np.mean(y[RATE // 2: RATE // 2 + len(x)] ** 2))
    y = y + pink / pink.std() * loud / 10 ** (snr / 20)
    if ns:
        y = suppress(y)
    y = y / np.abs(y).max() * rng.uniform(0.1, 0.5)
    y = (y * 32767).astype("<i2")
    return y if lost is None else opus(y, lost, rng)


# ─── what a call does with it ────────────────────────────────────────────


def to16(y48: np.ndarray) -> np.ndarray:
    from backend.calls.audio import to_stt

    return to_stt(y48).astype("float32") / 32768.0


def heard(y48: np.ndarray, vad):
    """→ (trimmed 16 kHz float32, seconds of speech), as in voice.transcribe_file."""
    from backend import vad as V

    x = to16(y48)
    segs = vad.segments(x)
    return V.trim(x, segs), round(sum(b - a for a, b in segs), 2)


def load(p: Path) -> np.ndarray:
    import wave

    with wave.open(str(p)) as w:
        return upsample(np.frombuffer(w.readframes(w.getnframes()), "<i2") / 32768.0, w.getframerate())


def cmd_gen(a) -> None:
    import speaker_eval
    from kokoro_onnx import Kokoro

    from backend import voice

    speaker_eval.cmd_gen(a)
    k = Kokoro(str(Path(a.kokoro_dir) / "kokoro-v1.0.onnx"), str(Path(a.kokoro_dir) / "voices-v1.0.bin"))
    for v in speaker_eval.english_voices(k):
        for i, (s, speed) in enumerate(MORE):
            p = Path(a.out) / f"{v}__testm{i}.wav"
            if not p.exists():
                x, rate = k.create(s, voice=v, speed=speed, lang="en-gb" if v[0] == "b" else "en-us")
                p.write_bytes(voice.wav_bytes(x, rate))
        print(" ", v, flush=True)


def embed_all(a) -> dict:
    """{how: {voice: {clip: (embedding, speech_s)}}}"""
    from concurrent.futures import ThreadPoolExecutor

    from backend import speaker, vad

    model = Path(a.voice_dir)
    emb, silero = speaker.SherpaEmbedder(model / "speaker"), vad.SileroVAD(model / "vad")
    clips = sorted(Path(a.clips).glob("*.wav"))
    out: dict = {}

    def one(job):
        i, (name, how, p) = job
        y = through(load(p), how, np.random.default_rng(i))
        x, sp = heard(y, silero)
        return name, p, (emb.embed(x) if len(x) > speaker.RATE // 4 else None, sp)

    jobs = [(name, how, p) for name, how in {"console": CONSOLE, **PHONES}.items() for p in clips
            if name != "console" or "__enroll" in p.name]
    with ThreadPoolExecutor(a.jobs) as ex:
        for name, p, r in ex.map(one, enumerate(jobs)):
            v, clip = p.stem.split("__")
            out.setdefault(name, {}).setdefault(v, {})[clip] = r
    return out


def cmd_run(a) -> None:
    from backend import speaker

    cache = Path(a.cache) if a.cache else None
    if cache and cache.exists():
        E = np.load(cache, allow_pickle=True)["E"].item()
    else:
        E = embed_all(a)
        if cache:
            np.savez(cache, E=np.array(E, dtype=object))

    def print_of(how: str, v: str):
        return speaker._unit(np.mean([E[how][v][f"enroll{i}"][0] for i in range(5)], axis=0))

    names = sorted(E["console"])
    enrol = {"console": {v: print_of("console", v) for v in names},
             "call": {v: print_of("speaker, 1 m", v) for v in names}}
    enrol["both"] = {v: speaker._unit(enrol["console"][v] + enrol["call"][v]) for v in names}
    rep: dict = {}
    for src, prints in enrol.items():
        for how in PHONES:
            for lo, hi in ((0.5, 1.0), (1.0, 1.5), (1.5, 2.5), (2.5, 99)):
                g, i_all, i_near = [], [], []
                for v in names:
                    for clip, (e, sp) in E[how][v].items():
                        if not clip.startswith("test") or e is None or not lo <= sp < hi:
                            continue
                        for t in names:
                            s = float(np.dot(e, prints[t]))
                            (g if t == v else i_all).append(s)
                            if t != v and t[:2] == v[:2]:
                                i_near.append(s)
                if not g:
                    continue
                sure, maybe = speaker.PHONE.sure, speaker.PHONE.probable
                q = lambda s, p: round(float(np.percentile(s, p)), 3)      # noqa: E731
                rep.setdefault(src, {}).setdefault(how, {})[f"{lo}-{hi}s"] = {
                    "n": len(g), "same_p5": q(g, 5), "same_p50": q(g, 50), "other_p99": q(i_all, 99),
                    "near_p95": q(i_near, 95), "near_p99": q(i_near, 99),
                    "sure": round(np.mean(np.array(g) >= sure), 3),
                    "sure_or_probably": round(np.mean(np.array(g) >= maybe), 3),
                    "wrong_sure": round(np.mean(np.array(i_all) >= sure), 4),
                    "wrong_sure_near": round(np.mean(np.array(i_near) >= sure), 4),
                    "wrong_probably_near": round(np.mean(np.array(i_near) >= maybe), 4)}
    for src, hows in rep.items():
        print(f"\nenrolled with: {src}")
        for how, bs in hows.items():
            for b, r in bs.items():
                print(f"  {how:26} {b:9}", " ".join(f"{k}={v}" for k, v in r.items()))
    if a.json:
        Path(a.json).write_text(json.dumps(rep, indent=1))


def cmd_talk(a) -> None:
    """Whole sentences through transcribe_file, one after the other as on a call."""
    import asyncio
    import collections
    import tempfile

    from backend import speaker, voice

    voice.VOICE_DIR = Path(a.voice_dir)
    clips = Path(a.clips)
    names = sorted({p.name.split("__")[0] for p in clips.glob("*.wav")})
    emb = speaker.embedder()
    rng = np.random.default_rng(5)
    prints = {v: {"display": v.replace("_", " ").capitalize(), "model": speaker.MODEL_ID, "embedding": speaker._unit(
        np.mean([emb.embed(to16(through(load(clips / f"{v}__enroll{i}.wav"), CONSOLE, rng))) for i in range(5)], axis=0))}
        for v in names}
    house: list[str] = []
    speaker.enrolled = lambda: {v: prints[v] for v in house}
    speaker._log_scores = lambda _rec: None
    one, two = ["test3", "test4", "test5", "test6", "test7", "testm8", "testm9"], ["test2", "test3", "testm4", "testm5", "testm6"]
    table: dict = collections.defaultdict(collections.Counter)
    took: dict = collections.defaultdict(list)

    async def compared(x):
        """With and without voice ID, in either order: what does it add?"""
        some, order = list(house), rng.permutation(2)
        for on in order:
            house[:] = some if on else []
            t0 = time.perf_counter()
            out = await say(x)
            ms = (time.perf_counter() - t0) * 1000
            if on:
                got, with_ms = out, ms
            else:
                without_ms = ms
        house[:] = some
        took["added"].append(with_ms - without_ms)
        return got

    async def say(x):
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
            tmp.write(voice.wav_bytes(x, 16000))
        res = await voice.transcribe_file(Path(tmp.name), ".wav", len(x), '{"mode": "call"}')
        took["words"].append(res["ms"])
        sp = res.get("speaker") or {}
        if house:
            took["late"].append(100.0 * (sp.get("speaker") == "short" and "ms" not in sp))
        if "ms" in sp:
            took["voice"].append(sp["ms"] + sp.get("diar_ms", 0))
        return sp.get("speaker"), [t["speaker"] for t in sp.get("turns") or [] if t["speaker"] != "overlapping"]

    async def go():
        voice.engines()
        for warm in range(3):
            await say(to16(through(load(clips / f"{names[0]}__test5.wav"), PHONES["at the ear"], rng)))
        took.clear()
        for how, phone in PHONES.items():
            for _ in range(a.n):
                f, m = ([n for n in rng.permutation(names) if n[1] == s] for s in "fm")
                house[:] = f[:2] + m[:2]
                x, y = rng.permutation(house)[:2]
                guest = rng.choice(f[2:] + m[2:])
                for kind, who in (("one person", [x]), ("a guest", [guest]), ("two people", [x, y]), ("one and a guest", [x, guest])):
                    parts = []
                    for v in who:
                        parts += [load(clips / f"{v}__{rng.choice(one if len(who) == 1 else two)}.wav"),
                                  np.zeros(int(RATE * rng.uniform(0.15, 0.5)))]
                    verdict, turns = await compared(to16(through(np.concatenate(parts[:-1]), phone, rng)))
                    want = [v if v in house else "unknown" for v in who]
                    plain = [t.removeprefix("probably:") for t in turns]
                    if turns:
                        got = ("split right" if plain == want else "split, WRONG NAME"
                               if set(plain) - set(who) - {"unknown"} else "split, a name missing or too much")
                    elif verdict in house:
                        got = "named" if verdict in who else "WRONG NAME"
                    elif str(verdict).startswith("probably:"):
                        got = "probably" if verdict[9:] in who else "probably, wrong"
                    else:
                        got = "no name"
                    table[(how, kind)][got] += 1

    asyncio.run(go())
    for (how, kind), c in table.items():
        print(f"{how:26} {kind:16}", ", ".join(f"{k} {100 * n / a.n:.0f}%" for k, n in c.most_common()))
    for k, v in took.items():
        if k == "late":
            print(f"not ready in time: {np.mean(v):.1f}%")
            continue
        print(f"{k:6} ms: p50 {np.percentile(v, 50):.0f}, p95 {np.percentile(v, 95):.0f}, max {max(v):.0f}")


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("gen")
    g.add_argument("--kokoro-dir", default=os.path.expanduser("~/.cache/alice-console/voice/kokoro"))
    g.add_argument("--out", required=True)
    r = sub.add_parser("run")
    r.add_argument("--clips", required=True)
    r.add_argument("--voice-dir", default=os.path.expanduser("~/.cache/alice-console/voice"))
    r.add_argument("--jobs", type=int, default=4)
    r.add_argument("--cache", help="keep the embeddings here")
    r.add_argument("--json")
    t = sub.add_parser("talk")
    t.add_argument("--clips", required=True)
    t.add_argument("--voice-dir", default=os.path.expanduser("~/.cache/alice-console/voice"))
    t.add_argument("-n", type=int, default=40, help="sentences of each kind per phone")
    a = ap.parse_args()
    {"gen": cmd_gen, "run": cmd_run, "talk": cmd_talk}[a.cmd](a)


if __name__ == "__main__":
    main()
