#!/usr/bin/env python3
"""Playwright: conversation mode keeps listening after a send whose tail was
a re-hearing (live 2026-12-21 19:51: "once it decided to send, it never
started recording again, even though I started talking again").

Local temp console, statussite mode, fakes only. Chromium's fake mic plays a
WAV; the streaming-STT socket (WS /api/voice/stream) is scripted here, per
stream in the order the page opens them:

  1  "turn off"                      → final "Turn off."  → sent (turn 1)
  2  "off now" while Alice thinks    → partials confirm a supersede; its final
                                       pass is "Turn off." (no new word) and
                                       lands late → the turn stands (unsupersede)
  3  a breath, opened before 2's final → dropped with the unsupersede
  4  "what about the fan" at 20 s    → must be heard and sent (turn 2)

Before the fix the turn machine dropped stream 3 without telling the page,
which kept feeding every later word into it: stream 4 never opened.

    python3 apps/alice-console/scripts/verify_conv_rearm.py --out /tmp/rearm-shots
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify_local_backends as vlb  # noqa: E402
import verify_turn_taking as vtt  # noqa: E402

SECS = 30.0
THINK_S = 10.0
BURSTS = [(1.0, 1.2, 1), (4.9, 0.8, 1), (8.4, 1.6, 0.6), (20.0, 1.6, 1)]
# Per stream: words [(w, start_s, end_s)] on the stream's own clock (pre-roll
# included), the final pass's text, and how late the final lands.
STREAMS = [
    ([("turn", 0.6, 0.9), ("off", 1.0, 1.3)], "Turn off.", 0.0),
    ([("off", 0.55, 0.75), ("now", 0.8, 1.05)], "Turn off.", 2.5),
    ([], "", 0.0),
    ([("what", 0.6, 0.8), ("about", 0.85, 1.1), ("the", 1.15, 1.25), ("fan", 1.3, 1.6)],
     "What about the fan?", 0.0),
]
RATE = 16000                    # the page streams 16 kHz pcm16


def status_site(rows: list[dict], sends: list[dict]) -> FastAPI:
    app = FastAPI()

    @app.get("/api/chat")
    async def get_chat(limit: int = 200):
        return {"messages": rows[-limit:]}

    @app.post("/api/chat")
    async def post_chat(req: Request):
        d = await req.json()
        sends.append({**d, "_t": time.monotonic()})
        row = {"from": "jason", "at": datetime.now(timezone.utc).isoformat(), "text": d["text"]}
        for k in ("client_id", "input"):
            if d.get(k):
                row[k] = d[k]
        rows.append(row)

        async def reply():
            await asyncio.sleep(THINK_S)
            rows.append({"from": "alice", "at": datetime.now(timezone.utc).isoformat(), "kind": "reply",
                         "in_reply_to": row["at"], "text": "Okay, noted."})
        asyncio.get_running_loop().create_task(reply())
        return {"ok": True}

    @app.get("/api/events")
    async def events():
        async def gen():
            yield b'data: {"type":"snapshot"}\n\n'
            while True:
                await asyncio.sleep(15)
                yield b": keepalive\n\n"
        return StreamingResponse(gen(), media_type="text/event-stream")
    return app


async def run(base: str, wav: Path, out: Path, sends: list[dict]) -> list[str]:
    from playwright.async_api import async_playwright

    fails: list[str] = []
    opened: list[str] = []
    cancelled: list[str] = []
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=[
            "--no-sandbox", "--disable-dev-shm-usage", "--autoplay-policy=no-user-gesture-required",
            "--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream",
            f"--use-file-for-fake-audio-capture={wav}"])
        ctx = await browser.new_context(viewport={"width": 1280, "height": 860})
        await ctx.grant_permissions(["microphone"], origin=base)
        page = await ctx.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        loop = asyncio.get_running_loop()

        def on_stream(ws):
            cur = {"id": None, "n": -1, "samples": 0, "next": 0.4}

            def partial():
                words, _, _ = STREAMS[cur["n"]] if cur["n"] < len(STREAMS) else ([], "", 0)
                audio_s = cur["samples"] / RATE
                heard = [[w, s, e] for w, s, e in words if e + 0.15 <= audio_s]
                ws.send(json.dumps({"type": "partial", "id": cur["id"], "text": " ".join(w for w, _, _ in heard),
                                    "words": heard, "stable": len(heard), "audio_ms": int(audio_s * 1000),
                                    "stable_ms": int(audio_s * 1000)}))

            def on_msg(msg):
                if isinstance(msg, (bytes, bytearray)):
                    if cur["id"] is None:
                        return
                    cur["samples"] += len(msg) // 2
                    while cur["samples"] / RATE >= cur["next"]:
                        cur["next"] += 0.4
                        partial()
                    return
                d = json.loads(msg)
                if d.get("type") == "start":
                    opened.append(d["id"])
                    cur.update(id=d["id"], n=len(opened) - 1, samples=0, next=0.4)
                elif d.get("type") == "cancel":
                    cancelled.append(d["id"])
                    if d["id"] == cur["id"]:
                        cur["id"] = None
                elif d.get("type") == "final" and d.get("id") == cur["id"]:
                    n = cur["n"]
                    _, text, delay = STREAMS[n] if n < len(STREAMS) else ([], "", 0)
                    res = {"text": text, "ms": 5, "clip_id": f"clip-{n}", "speech_s": 1.0,
                           **({"speaker": {"speaker": "jason", "score": 0.8}, "voice_token": f"tok-{n}"} if text
                              else {"noise": True})}
                    frame = json.dumps({"type": "final", "id": d["id"], "result": res})
                    loop.call_later(delay, ws.send, frame)
                    cur["id"] = None
            ws.on_message(on_msg)

        await page.route_web_socket("**/api/voice/stream", on_stream)
        await vtt._login(page, base)
        chat = page.locator("alice-chat")
        conv = chat.locator(".voice-btn.conv")
        await conv.wait_for(state="visible", timeout=10000)
        n0 = len(sends)
        t0 = time.monotonic()
        await conv.click()
        shots = {"thinking": 6.0, "speaking": 15.5, "hearing": 21.0}
        while time.monotonic() - t0 < SECS - 1:
            el = time.monotonic() - t0
            for name, at in list(shots.items()):
                if el >= at:
                    await page.screenshot(path=str(out / f"rearm-{name}.png"))
                    del shots[name]
            await page.wait_for_timeout(100)
        await page.screenshot(path=str(out / "rearm-after.png"))
        voice = [s["text"] for s in sends[n0:] if s.get("input") == "voice"]
        print(f"  streams opened={len(opened)} cancelled={len(cancelled)} sent={voice}", flush=True)
        if voice[:1] != ["Turn off."]:
            fails.append(f"first turn not sent once: {voice}")
        if "What about the fan?" not in voice:
            fails.append(f"conversation went deaf: the 20 s utterance was never sent (sent={voice}, "
                         f"streams opened={len(opened)})")
        if len(voice) != 2:
            fails.append(f"want exactly two sends, got {voice}")
        if await conv.get_attribute("aria-pressed") != "true":
            fails.append("conversation mode switched itself off")
        if errors:
            fails.append(f"page errors: {errors[:3]}")
        await browser.close()
    return fails


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/rearm-shots")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    os.environ["ALICE_CONSOLE_VOICE"] = "fake"
    rows: list[dict] = []
    sends: list[dict] = []
    ports = {"status": vlb.free_port(), "llama": vlb.free_port()}
    assert vlb.serve(status_site(rows, sends), ports["status"])
    vtt.PERIOD_S = SECS
    with tempfile.TemporaryDirectory() as td:
        wav = Path(td) / "mic.wav"
        vtt.make_wav(wav, BURSTS)
        root = Path(td) / "root"
        root.mkdir()
        bindir = Path(td) / "bin"
        bindir.mkdir()
        proc, base = vlb.start_console(root, "statussite", ports, bindir)
        try:
            fails = asyncio.run(run(base, wav, out, sends))
        finally:
            proc.terminate()
            proc.wait(10)
    for f in fails:
        print("FAIL", f)
    print(f"screenshots: {out}")
    print("OK" if not fails else f"{len(fails)} failure(s)")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
