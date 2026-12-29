#!/usr/bin/env python3
"""Playwright pass for inline audio attachments + Config → Voice — fakes only.

Console (statussite mode) against a fake status-site whose chat has audio
attachments (Alice: an m4a, Jason: a wav, plus an undecodable .ogg), served
from a fake ``/chat-upload`` with Range support; ``ALICE_CONSOLE_VOICE=fake``
(beep TTS, so Kokoro previews are fake). No live Alice / TTS / GPU.

Checks:
  * chat: every audio attachment renders an inline <audio controls> in its
    bubble with a caption + Download button; m4a and wav load and play
    (currentTime advances); the bad .ogg shows "Can't play this format";
    starting one clip pauses the other
  * attachments stay behind auth: the same URL without a session → 401,
    and the console answers Range with 206
  * WebKit (iPhone emulation): the m4a + wav players load metadata
  * Config → Voice: 7 Kokoro cards + 4 "needs GPU — preview only" cards;
    ▶ Preview plays (Kokoro → rendered + cached wav, GPU → shipped m4a) and
    flips to ■ Stop; "Use this voice" moves "In use", persists (reload);
    so does "Never" for how much quiet ends a conversation
  * desktop + phone screenshots of both

    python3 apps/alice-console/scripts/verify_voice_picker.py --out /tmp/picker-shots
"""
from __future__ import annotations

import argparse
import asyncio
import math
import os
import struct
import sys
import tempfile
import wave
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify_local_backends as vlb  # noqa: E402
from _nav import open_tab  # noqa: E402

APP_DIR = Path(__file__).resolve().parents[1]
M4A = APP_DIR / "assets/voice-previews/chatterbox.m4a"
IPHONE_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 "
             "(KHTML, like Gecko) Version/18.1 Mobile/15E148 Safari/604.1")
DAY = "2026-12-19"


def _wav(path: Path, secs: float = 3.0) -> None:
    rate = 16000
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"".join(struct.pack("<h", int(6000 * math.sin(2 * math.pi * 330 * i / rate)))
                               for i in range(int(rate * secs))))


def rows() -> list[dict]:
    att = lambda name, ctype, size: {  # noqa: E731
        "name": name, "content_type": ctype, "bytes": size,
        "url": f"/api/chat/attachments/{DAY}/{name}"}
    return [
        {"from": "jason", "at": f"{DAY}T20:00:00+00:00", "id": "j1",
         "text": "Here's the voice memo from the car.",
         "attachments": [att("car-memo.wav", "audio/wav", 96044)]},
        {"from": "alice", "at": f"{DAY}T20:00:30+00:00", "id": "a1",
         "text": "Got it. Here's the Chatterbox take on the same note.",
         "attachments": [att("chatterbox-take.m4a", "audio/mp4", M4A.stat().st_size)]},
        {"from": "alice", "at": f"{DAY}T20:01:00+00:00", "id": "a2",
         "text": "And one in a format this browser may not play.",
         "attachments": [att("broken.ogg", "audio/ogg", 2048)]},
    ]


def fake_status_site(files: dict[str, Path]) -> FastAPI:
    app = FastAPI()

    @app.get("/api/chat")
    async def get_chat(limit: int = 200):
        return {"messages": rows()[-limit:]}

    @app.get("/chat-upload/{day}/{name}")
    async def upload(day: str, name: str, k: str = ""):
        if k != "fake-key" or name not in files:
            raise HTTPException(404)
        media = {"wav": "audio/wav", "m4a": "audio/mp4", "ogg": "audio/ogg"}[name.rsplit(".", 1)[1]]
        return FileResponse(files[name], media_type=media)  # answers Range → 206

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
    await page.wait_for_selector("#profileBtn", timeout=10000)


PLAY_JS = """async (name) => {
  const chat = document.querySelector('alice-chat');
  const a = [...chat.shadowRoot.querySelectorAll('.attachment-audio audio')]
    .find(x => x.getAttribute('aria-label') === name);
  if (!a) return {err: 'no audio element'};
  try { await a.play(); } catch (e) { return {err: String(e)}; }
  await new Promise(r => setTimeout(r, 700));
  return {t: a.currentTime, paused: a.paused, dur: a.duration};
}"""


async def check_chat(browser, base, out, fails, *, phone=False):
    kw = dict(viewport=vlb.PHONE, has_touch=True, is_mobile=True, user_agent=IPHONE_UA,
              device_scale_factor=2) if phone else dict(viewport={"width": 1280, "height": 860})
    ctx = await browser.new_context(**kw)
    page = await ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    await _login(page, base)
    chat = page.locator("alice-chat")
    tag = "phone" if phone else "desktop"
    await chat.locator(".attachment-audio audio").first.wait_for(timeout=10000)
    n = await chat.locator(".chat-bubble .att-item.att-audio").count()
    if n != 3:
        fails.append(f"{tag}: {n} audio items, want 3")
    for name in ("car-memo.wav", "chatterbox-take.m4a", "broken.ogg"):
        item = chat.locator(".att-item.att-audio", has=page.locator(f'audio[aria-label="{name}"]'))
        if await item.locator(".att-dl").count() != 1:
            fails.append(f"{tag}: {name} has no Download button")
        cap = await item.locator(".audio-caption").inner_text()
        if name not in cap:
            fails.append(f"{tag}: caption {cap!r}")
    for name in ("chatterbox-take.m4a", "car-memo.wav"):
        r = await page.evaluate(PLAY_JS, name)
        if r.get("err") or not r.get("t"):
            fails.append(f"{tag}: {name} did not play: {r}")
    # Starting the wav paused the m4a.
    paused = await page.evaluate("""() => [...document.querySelector('alice-chat').shadowRoot
        .querySelectorAll('.attachment-audio audio')].filter(a => !a.paused).map(a => a.getAttribute('aria-label'))""")
    if paused != ["car-memo.wav"]:
        fails.append(f"{tag}: playing after switching clips: {paused}")
    try:
        await chat.locator(".audio-unplayable").wait_for(timeout=5000)
    except Exception:
        fails.append(f"{tag}: undecodable .ogg shows no note")
    await page.evaluate("""() => document.querySelector('alice-chat').shadowRoot
        .querySelectorAll('audio').forEach(a => a.pause())""")
    await chat.locator(".chat-bubble.alice", has_text="Chatterbox take").scroll_into_view_if_needed()
    await page.screenshot(path=str(out / f"audio-chat-{tag}.png"))

    if not phone:
        url = f"{base}/api/chat/attachments/{DAY}/chatterbox-take.m4a"
        r = await page.request.get(url, headers={"Range": "bytes=0-99"})
        if r.status != 206 or len(await r.body()) != 100:
            fails.append(f"Range via console: {r.status}")
        anon = await browser.new_context()
        r = await anon.request.get(url)
        if r.status != 401:
            fails.append(f"attachment without a session: {r.status} (want 401)")
        await anon.close()
    if errors:
        fails.append(f"{tag} page errors: {errors[:3]}")
    await ctx.close()


async def check_webkit(p, base, out, fails):
    """iPhone emulation in WebKit: m4a + wav must at least load metadata."""
    try:
        wk = await p.webkit.launch()
    except Exception as e:  # browser or its system libs missing: say so loudly
        print(f"SKIP webkit (cannot launch here): {str(e).splitlines()[0][:120]}")
        return
    ctx = await wk.new_context(**p.devices["iPhone 13"])
    page = await ctx.new_page()
    await _login(page, base)
    chat = page.locator("alice-chat")
    await chat.locator(".attachment-audio audio").first.wait_for(timeout=10000)
    res = await page.evaluate("""async () => {
      const out = {};
      for (const a of document.querySelector('alice-chat').shadowRoot.querySelectorAll('.attachment-audio audio')) {
        const n = a.getAttribute('aria-label');
        if (n === 'broken.ogg') continue;
        a.load();
        await new Promise(r => { if (a.readyState >= 1) r(); a.addEventListener('loadedmetadata', r, {once: true});
          a.addEventListener('error', r, {once: true}); setTimeout(r, 8000); });
        out[n] = {ready: a.readyState, dur: a.duration, err: a.error && a.error.code};
      }
      return out;
    }""")
    print("webkit:", res)
    for name, r in res.items():
        if not r["ready"] or not (r["dur"] and r["dur"] > 1):
            fails.append(f"webkit: {name} did not load metadata: {r}")
    await page.screenshot(path=str(out / "audio-chat-webkit-iphone.png"))
    await ctx.close()
    await wk.close()


async def check_voice_config(browser, base, out, fails, *, phone=False):
    kw = dict(viewport=vlb.PHONE, has_touch=True, is_mobile=True, user_agent=IPHONE_UA,
              device_scale_factor=2) if phone else dict(viewport={"width": 1280, "height": 900})
    ctx = await browser.new_context(**kw)
    page = await ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    previews: list[tuple[str, int]] = []
    page.on("response", lambda r: previews.append((r.url.split("/api/voice/preview/")[1], r.status))
            if "/api/voice/preview/" in r.url else None)
    tag = "phone" if phone else "desktop"
    await _login(page, base)
    await open_tab(page, 'config')
    console: list[str] = []
    page.on("console", lambda m: console.append(m.text))
    await page.click('.config-section-btn[data-section="voice"]')
    try:
        await page.locator("#voiceCards .voice-card").first.wait_for(timeout=10000)
    except Exception:
        await page.screenshot(path=str(out / f"voice-config-{tag}-FAILED.png"))
        fails.append(f"{tag}: no voice cards; errors={errors[:3]} console={console[-5:]} "
                     f"box={await page.locator('#voiceCards').inner_text()!r} "
                     f"vc={await page.evaluate('typeof window.aliceVoiceConfig')} "
                     f"scripts={await page.evaluate('[...document.scripts].map(s => s.src)')}")
        await ctx.close()
        return
    cards = page.locator("#voiceCards .voice-card")
    if await cards.count() != 11:
        fails.append(f"{tag}: {await cards.count()} voice cards, want 11")
    gpu = page.locator("#voiceCards .voice-card--preview")
    if await gpu.count() != 4:
        fails.append(f"{tag}: {await gpu.count()} preview-only cards")
    if await gpu.locator(".voice-use").count():
        fails.append(f"{tag}: preview-only card offers Use this voice")
    for i in range(await gpu.count()):
        if "needs GPU — preview only" not in await gpu.nth(i).inner_text():
            fails.append(f"{tag}: GPU card {i} missing label")
    current = page.locator("#voiceCards .voice-card--current")
    if await current.get_attribute("data-voice") != ("af_bella" if phone else "af_sarah"):
        fails.append(f"{tag}: current card {await current.get_attribute('data-voice')}")
    await page.screenshot(path=str(out / f"voice-config-{tag}.png"), full_page=True)

    if phone:
        await ctx.close()
        return
    heart = page.locator('.voice-card[data-voice="af_heart"]')
    await heart.locator(".voice-play").click()
    try:
        await heart.locator(".voice-play", has_text="Stop").wait_for(timeout=3000)
    except Exception:
        fails.append("Preview did not flip to Stop")
    await page.wait_for_timeout(400)
    await page.screenshot(path=str(out / "voice-config-previewing.png"))
    try:
        await heart.locator(".voice-play", has_text="Preview").wait_for(timeout=10000)  # beep ends
    except Exception:
        fails.append("Preview label never flipped back")
    cb = page.locator('.voice-card[data-voice="chatterbox"]')
    await cb.locator(".voice-play").click()
    await page.wait_for_timeout(1500)  # a 12 s sample: still playing, no error flash
    if "Stop" not in await cb.locator(".voice-play").inner_text():
        fails.append("GPU sample preview stopped early / failed: "
                     + await page.locator("#configApplyResult").inner_text())
    await cb.locator(".voice-play").click()  # Stop
    if "Preview" not in await cb.locator(".voice-play").inner_text():
        fails.append("Stop did not flip back")
    codes = {v: {s for n, s in previews if n == v} for v in ("af_heart", "chatterbox")}
    if not codes["af_heart"] & {200, 206} or not codes["chatterbox"] & {200, 206}:
        fails.append(f"preview responses: {previews}")

    await page.locator('.voice-card[data-voice="af_bella"] .voice-use').click()
    await page.locator('.voice-card--current[data-voice="af_bella"]').wait_for(timeout=5000)
    msg = await page.locator("#configApplyResult").inner_text()
    if "Bella" not in msg:
        fails.append(f"apply message {msg!r}")
    await page.screenshot(path=str(out / "voice-config-selected.png"))
    quiet = page.locator("#voiceQuiet")
    if await quiet.input_value() != "480":
        fails.append(f"quiet: {await quiet.input_value()} minutes, want 480")
    await quiet.select_option("0")
    await page.locator("#configApplyResult", has_text="next conversation").wait_for(timeout=5000)
    await page.reload()
    await open_tab(page, 'config')
    await page.click('.config-section-btn[data-section="voice"]')
    await page.locator("#voiceQuiet option", has_text="Never").wait_for(state="attached", timeout=8000)
    if await quiet.input_value() != "0":
        fails.append(f"quiet after a reload: {await quiet.input_value()} minutes, want 0")
    await quiet.scroll_into_view_if_needed()
    await page.screenshot(path=str(out / "voice-config-quiet.png"))
    await page.locator('.voice-card--current[data-voice="af_bella"]').wait_for(timeout=5000)
    if errors:
        fails.append(f"voice config page errors: {errors[:3]}")
    await ctx.close()


async def run(base: str, out: Path) -> list[str]:
    from playwright.async_api import async_playwright

    fails: list[str] = []
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=[
            "--no-sandbox", "--disable-dev-shm-usage", "--autoplay-policy=no-user-gesture-required"])
        await check_chat(browser, base, out, fails)
        await check_chat(browser, base, out, fails, phone=True)
        await check_voice_config(browser, base, out, fails)
        await check_voice_config(browser, base, out, fails, phone=True)
        await browser.close()
        await check_webkit(p, base, out, fails)
    return fails


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/picker-shots")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    os.environ["ALICE_CONSOLE_VOICE"] = "fake"
    with tempfile.TemporaryDirectory() as td:
        media = Path(td) / "media"
        media.mkdir()
        _wav(media / "car-memo.wav")
        (media / "broken.ogg").write_bytes(b"OggS" + os.urandom(2044))
        files = {"car-memo.wav": media / "car-memo.wav", "chatterbox-take.m4a": M4A,
                 "broken.ogg": media / "broken.ogg"}
        ports = {"status": vlb.free_port(), "llama": vlb.free_port()}
        assert vlb.serve(fake_status_site(files), ports["status"])
        root = Path(td) / "console"
        root.mkdir()
        bindir = Path(td) / "bin"
        bindir.mkdir()
        proc, base = vlb.start_console(root, "statussite", ports, bindir)
        try:
            fails = asyncio.run(run(base, out))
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
