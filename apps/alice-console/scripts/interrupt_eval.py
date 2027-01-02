#!/usr/bin/env python3
"""What stops a book, and Alice's own voice: noises, people, an echo, a television (CPU only).

    interrupt_eval.py --kokoro-dir ~/.cache/alice-console/voice/kokoro --esc50 /tmp/ESC-50 [--per 16] [--json out.json]

``--esc50``: a copy of https://github.com/karolpiczak/ESC-50 (recorded noises, for non-commercial use):
``meta/esc50.csv`` and ``audio/``. Everything else is made here: computer voices say short and long things, near the
phone and from across the room; a book is read by another one, and comes back as an echo 12 to 30 dB below itself.

Each scene goes through a room, a phone's noise suppression and Opus (call_voice_eval.py), and then through what a call
does with it: calls/ear.py, calls/turn_driver.mjs, stream_stt.py with the real recogniser, on a clock of its own. For
the book it says how often it stopped, how often it stayed so, and when; for her voice, how often she was
interrupted. Numbers for one version of the rules against another, no more: real rooms differ.
"""
from __future__ import annotations

import argparse
import base64
import collections
import csv
import json
import subprocess
import sys
import wave
import zlib
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any, Iterator

import numpy as np

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]

from call_voice_eval import _fft_convolve, opus, room, suppress, upsample  # noqa: E402

RATE, PART = 48000, 683
AT_S = 3.0                   # so long after the beginning of a scene the sound comes
LOOK_S, FINAL_S = 0.12, 0.25     # what the recogniser takes
NOISES = ("coughing sneezing breathing laughing crying_baby clapping door_wood_knock door_wood_creaks mouse_click keyboard_typing "
          "footsteps glass_breaking dog cat vacuum_cleaner drinking_sipping can_opening washing_machine siren car_horn").split()
VOICES = ["am_michael", "af_heart", "bm_george", "af_bella", "am_adam", "af_nicole"]
SAY = ["Stop.", "Wait.", "Pause.", "Hold on.", "Alice?", "Hey Alice.", "No.", "What?", "Alice, stop.", "Pause the book.", "Who was that?",
       "Wait, what did he say?", "Can you go back a bit?", "What time is it?", "Is that the end?", "Turn it down a little, please.",
       "I didn't get that last part, say it again.", "Honey, have you seen my keys?"]
READ = ("The road went on for a long time between the fields, and nobody spoke. At last the old man stopped, put down his bag, and looked "
        "at the house on the hill. It had been white once. Now the paint was gone, the windows were dark, and a tree had grown through "
        "the roof of the kitchen. We should go in before the rain, he said, and nobody could think of a reason why not. Inside it smelled "
        "of dust and apples. There was a table with four chairs, and on the table lay a letter that had never been opened. ")
SOUND: dict[str, np.ndarray] = {}
SCENES: list[tuple[str, str, dict[str, Any]]] = []


def speech(folder: Path) -> None:
    from kokoro_onnx import Kokoro

    k = Kokoro(str(folder / "kokoro-v1.0.onnx"), str(folder / "voices-v1.0.bin"))

    def say(text: str, voice: str, speed: float = 1.0) -> np.ndarray:
        x, rate = k.create(text, voice=voice, speed=speed, lang="en-gb" if voice[0] == "b" else "en-us")
        return upsample(np.asarray(x, "float64"), rate)

    for v in VOICES:
        for i, text in enumerate(SAY):
            SOUND[f"{v} {i}"] = say(text, v)
    book = np.concatenate([say(READ, "bm_george", 0.95), say(READ, "bm_lewis", 0.95)])
    SOUND["book"] = book / np.sqrt(np.mean(book ** 2)) * 10 ** (-22 / 20)
    SOUND["tv"] = np.concatenate([say(READ, "am_echo", 1.1), say(READ, "af_sarah", 1.1)])


def scenes(esc: Path, per: int) -> Iterator[tuple[str, str, dict[str, Any]]]:
    rows = list(csv.DictReader((esc / "meta/esc50.csv").open()))
    for kind in NOISES:
        for r in [r for r in rows if r["category"] == kind][:per]:
            with wave.open(str(esc / "audio" / r["filename"])) as w:
                x, rate = np.frombuffer(w.readframes(w.getnframes()), "<i2") / 32768, w.getframerate()
            SOUND[r["filename"]] = upsample(x, rate)
            yield "noise", kind, {"key": r["filename"], "db": -22}
    for v in VOICES:
        for i in range(len(SAY)):
            for what, how in (("near", {"db": -28}), ("quiet, 2 m away", {"db": -42, "far": 2.0}), ("near, and an echo at -20 dB", {"db": -28, "echo": -20})):
                yield "speech", what, {"key": f"{v} {i}", **how}
    for db in (-30, -20, -12):
        for j in range(12):
            yield "echo", f"{db} dB", {"echo": db, "secs": 12, "seed": j}
    for db in (-50, -40):
        for j in range(6):
            yield "tv", f"{db} dB", {"key": "tv", "cut": (j * 4, j * 4 + 8), "db": db, "far": 3.0, "secs": 13}


def scene(*, key: str = "", db: float = 0, far: float = 0.3, echo: "float | None" = None, secs: float = 0, cut: Any = None,
          seed: int = 0) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """What comes in while the book plays, the same without its echo, and the book as it is played."""
    rng = np.random.default_rng(zlib.crc32(f"{key} {db} {echo} {cut} {seed}".encode()))
    x = SOUND[key].astype("float64") if key else np.zeros(0)
    x = x[int(cut[0] * RATE):int(cut[1] * RATE)] if cut else x
    n = int((secs or AT_S + len(x) / RATE + 3) * RATE)
    out = rng.normal(size=n) * 10 ** (-62 / 20)
    if len(x):
        tenths = np.sqrt(np.mean(x[:len(x) // 4800 * 4800].reshape(-1, 4800) ** 2, axis=1))
        x = x / tenths.max() * 10 ** (db / 20)
        y = _fft_convolve(np.concatenate([x, np.zeros(RATE // 4)]), room(far, 0.4, rng))
        y = (y * np.sqrt(np.mean(x ** 2) / np.mean(y[:len(x)] ** 2)))[:n - int(AT_S * RATE)]
        out[int(AT_S * RATE):int(AT_S * RATE) + len(y)] += y
    book = SOUND["book"]
    begin = int(rng.integers(0, max(1, len(book) - n)))
    book = book[begin:begin + n]
    line = lambda x: opus((np.clip(suppress(x), -1, 1) * 32767).astype("<i2"), 0.0, rng)[:n]      # noqa: E731
    alone = both = line(out)
    if echo is not None:
        late, back = int(0.28 * RATE), _fft_convolve(book, room(0.5, 0.4, rng))
        out[late:] += (back / np.sqrt(np.mean(back ** 2)) * np.sqrt(np.mean(book ** 2)) * 10 ** (echo / 20))[:n - late]
        both = line(out)
    return both, alone, (book * 32767).astype("<i2")


def play(job: tuple[int, str]) -> dict[str, float]:
    """One scene over the book, or over her voice. When (s after the sound) what happened."""
    from backend import stream_stt, vad, voice
    from backend.calls.delay import Echo
    from backend.calls.ear import Ear, level, to_stt

    i, over = job
    mic, alone, book = scene(**SCENES[i][2])
    stt, v = voice.engines()[0], vad.vad()
    node = subprocess.Popen(["node", str(Path(__file__).resolve().parents[1] / "backend/calls/turn_driver.mjs")],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    ear, echo, got = Ear(v.stream()), Echo(), {}
    ring: collections.deque[np.ndarray] = collections.deque(maxlen=24)
    parts, finals, stream, look, playing, sent, quiet, last, t = [], [], None, None, True, False, 0.0, 0.0, 0.0

    def ask(what: str, **req: Any) -> None:
        nonlocal stream, look, playing, sent
        node.stdin.write(json.dumps({"t": what, "at": round(t * 1000), **req}) + "\n")
        node.stdin.flush()
        for e in json.loads(node.stdout.readline())["fx"]:
            do = e["do"]
            if do == "stream_start":
                stream = stream_stt.StreamSession(e["id"], stt, v)
                stream.eager = True
                y = np.concatenate(ring)[-e["samples"]:]
                stream.add(to_stt(y).tobytes())
            elif do in ("stream_final", "stream_cancel"):
                if stream is not None and do == "stream_final":
                    finals.append((t + FINAL_S, stream))
                stream = look = None
            elif do == "speech" and over == "book" and playing:
                got["stopped"], playing = t - AT_S, False
                sent |= e["stop"]
            elif do == "send":
                sent |= not e["agrees"]
            elif do in ("duck", "stop_tts") and over == "her":
                got.setdefault("stopped", t - AT_S)

    ask("start", interrupt="word", wait=700)
    if over == "her":
        ask("tts_started")
    for j in range(len(mic) // PART):
        t, b = (j + 1) * PART / RATE, book[j * PART:(j + 1) * PART]
        last = t if playing else last
        x = (mic if t - last < 0.28 else alone)[j * PART:(j + 1) * PART]
        ear.careful = over == "book" and playing
        began = ear.hear(x, level(b) if playing else -120.0)
        parts.append(x)
        if ear.careful:
            echo.hear(x, b)
            if ear.lasting:
                got["stopped"], playing = t - AT_S, False
        if len(parts) >= 3 or began:
            ring.append(np.concatenate(parts))
            parts = []
            if stream is not None:
                stream.add(to_stt(ring[-1]).tobytes())
            ask("pcm", rate=RATE, b64=base64.b64encode(ring[-1].astype("<i2").tobytes()).decode(), playing=playing, busy=over == "her",
                voice=began if playing else began or None, talking=ear.talking, unsure=True)
        if look is not None and t >= look[0]:
            (_, of, out), look = look, None
            if of is stream:
                ask("partial", id=of.id, msg=out)
        if stream is not None and look is None and stream.due():
            out = stream.partial()
            if over == "book" and playing and out["words"] and (only := echo.is_all) is not False:
                out |= {"words": [], "text": "", "stable": 0}
                if only:
                    ear.was_hers()
            look = t + LOOK_S, stream, out
        for f in [f for f in finals if t >= f[0]]:
            finals.remove(f)
            x16 = f[1].audio()
            segs = v.segments(x16)
            secs = vad.speech_after(segs, 0)
            ask("final", id=f[1].id, res={"text": "", "noise": True} if secs < vad.MIN_SPEECH_S
                else {"text": stt.words_of(vad.trim(x16, segs))[0], "speech_s": secs})
        if playing or finals or stream is not None and stream.words:
            quiet = t
        if not playing and not sent and t - quiet >= 2:
            got["went_on"], playing = t - AT_S, True
    if not playing and not sent:               # the scene is over sooner
        got["went_on"] = quiet + 2 - AT_S
    node.kill()
    return got


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--kokoro-dir", type=Path, required=True)
    ap.add_argument("--esc50", type=Path, required=True)
    ap.add_argument("--per", type=int, default=16, help="so many of each noise")
    ap.add_argument("--jobs", type=int, default=8)
    ap.add_argument("--json", type=Path)
    a = ap.parse_args()
    speech(a.kokoro_dir)
    SCENES.extend(scenes(a.esc50, a.per))
    jobs = [(i, over) for over in ("book", "her") for i, s in enumerate(SCENES) if over == "book" or s[0] in ("noise", "speech") and "echo" not in s[2]]
    with ProcessPoolExecutor(a.jobs) as pool:      # they inherit the sounds (fork)
        got = list(pool.map(play, jobs, chunksize=4))
    table = collections.defaultdict(list)
    for (i, over), g in zip(jobs, got):
        table[over, SCENES[i][0], "" if SCENES[i][0] == "noise" else SCENES[i][1]].append(g)
    for (over, kind, how), gs in table.items():
        when = [g["stopped"] for g in gs if "stopped" in g]
        line = f"{over:5}{kind:7}{how:29}{len(when):4} of {len(gs):3} stopped it"
        if over == "book":
            line += f", {sum('stopped' in g and 'went_on' not in g for g in gs):3} for good"
        print(line + (f", after {np.median(when):.2f} s (9 in 10 under {np.percentile(when, 90):.2f})" if when and kind == "speech" else ""))
    if a.json:
        a.json.write_text(json.dumps([{"over": o, "kind": SCENES[i][0], "how": SCENES[i][1], **g} for (i, o), g in zip(jobs, got)]))


if __name__ == "__main__":
    main()
