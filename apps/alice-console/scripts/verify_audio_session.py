#!/usr/bin/env python3
"""Playwright: iOS Audio Session + enrollment capture — fakes only.

An init script makes the page behave like iOS Safari's Audio Session API:
``navigator.audioSession`` exists, and getUserMedia rejects with WebKit's
"AudioSession category is not compatible with audio capture" unless the
session is "play-and-record". Jason hit exactly that enrolling Katie after
the chat mic had been released (which sets "playback").

  1. session left in "playback" → Config → Voice → Enroll → Record works
     (the enrollment capture sets "play-and-record" itself), and the session
     is back to "playback" after Stop
  2. push-to-talk after that still works (chat capture sets it too)
  3. a mic that delivers digital silence → "Prompt 1: the mic isn't picking
     anything up (… session …)" naming the prompt, not "That was short"

    python3 apps/alice-console/scripts/verify_audio_session.py --out /tmp/session-shots [--webkit]
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify_local_backends as vlb  # noqa: E402
import verify_read_aloud as vra  # noqa: E402
from _nav import open_tab  # noqa: E402

IOS_SESSION_JS = """
(() => {
  const log = window.__sessionLog = [];
  let type = "auto";
  const s = navigator.audioSession || {};
  try {
    Object.defineProperty(s, "type", {configurable: true,
      get: () => type, set: (v) => { type = v; log.push(v); }});
  } catch (e) {}
  if (!navigator.audioSession) Object.defineProperty(navigator, "audioSession", {value: s, configurable: true});
  const real = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
  navigator.mediaDevices.getUserMedia = async (c) => {
    if (navigator.audioSession.type !== "play-and-record" && navigator.audioSession.type !== "auto") {
      throw new DOMException("AudioSession category is not compatible with audio capture", "NotAllowedError");
    }
    if (window.__silentMic) {          // a live track that only ever carries zeros
      const ac = new AudioContext();
      return ac.createMediaStreamDestination().stream;
    }
    if (window.__toneMic) {            // WebKit has no fake mic file: a tone
      const ac = new AudioContext();
      const o = ac.createOscillator(); o.frequency.value = 220;
      const g = ac.createGain(); g.gain.value = 0.3;
      const d = ac.createMediaStreamDestination(); o.connect(g); g.connect(d); o.start();
      return d.stream;
    }
    return real(c);
  };
})();
"""


async def run(base: str, out: Path, webkit: bool) -> list[str]:
    from playwright.async_api import async_playwright

    fails: list[str] = []
    async with async_playwright() as p:
        if webkit:
            browser = await p.webkit.launch()
            ctx = await browser.new_context(**p.devices["iPhone 13"])
        else:
            browser = await p.chromium.launch(headless=True, args=[
                "--no-sandbox", "--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream"])
            ctx = await browser.new_context(viewport=vlb.PHONE, is_mobile=True, has_touch=True)
            await ctx.grant_permissions(["microphone"], origin=base)
        tag = "webkit" if webkit else "chromium"
        await ctx.add_init_script(IOS_SESSION_JS)
        if webkit:
            await ctx.add_init_script("window.__toneMic = true;")
        page = await ctx.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        await vra._login(page, base)
        # What the chat does when it releases its mic: the session is now "playback".
        await page.evaluate("navigator.audioSession.type = 'playback'")
        await open_tab(page, 'config')
        await page.click('.config-section-btn[data-section="voice"]')
        card = page.locator('.speaker-card[data-speaker="katie"]')
        await card.wait_for(timeout=10000)
        await card.locator(".speaker-enroll").click()
        await card.locator(".enroll-rec").click()
        try:
            await card.locator(".enroll-rec.recording").wait_for(timeout=5000)
        except Exception:
            err = await card.locator(".enroll-err").all_inner_texts()
            fails.append(f"{tag}: Record failed under a 'playback' session: {err}")
        else:
            await page.wait_for_timeout(2200)
            await card.locator(".enroll-rec").click()
            try:
                await card.locator(".enroll-step", has_text="1 recorded").wait_for(timeout=5000)
            except Exception:
                fails.append(f"{tag}: clip not recorded: {await card.locator('.enroll-err').all_inner_texts()}")
            log = await page.evaluate("window.__sessionLog")
            if "play-and-record" not in log or log[-1] != "playback":
                fails.append(f"{tag}: session sequence {log} (want play-and-record before capture, playback after)")
        await page.screenshot(path=str(out / f"session-enroll-{tag}.png"))

        # A mic that delivers only zeros: say so, naming the prompt.
        await page.evaluate("window.__silentMic = true")
        await card.locator(".enroll-rec").click()
        try:
            await card.locator(".enroll-rec.recording").wait_for(timeout=5000)
        except Exception:
            fails.append(f"{tag}: Record failed (silent-mic step): "
                         f"{await card.locator('.enroll-err').all_inner_texts()}")
            await browser.close()
            return fails
        await page.wait_for_timeout(2000)
        await card.locator(".enroll-rec").click()
        try:
            await card.locator(".enroll-err").wait_for(timeout=5000)
        except Exception:
            pass
        err = " ".join(await card.locator(".enroll-err").all_inner_texts())
        if "Prompt 2" not in err or "isn't picking anything up" not in err or "session" not in err:
            fails.append(f"{tag}: silent-mic message: {err!r}")
        await page.screenshot(path=str(out / f"session-silent-{tag}.png"))
        await page.evaluate("window.__silentMic = false")

        # Push-to-talk still captures after all that.
        await page.evaluate("navigator.audioSession.type = 'playback'")
        await open_tab(page, 'chat')
        chat = page.locator("alice-chat")
        mic = chat.locator(".voice-btn.mic")
        await mic.wait_for(state="visible", timeout=10000)
        await mic.click()
        await page.wait_for_timeout(1500)
        err = await chat.locator(".composer-error").all_inner_texts()
        if any("not compatible" in e or "unavailable" in e.lower() for e in err):
            fails.append(f"{tag}: push-to-talk refused: {err}")
        await mic.click()
        if errors:
            fails.append(f"{tag}: page errors {errors[:3]}")
        await browser.close()
    return fails


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/session-shots")
    ap.add_argument("--webkit", action="store_true")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    os.environ["ALICE_CONSOLE_VOICE"] = "fake"
    ports = {"status": vlb.free_port(), "llama": vlb.free_port()}
    assert vlb.serve(vra.fake_status_site(), ports["status"])
    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "console"
        root.mkdir()
        bindir = Path(td) / "bin"
        bindir.mkdir()
        proc, base = vlb.start_console(root, "statussite", ports, bindir)
        try:
            fails = asyncio.run(run(base, out, args.webkit))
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
