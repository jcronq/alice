#!/usr/bin/env python3
"""Playwright: speech during "Thinking" (and during the STT upload) is never lost.

Conversation mode, Chromium fake mic playing a WAV with TWO speech bursts per
loop: utterance A, a pause longer than the 1.5 s merge window (shorter pauses
join A: verify_conv_endpointing.py), then utterance B while A is still being
handled. Two windows:

  * ``thinking``  — B starts 2.2 s after A ends: A has been transcribed and
    sent, Alice is "Thinking" (fake Alice replies after 6 s).
  * ``stt``       — B starts 2.0 s after A ends (just past the merge window),
    while A's /transcribe is still in flight (the route is delayed 1.5 s).
  * ``reply_mid`` — B is long (3 s) and Alice's reply lands in the middle of
    it: playback must wait for B (on iOS, starting it would pause the mic).

Every clip also lands in the server's clip log (backend/clips.py) with its
outcome; each case must leave two "sent" clips.

Each window runs in both chat backends (statussite: fake status-site;
podman-exec: fake alice-client) and as desktop and iPhone (the iOS path
pauses the mic for playback). Expect: B is transcribed, shows in the chat
right away, and is sent as its own message — two voice messages per loop,
before Alice's reply. Fakes only; no live Alice / STT / GPU.

    python3 apps/alice-console/scripts/verify_conv_followup.py --out /tmp/followup-shots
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
import textwrap
import time
import wave
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify_local_backends as vlb  # noqa: E402

FAKE_TEXT = "And also lock the front door."  # finished: adaptive end-of-turn mustn't wait
THINK_S = 6.0
THINK = {"s": THINK_S}   # per case
PERIOD_S = 24.0
A_AT, A_LEN, B_LEN = 1.0, 1.6, 1.6
IPHONE_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 "
             "(KHTML, like Gecko) Version/18.1 Mobile/15E148 Safari/604.1")

FAKE_PODMAN = textwrap.dedent(f'''\
    #!/usr/bin/env python3
    import json, os, sys, time
    if not ("-p" in sys.argv and "--json" in sys.argv):
        sys.exit(0)
    prompt = sys.stdin.read()
    with open(os.path.join(os.environ["FAKE_CONV_DIR"], "prompts.jsonl"), "a") as f:
        f.write(json.dumps([time.time(), prompt]) + "\\n")
    def out(ev):
        sys.stdout.write(json.dumps(ev) + "\\n"); sys.stdout.flush()
    out({{"type": "ack"}}); out({{"type": "turn_start", "turn_id": "t%d" % os.getpid()}})
    time.sleep(float(open(os.path.join(os.environ["FAKE_CONV_DIR"], "think_s")).read()))
    out({{"type": "reply", "turn_id": "t%d" % os.getpid(), "reply_index": 0, "text": "Okay."}})
    out({{"type": "chunk", "text": "Okay."}}); out({{"type": "turn_end"}}); out({{"type": "done"}})
''')


def make_wav(path: Path, gap_s: float, b_len: float = B_LEN, rate: int = 48000) -> None:
    rnd = random.Random(3)
    n = int(rate * PERIOD_S)
    bursts = [(A_AT, A_LEN), (A_AT + A_LEN + gap_s, b_len)]
    frames = bytearray()
    phase = 0.0
    for i in range(n):
        t_abs = i / rate
        s = rnd.uniform(-1, 1) * 0.002
        for at, ln in bursts:
            if at <= t_abs < at + ln:
                t = t_abs - at
                phase += 2 * math.pi * (140 + 25 * math.sin(2 * math.pi * 0.7 * t)) / rate
                env = 0.55 + 0.45 * math.sin(2 * math.pi * 4.0 * t) ** 2
                edge = min(1.0, t / 0.03, (ln - t) / 0.03)
                s += 0.22 * env * edge * sum(math.sin(k * phase) / k for k in range(1, 9))
        frames += struct.pack("<h", int(max(-1, min(1, s)) * 32767))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(frames))


def fake_status_site(rows: list[dict], sends: list[dict]) -> FastAPI:
    app = FastAPI()

    @app.get("/api/chat")
    async def get_chat(limit: int = 200):
        return {"messages": rows[-limit:]}

    @app.post("/api/chat")
    async def post_chat(req: Request):
        d = await req.json()
        sends.append({**d, "_t": time.time()})
        row = {"from": "jason", "at": datetime.now(timezone.utc).isoformat(), "text": d["text"]}
        for k in ("client_id", "input"):
            if d.get(k):
                row[k] = d[k]
        rows.append(row)

        async def reply():
            await asyncio.sleep(THINK["s"])
            rows.append({"from": "alice", "at": datetime.now(timezone.utc).isoformat(), "text": "Okay."})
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


async def _login(page, base):
    await page.goto(f"{base}/login")
    await page.fill("#username", "jason")
    await page.fill("#password", vlb.PASSWORD)
    await page.click('.login-form button[type="submit"]')
    await page.wait_for_selector(".tabs", timeout=10000)


async def one_case(p, base, wav, out, tag, sent_times, *, iphone: bool, stt_delay_ms: int,
                   max_gap_s: float) -> list[str]:
    """Toggle conversation on; wait for the loop's A; expect B as a second
    voice message sent before Alice's first reply lands."""
    fails: list[str] = []
    browser = await p.chromium.launch(headless=True, args=[
        "--no-sandbox", "--disable-dev-shm-usage", "--autoplay-policy=no-user-gesture-required",
        "--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream",
        f"--use-file-for-fake-audio-capture={wav}",
    ])
    kw = dict(viewport=vlb.PHONE, user_agent=IPHONE_UA, has_touch=True, is_mobile=True) if iphone \
        else dict(viewport={"width": 1280, "height": 860})
    ctx = await browser.new_context(**kw)
    await ctx.grant_permissions(["microphone"], origin=base)
    page = await ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))

    async def slow_stt(route):
        await asyncio.sleep(stt_delay_ms / 1000)
        await route.continue_()
    if stt_delay_ms:
        await page.route("**/api/voice/transcribe", slow_stt)
    await _login(page, base)
    chat = page.locator("alice-chat")
    conv = chat.locator(".voice-btn.conv")
    await conv.wait_for(state="visible", timeout=10000)
    n_before = len(sent_times())
    await conv.click()
    # A, then B: two sends within one loop, both before Alice's reply.
    deadline = time.monotonic() + PERIOD_S + 12
    got_b_bubble = False
    while time.monotonic() < deadline and len(sent_times()) < n_before + 2:
        if len(sent_times()) == n_before + 1 and not got_b_bubble:
            # While A is pending, B must appear in the chat as soon as it's heard.
            if await chat.locator(".chat-bubble.jason.voice-live, .chat-bubble.jason.voice").count() >= 2:
                got_b_bubble = True
                await page.screenshot(path=str(out / f"followup-{tag}-b-shown.png"))
        await page.wait_for_timeout(100)
    times = sent_times()[n_before:]
    if len(times) < 2:
        fails.append(f"{tag}: only {len(times)} message(s) sent; utterance B was lost")
    elif times[1] - times[0] > max_gap_s:
        # B's own length + end-of-turn + STT: anything later means it waited
        # for Alice instead of going out as a follow-up right away.
        fails.append(f"{tag}: B sent {times[1] - times[0]:.1f}s after A (want ≤ {max_gap_s:.1f}s)")
    await page.wait_for_timeout(500)
    voice_rows = await chat.locator(".chat-bubble.jason.voice:not(.voice-live)").count()
    if voice_rows < 2:
        fails.append(f"{tag}: {voice_rows} voice bubble(s) in the chat, want 2")
    await page.screenshot(path=str(out / f"followup-{tag}.png"))
    await conv.click()
    if errors:
        fails.append(f"{tag}: page errors {errors[:3]}")
    await browser.close()
    return fails


async def run_mode(base, out, wavs, mode, sent_times) -> list[str]:
    from playwright.async_api import async_playwright

    fails: list[str] = []
    async with async_playwright() as p:
        for window, (wav, delay, think, max_gap) in wavs.items():
            THINK["s"] = think
            (Path(os.environ["FAKE_CONV_DIR"]) / "think_s").write_text(str(think))
            for iphone in (False, True):
                tag = f"{mode}-{window}-{'iphone' if iphone else 'desktop'}"
                fails += await one_case(p, base, wav, out, tag, sent_times,
                                        iphone=iphone, stt_delay_ms=delay, max_gap_s=max_gap)
                print("done", tag, flush=True)
    return fails


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/followup-shots")
    ap.add_argument("--modes", default="statussite,podman-exec")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    os.environ["ALICE_CONSOLE_VOICE"] = "fake"
    os.environ["ALICE_CONSOLE_VOICE_FAKE_TEXT"] = FAKE_TEXT
    rows: list[dict] = []
    sends: list[dict] = []
    ports = {"status": vlb.free_port(), "llama": vlb.free_port()}
    assert vlb.serve(fake_status_site(rows, sends), ports["status"])
    fails: list[str] = []
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        # (wav, STT delay ms, Alice think s, max A→B send gap s = gap + B + 1.5 + STT + 1)
        wavs = {"thinking": (td / "thinking.wav", 0, THINK_S, 2.2 + B_LEN + 1.5 + 1.0),
                "stt": (td / "stt.wav", 1500, THINK_S, 2.0 + B_LEN + 1.5 + 1.5 + 1.0),
                "reply_mid": (td / "reply_mid.wav", 0, 2.0, 2.2 + 3.0 + 1.5 + 1.0)}
        make_wav(wavs["thinking"][0], gap_s=2.2)
        make_wav(wavs["stt"][0], gap_s=2.0)
        make_wav(wavs["reply_mid"][0], gap_s=2.2, b_len=3.0)
        clip_dir = td / "clips"
        os.environ["ALICE_CONSOLE_VOICE_CLIPS_DIR"] = str(clip_dir)
        bindir = td / "bin"
        bindir.mkdir()
        (bindir / "podman").write_text(FAKE_PODMAN)
        (bindir / "podman").chmod(0o755)
        conv_dir = td / "conv"
        conv_dir.mkdir()
        os.environ["FAKE_CONV_DIR"] = str(conv_dir)
        for mode in args.modes.split(","):
            root = td / mode
            root.mkdir()
            proc, base = vlb.start_console(root, mode, ports, bindir)
            if mode == "statussite":
                def sent_times():
                    return [s["_t"] for s in sends if s.get("input") == "voice"]
            else:
                def sent_times():
                    f = conv_dir / "prompts.jsonl"
                    return [json.loads(x)[0] for x in f.read_text().splitlines()] if f.exists() else []
            try:
                fails += asyncio.run(run_mode(base, out, wavs, mode, sent_times))
            finally:
                proc.terminate()
                proc.wait(10)
        recs = [json.loads(f.read_text()) for f in clip_dir.glob("*/*.json")]
        sent = sum(r.get("outcome") == "sent" for r in recs)
        cases = len(args.modes.split(",")) * len(wavs) * 2
        print(f"clip log: {len(recs)} clips, {sent} sent, outcomes "
              f"{sorted({str(r.get('outcome')) for r in recs})}")
        if sent < 2 * cases:
            fails.append(f"clip log: {sent} sent clips for {cases} cases (want ≥ {2 * cases})")
        if any(not r.get("mode") for r in recs):
            fails.append("clip log: a clip without the client's segment meta")
    for f in fails:
        print("FAIL", f)
    print(f"screenshots: {out}")
    print("OK" if not fails else f"{len(fails)} failure(s)")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
