#!/usr/bin/env python3
"""Real-engine side of scripts/conv_stream_replay.mjs (JSON lines on stdio).

Holds one clip and one ``stream_stt.StreamSession`` with the host's real
engines (Parakeet / Silero, CPU), so the replay measures true partial
latencies. Read-only: no clip log, no speaker ID, no voiceprint or cluster
learning (the final pass here is Silero trim + STT only).

  {"op": "load", "wav": path}            → {"n", "rate", "truth": [[w, s, e]]}
  {"op": "start", "id"}                  → {}
  {"op": "feed", "to": sample}           → {"due"}
  {"op": "add", "pcm": base64 int16}     → {"due"}        (instead of feed: any sound)
  {"op": "partial"}                      → the partial message (+ "ms")
  {"op": "final"}                        → {"text", "ms", "noise"}
  {"op": "cancel"}                       → {}

``truth``: the whole clip through the same Silero mask + recogniser, once
(the reference for "his last word").

Run with the console venv from apps/alice-console (``-m``-free: it puts
its parent on sys.path).
"""
from __future__ import annotations

import base64
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend import stream_stt as S  # noqa: E402
from backend import vad as V  # noqa: E402
from backend import voice  # noqa: E402


def main() -> None:
    stt, _ = voice.engines()
    stt._load()
    v = V.vad()
    x = None
    sess = None
    fed = 0
    for line in sys.stdin:
        cmd = json.loads(line)
        op = cmd["op"]
        out: dict = {}
        if op == "load":
            import numpy as np

            x = voice.load_clip(Path(cmd["wav"])).astype("float32")
            # A warm mic: room tone before (the VAD's floor settles, as it
            # has by the time he speaks) and after (the stream runs on past
            # the clip). Room tone = the clip's quietest 300 ms, looped.
            w, hop = int(0.3 * S.RATE), int(0.05 * S.RATE)
            if len(x) > w:
                rms = [float(np.sqrt((x[i:i + w] ** 2).mean())) for i in range(0, len(x) - w, hop)]
                q0 = int(np.argmin(rms)) * hop
            else:
                q0 = 0
            room = x[q0:q0 + w]
            loop = lambda secs: np.tile(room, int(secs / 0.3) + 2)[: int(secs * S.RATE)]  # noqa: E731
            head, tail = float(cmd.get("head_s") or 0), float(cmd.get("tail_s") or 0)
            x = np.concatenate([loop(head), x, loop(tail)])
            segs = v.segments(x) if v is not None else [(0.0, len(x) / S.RATE)]
            y = np.zeros_like(x)
            for s, e in V.kept_spans(len(x), segs, S.MASK_PAD_S):
                y[s:e] = x[s:e]
            _t, ws = stt.words_of(y)
            out = {"n": len(x), "rate": S.RATE, "truth": [[w, s, e] for w, s, e in ws], "quiet_at": q0,
                   "silero": [[round(a, 2), round(b, 2)] for a, b in segs]}
        elif op == "start":
            sess = S.StreamSession(cmd.get("id", "s"), stt, v)
            fed = int(cmd.get("from", 0))
        elif op == "feed":
            to = int(cmd["to"])
            if sess is not None and to > fed:
                sess.add_float(x[fed:to])
                fed = to
            out = {"due": bool(sess and sess.due())}
        elif op == "add":                          # frames as the browser passes them on
            sess.add(base64.b64decode(cmd["pcm"]))
            out = {"due": bool(sess.due())}
        elif op == "partial":
            out = sess.partial()
        elif op == "final":
            t0 = time.perf_counter()
            a = sess.audio()
            info = V.analyze(a)
            text = ""
            if not info["noise"]:
                text, _ = stt.words_of(V.trim(a, info["segments"]))
            out = {"text": text, "noise": info["noise"], "ms": round((time.perf_counter() - t0) * 1000, 1)}
            sess = None
        elif op == "cancel":
            sess = None
        sys.stdout.write(json.dumps(out) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
