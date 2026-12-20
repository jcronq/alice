#!/usr/bin/env python3
"""Playwright: adaptive end of turn + noise in conversation mode — fakes only.

Chromium fake mic plays a WAV per case; every /transcribe goes to the real
console (fake STT + fake VAD, which rejects high squeal-like tones as
non-speech the way Silero does) and the response text is then rewritten per
case, so the scripted transcript is what a cut-off sentence would give.

  filler_resume  "Yeah, uh" · 1.2 s pause · more words → ONE message, merged
                 (the merged clip is re-transcribed as one), nothing sent
                 for the first part alone
  complete       "Turn off the kitchen lights." twice, same 1.2 s pause →
                 ONE message (a mid-thought pause under 1.5 s doesn't end the
                 turn, even after a finished sentence; 2026-12-20)
  complete_apart the same two sentences 2.6 s apart → TWO messages
  stt_merge      the same 1.0 s pause, but the first clip's /transcribe takes
                 1.2 s (he's talking again before it returns) → ONE message
  short_held     two clips 3 s apart whose voice is "too short to identify"
                 → TWO held bubbles, both kept (a newer one used to delete
                 the older one)
  filler_alone   "Turn on the lights and" then silence → still sent, once,
                 after the longer (1.8 s) window
  squeal         a squeal on its own → no message (server: noise)
  squeal_gap     "Yeah, uh" · squeal in the pause · silence → the squeal
                 neither merges nor becomes a message; "Yeah, uh" is sent

Desktop, statussite backend. Screenshots per case.

    python3 apps/alice-console/scripts/verify_conv_endpointing.py --out /tmp/endpoint-shots
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import random
import struct
import sys
import tempfile
import time
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify_conv_followup as vf  # noqa: E402  (fake status-site, login)
import verify_local_backends as vlb  # noqa: E402

PERIOD_S = 20.0


def make_wav(path: Path, parts: list[tuple[float, float, str]], rate: int = 48000) -> None:
    """parts: (at_s, len_s, "speech"|"squeal")."""
    rnd = random.Random(5)
    frames = bytearray()
    ph = 0.0
    for i in range(int(rate * PERIOD_S)):
        t_abs = i / rate
        s = rnd.uniform(-1, 1) * 0.002
        for at, ln, kind in parts:
            if at <= t_abs < at + ln:
                t = t_abs - at
                edge = min(1.0, t / 0.03, (ln - t) / 0.03)
                if kind == "speech":
                    ph += 2 * math.pi * (140 + 25 * math.sin(2 * math.pi * 0.7 * t)) / rate
                    env = 0.55 + 0.45 * math.sin(2 * math.pi * 4.0 * t) ** 2
                    s += 0.22 * env * edge * sum(math.sin(k * ph) / k for k in range(1, 9))
                else:  # squeal: a warbling ~3.4 kHz tone
                    ph += 2 * math.pi * (3400 * (1 + 0.05 * math.sin(2 * math.pi * 6 * t))) / rate
                    s += 0.25 * edge * math.sin(ph)
        frames += struct.pack("<h", int(max(-1, min(1, s)) * 32767))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(frames))


CASES = {
    #             parts                                                    first text            merged text
    "filler_resume": ([(1.0, 1.0, "speech"), (3.2, 1.4, "speech")], "Yeah, uh", "Yeah, uh, another idea for the lights."),
    "complete": ([(1.0, 1.4, "speech"), (3.6, 1.4, "speech")], "Turn off the kitchen lights.",
                 "Turn off the kitchen lights. Turn off the kitchen lights."),
    "stt_merge": ([(1.0, 1.4, "speech"), (3.4, 1.4, "speech")], "Turn off the kitchen lights.",
                  "Turn off the kitchen lights. Turn off the kitchen lights."),
    "complete_apart": ([(1.0, 1.4, "speech"), (5.0, 1.4, "speech")], "Turn off the kitchen lights.", None),
    "short_held": ([(1.0, 1.4, "speech"), (5.4, 1.4, "speech")], "Turn off the kitchen lights.", None),
    "filler_alone": ([(1.0, 1.4, "speech")], "Turn on the lights and", None),
    "squeal": ([(1.0, 1.2, "squeal")], "Yeah, yeah, yeah.", None),
    "squeal_gap": ([(1.0, 1.0, "speech"), (2.9, 0.6, "squeal")], "Yeah, uh", "Yeah, uh, yeah yeah."),
}


async def one_case(p, base, out, name, wav, first, merged, sent) -> list[str]:
    fails: list[str] = []
    browser = await p.chromium.launch(headless=True, args=[
        "--no-sandbox", "--disable-dev-shm-usage", "--autoplay-policy=no-user-gesture-required",
        "--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream",
        f"--use-file-for-fake-audio-capture={wav}"])
    ctx = await browser.new_context(viewport={"width": 1280, "height": 860})
    await ctx.grant_permissions(["microphone"], origin=base)
    page = await ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    seen: list[dict] = []

    async def on_transcribe(route):
        body = (route.request.post_data_buffer or b"").decode("latin-1")
        r = await route.fetch()
        j = await r.json()
        is_merged = '"cut":"merged"' in body
        if name == "stt_merge" and not is_merged:
            await asyncio.sleep(1.2)
        if not j.get("noise"):
            j["text"] = (merged or first) if is_merged else first
            if name == "short_held":   # speaker ID on, verdict "too short"
                j["speaker"] = {"speaker": "short", "speech_s": 0.4}
        seen.append({"merged": is_merged, "noise": bool(j.get("noise")), "text": j.get("text"), "t": time.time()})
        await route.fulfill(status=200, content_type="application/json", body=json.dumps(j))
    await page.route("**/api/voice/transcribe", on_transcribe)
    await vf._login(page, base)
    chat = page.locator("alice-chat")
    conv = chat.locator(".voice-btn.conv")
    await conv.wait_for(state="visible", timeout=10000)
    n0 = len(sent)
    await conv.click()
    await page.wait_for_timeout(int(PERIOD_S * 1000) + 1500)   # one full loop
    got = [s["text"] for s in sent[n0:] if s.get("input") == "voice"]
    held = await chat.locator(".chat-bubble.voice-held").count()
    await page.screenshot(path=str(out / f"endpoint-{name}.png"), full_page=True)
    await conv.click()
    print(f"  {name}: transcribes={[(s['merged'], s['noise'], s['text']) for s in seen]} sent={got} held={held}")
    if name == "filler_resume":
        if got[:1] != [merged] or first in got:
            fails.append(f"{name}: want one merged message, got {got}")
    elif name == "complete":
        if got[:1] != [merged] or first in got:
            fails.append(f"{name}: want one merged message, got {got}")
    elif name == "stt_merge":
        if got[:1] != [merged] or first in got:
            fails.append(f"{name}: want one merged message, got {got}")
    elif name == "complete_apart":
        if got[:2] != [first, first]:
            fails.append(f"{name}: want two separate messages, got {got}")
    elif name == "short_held":
        if got or held != 2:
            fails.append(f"{name}: want 2 held bubbles and nothing sent, got held={held} sent={got}")
    elif name == "filler_alone":
        if got[:1] != [first] or len([g for g in got if g == first]) > 1 and len(seen) < 2:
            fails.append(f"{name}: want it sent once after the longer wait, got {got}")
    elif name == "squeal":
        if got:
            fails.append(f"{name}: a squeal became a message: {got}")
        if not seen or not all(s["noise"] for s in seen):
            fails.append(f"{name}: server didn't flag the squeal as noise: {seen}")
    elif name == "squeal_gap":
        if got[:1] != [first] or merged in got:
            fails.append(f"{name}: want just {first!r}, got {got}")
    if errors:
        fails.append(f"{name}: page errors {errors[:3]}")
    await browser.close()
    return fails


async def run(base, out, wavs, sent) -> list[str]:
    from playwright.async_api import async_playwright

    fails: list[str] = []
    async with async_playwright() as p:
        for name, (_parts, first, merged) in CASES.items():
            fails += await one_case(p, base, out, name, wavs[name], first, merged, sent)
    return fails


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/endpoint-shots")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    os.environ["ALICE_CONSOLE_VOICE"] = "fake"
    rows: list[dict] = []
    sent: list[dict] = []
    vf.THINK["s"] = 30.0   # Alice stays "thinking"; only Jason's sends matter here
    ports = {"status": vlb.free_port(), "llama": vlb.free_port()}
    assert vlb.serve(vf.fake_status_site(rows, sent), ports["status"])
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        wavs = {}
        for name, (parts, _f, _m) in CASES.items():
            wavs[name] = td / f"{name}.wav"
            make_wav(wavs[name], parts)
        root = td / "console"
        root.mkdir()
        bindir = td / "bin"
        bindir.mkdir()
        proc, base = vlb.start_console(root, "statussite", ports, bindir)
        try:
            fails = asyncio.run(run(base, out, wavs, sent))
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
