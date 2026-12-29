#!/usr/bin/env python3
"""Playwright pass for voice mode — local temp root, fakes only.

Runs this tree's console (statussite mode) against a fake status-site,
with ``ALICE_CONSOLE_VOICE=fake`` (fixed transcript, beep TTS) and
Chromium's fake microphone. No live Alice, no live STT/TTS, no GPU.

Checks:
  * mic, speaker and stop controls render in the composer
  * hold-to-talk: press → recording state → release → transcript sent
    once through /api/chat and shown as Jason's bubble
  * Alice's reply to a voice message is auto-played (blob: audio), the
    stop button shows while it plays and stops it
  * tap-to-talk (latch): tap → "tap to send" → tap → second voice send
  * speaker off → reply not spoken; typed message → reply not spoken
  * full-page screenshots (desktop + phone)

    python3 apps/alice-console/scripts/verify_voice.py --out /tmp/voice-shots

Exit 0 = all checks passed.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify_local_backends as vlb  # noqa: E402

FAKE_TEXT = "what is on my calendar today"
REPLY = ("You have two things today: the dentist at ten and a call with Mike at three. "
         "Nothing else is booked, so the afternoon is open if you want to get a lift in.")

# Records every media play() so the test can see what was spoken.
INIT_JS = """
window.__played = [];
const _play = HTMLMediaElement.prototype.play;
HTMLMediaElement.prototype.play = function () {
  window.__played.push(String(this.src || this.currentSrc || ''));
  return _play.call(this);
};
"""


def fake_status_site(rows: list[dict], sends: list[dict]) -> FastAPI:
    app = FastAPI()

    @app.get("/api/chat")
    async def get_chat(limit: int = 200):
        return {"messages": rows[-limit:]}

    @app.post("/api/chat")
    async def post_chat(req: Request):
        d = await req.json()
        sends.append(d)
        row = {"from": "jason", "at": datetime.now(timezone.utc).isoformat(), "text": d["text"]}
        if d.get("client_id"):
            row["client_id"] = d["client_id"]
        rows.append(row)

        async def reply():
            await asyncio.sleep(0.8)
            rows.append({"from": "alice", "at": datetime.now(timezone.utc).isoformat(),
                         "text": REPLY if len(sends) == 1 else f"Reply {len(sends)}: got it."})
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


def speech_wav(path: Path, rate: int = 48000, seconds: float = 3.0) -> None:
    """Continuous speech-like audio (voiced harmonics, syllable envelope) for
    the fake mic: Chromium's default fake device only beeps, and the
    server's speech check (backend/vad.py) rightly drops beeps as noise."""
    import math
    import struct
    import wave

    frames = bytearray()
    ph = 0.0
    for i in range(int(rate * seconds)):
        t = i / rate
        ph += 2 * math.pi * (140 + 25 * math.sin(2 * math.pi * 0.7 * t)) / rate
        env = 0.55 + 0.45 * math.sin(2 * math.pi * 4.0 * t) ** 2
        frames += struct.pack("<h", int(0.22 * env * sum(math.sin(k * ph) / k for k in range(1, 9)) * 32767))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(frames))


async def run(base: str, out: Path, sends: list[dict]) -> list[str]:
    from playwright.async_api import async_playwright

    fails: list[str] = []
    wav = Path(tempfile.mkdtemp()) / "speech.wav"
    speech_wav(wav)
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=[
            "--no-sandbox", "--disable-dev-shm-usage",
            "--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream",
            f"--use-file-for-fake-audio-capture={wav}",
        ])
        ctx = await browser.new_context(viewport={"width": 1280, "height": 860})
        await ctx.grant_permissions(["microphone"], origin=base)
        await ctx.add_init_script(INIT_JS)
        # Keep each /transcribe upload's audio bytes (Playwright doesn't expose
        # multipart blob bodies on the request).
        await ctx.add_init_script("""
          window.__uploads = [];
          const _f = window.fetch;
          window.fetch = function (url, opts) {
            if (String(url).endsWith('/transcribe') && opts && opts.body instanceof FormData) {
              const b = opts.body.get('audio');
              if (b) b.arrayBuffer().then(a => window.__uploads.push(Array.from(new Uint8Array(a))));
            }
            return _f.apply(this, arguments);
          };
        """)
        page = await ctx.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        console: list[str] = []
        page.on("console", lambda m: console.append(f"{m.type}: {m.text}"))
        chat = page.locator("alice-chat")

        await page.goto(f"{base}/login")
        await page.fill("#username", "jason")
        await page.fill("#password", vlb.PASSWORD)
        await page.click('.login-form button[type="submit"]')
        await page.wait_for_selector("#profileBtn", timeout=10000)

        mic = chat.locator(".voice-btn.mic")
        spk = chat.locator(".voice-btn.speaker")
        stop = chat.locator(".voice-btn.stop")
        status = chat.locator(".voice-status")
        await mic.wait_for(state="visible", timeout=10000)
        if await spk.get_attribute("aria-pressed") != "true":
            fails.append("speaker toggle should default on")

        # 1. Hold to talk.
        await mic.hover()
        await page.mouse.down()
        try:
            # Locator wait, not a string wait_for_function: a bare-expression
            # predicate is eval'd in the page and the console's CSP blocks eval.
            await chat.locator(".voice-btn.mic.recording").wait_for(timeout=5000)
        except Exception:
            fails.append("mic never entered recording state")
        if "release to send" not in (await status.inner_text()).lower():
            fails.append(f"hold status wrong: {await status.inner_text()!r}")
        await page.wait_for_timeout(900)
        await page.screenshot(path=str(out / "voice-recording.png"), full_page=True)
        await page.mouse.up()
        try:
            await chat.locator(".chat-bubble.jason", has_text=FAKE_TEXT).first.wait_for(timeout=10000)
        except Exception:
            fails.append("transcribed voice bubble never rendered")
        try:
            await chat.locator(".chat-bubble", has_text="dentist at ten").first.wait_for(timeout=15000)
        except Exception:
            fails.append("reply never rendered")
        if [s.get("text") for s in sends] != [FAKE_TEXT]:
            fails.append(f"backend sends {[s.get('text') for s in sends]!r} != [{FAKE_TEXT!r}]")
        try:
            await stop.wait_for(state="visible", timeout=10000)
            await page.screenshot(path=str(out / "voice-speaking.png"), full_page=True)
        except Exception:
            fails.append("stop button never shown while speaking")
        played = await page.evaluate("window.__played")
        if not any(u.startswith("blob:") for u in played):
            fails.append(f"reply not played as audio: {played!r}")
        await stop.click()
        await page.wait_for_timeout(300)
        paused = await page.evaluate(
            "(() => { const a = document.querySelector('alice-chat')._audio; return !a || a.paused; })()")
        if not paused or await stop.is_visible():
            fails.append("stop did not stop playback")

        # 2. Tap to talk (latch), tap again to send. The mic is cold, and starting it holds up
        # the page for longer than a tap may last.
        await page.evaluate("""() => {
            document.querySelector('alice-chat')._releaseMic();
            const m = navigator.mediaDevices, open = m.getUserMedia.bind(m);
            m.getUserMedia = c => {
                m.getUserMedia = open;
                for (const t = performance.now(); performance.now() - t < 500;);
                return open(c);
            };
        }""")
        await mic.click()
        await page.wait_for_timeout(700)
        if "tap to send" not in (await status.inner_text()).lower():
            fails.append(f"tap status wrong: {await status.inner_text()!r}")
        await page.screenshot(path=str(out / "voice-latched.png"), full_page=True)
        await page.wait_for_timeout(300)
        await mic.click()
        try:
            await chat.locator(".chat-bubble", has_text="Reply 2").first.wait_for(timeout=15000)
        except Exception:
            fails.append("tap-mode reply never rendered")
        if len(sends) != 2:
            fails.append(f"tap mode: backend sends {len(sends)} != 2")
        await page.wait_for_timeout(1500)
        n_blob = sum(1 for u in await page.evaluate("window.__played") if u.startswith("blob:"))
        if n_blob != 2:
            fails.append(f"tap-mode reply not spoken (blob plays={n_blob})")

        # 3. Speaker off → voice reply silent.
        await spk.click()
        if await spk.get_attribute("aria-pressed") != "false":
            fails.append("speaker toggle did not turn off")
        await mic.hover()
        await page.mouse.down()
        await page.wait_for_timeout(1000)
        await page.mouse.up()
        await chat.locator(".chat-bubble", has_text="Reply 3").first.wait_for(timeout=15000)
        await page.wait_for_timeout(1500)
        n3 = sum(1 for u in await page.evaluate("window.__played") if u.startswith("blob:"))
        if n3 != 2:
            fails.append(f"speaker off but reply spoken (blob plays={n3})")

        # 4. Speaker on, typed message → reply spoken too (#1042).
        await spk.click()
        await chat.locator("textarea").fill("typed one")
        await chat.locator('form.chat-composer button[type="submit"]').click()
        await chat.locator(".chat-bubble", has_text="Reply 4").first.wait_for(timeout=15000)
        await page.wait_for_timeout(1500)
        n4 = sum(1 for u in await page.evaluate("window.__played") if u.startswith("blob:"))
        if n4 != 3:
            fails.append(f"typed message reply was not spoken (blob plays={n4})")

        # 5. Warm mic (no reply was spoken since step 3): the press starts
        #    with pre-roll from before it, so the clip is longer than the hold.
        if not await page.evaluate("!!document.querySelector('alice-chat')._mic"):
            fails.append("mic not kept warm between presses")
        await page.wait_for_timeout(800)
        await mic.hover()
        await page.mouse.down()
        await page.wait_for_timeout(600)
        await page.mouse.up()
        await chat.locator(".chat-bubble", has_text="Reply 5").first.wait_for(timeout=15000)
        clips = [_wav_info(bytes(u)) for u in await page.evaluate("window.__uploads")]
        if len(clips) != 4 or not all(c and c["rate"] == 16000 and c["peak"] > 500 for c in clips):
            fails.append(f"uploads are not 16 kHz WAV with audio: {clips!r}")
        elif clips[-1]["secs"] < 1.0:
            fails.append(f"warm press has no pre-roll: {clips[-1]['secs']:.2f}s for a 0.6s hold")
        print("uploads:", clips)

        n_voice = await chat.locator(".chat-bubble.jason", has_text=FAKE_TEXT).count()
        if n_voice != 4:
            fails.append(f"voice bubbles={n_voice} (want 4)")
        await page.screenshot(path=str(out / "voice-desktop.png"), full_page=True)
        await page.set_viewport_size(vlb.PHONE)
        await page.wait_for_timeout(800)
        await page.screenshot(path=str(out / "voice-phone.png"), full_page=True)
        if errors:
            fails.append(f"page errors: {errors[:3]}")
        if fails:
            print("browser console:", *console[-15:], sep="\n  ")
        await browser.close()
    return fails


def _wav_info(body: bytes) -> dict | None:
    """The multipart upload's WAV part → rate / seconds / int16 peak."""
    import struct

    i = body.find(b"RIFF")
    if i < 0 or body[i + 8:i + 12] != b"WAVE":
        return None
    rate = struct.unpack_from("<I", body, i + 24)[0]
    n = struct.unpack_from("<I", body, i + 40)[0]
    pcm = struct.unpack_from(f"<{n // 2}h", body, i + 44)
    return {"rate": rate, "secs": round(n / 2 / rate, 2), "peak": max(map(abs, pcm), default=0)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/voice-shots")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    os.environ["ALICE_CONSOLE_VOICE"] = "fake"
    os.environ["ALICE_CONSOLE_VOICE_FAKE_TEXT"] = FAKE_TEXT

    rows: list[dict] = []
    sends: list[dict] = []
    ports = {"status": vlb.free_port(), "llama": vlb.free_port()}
    assert vlb.serve(fake_status_site(rows, sends), ports["status"])
    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "console"
        root.mkdir()
        bindir = Path(td) / "bin"
        bindir.mkdir()
        proc, base = vlb.start_console(root, "statussite", ports, bindir)
        try:
            fails = asyncio.run(run(base, out, sends))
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
