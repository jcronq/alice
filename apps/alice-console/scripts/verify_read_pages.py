#!/usr/bin/env python3
"""Read aloud on every page of the console, in a browser, desktop + phone.

All loopback, with the real status site on a temporary STATUS_DIR. The voice is
a beep (``ALICE_CONSOLE_VOICE=fake``); ``--voice-dir`` takes the real one from
that folder and measures the time from the tap to the first sound.
Checks, per viewport:
  where       a published page, a review page, a text file of it, "About you",
              Model notes; none on a page with next to no text.
  playing     it starts, stops, goes on; back 15 s, speed, the line; at the end
              it is as before; a second sound stops the first.
  place       after a reload and on another device he is where he was.
  talking     somebody speaks: it stops for good. She speaks: it goes on after.
  leaving     another tab stops it. Nothing scrolls sideways.

  python3 apps/alice-console/scripts/verify_read_pages.py --out /tmp/read-shots
"""
from __future__ import annotations

import argparse
import asyncio
import math
import os
import struct
import sys
import tempfile
import threading
import time
import wave
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[2] / "src"))
from verify_local_backends import PASSWORD, fake_llama, free_port, serve, start_console  # noqa: E402

VIEWPORTS = (("desktop", 1440, 900, False), ("phone", 390, 844, True))
fails: list[str] = []
PLAN = """# The plan for the house

Everybody has a room of their own. This page says what changes, and [the drawing](https://example.com/plan) shows it.

## 1. What changes

| Room | What happens | When |
|---|---|---|
| Kitchen | new lights | in March |
| Office | a second desk | in April |

- [x] The lights are ordered.
- [ ] The desk isn't.

""" + "\n\n".join(f"This is paragraph {i}. It says a little more about the work, so that there is something to listen to." for i in range(1, 25))


def check(ok: object, what: str) -> None:
    print(("ok    " if ok else "FAIL  ") + what, flush=True)
    if not ok:
        fails.append(what)


def seed(tmp: Path, long: Path | None):
    from status_site import review_items
    from status_site.server import Config, SectionBroadcaster, make_server, section_renderers

    cfg = Config(status_dir=tmp / "status", surface_dir=tmp / "surface", upload_dir=tmp / "up", key="fake-key", port=0, host="127.0.0.1")
    cfg.status_dir.mkdir()
    (cfg.status_dir / "plan.md").write_text(long.read_text() if long else PLAN)
    (cfg.status_dir / "tiny.md").write_text("# Soon\n")
    (tmp / "page.txt").write_text(PLAN)
    (tmp / "notes.txt").write_text("These are notes that somebody took in the kitchen, about the lights and the new floor.\n")
    with wave.open(str(tmp / "clip.wav"), "wb") as w:
        w.setparams((1, 2, 24000, 0, "NONE", ""))
        w.writeframes(b"".join(struct.pack("<h", int(6000 * math.sin(i / 9))) for i in range(24000 * 6)))
    review_items.save(cfg.status_dir, "house", {
        "title": "Look at the plan for the house", "summary": "What changes in the house this spring, room by room.",
        "ask": "Shall I order the desk?", "approve_does": "The desk is ordered.",
        "files": [{"path": str(tmp / "page.txt")}, {"path": str(tmp / "clip.wav"), "caption": "How the new bell sounds"},
                  {"path": str(tmp / "notes.txt"), "caption": "Notes from the kitchen"}]}, new=True)
    people, models = tmp / "mind/cortex-memory/people", tmp / "mind/inner/models"
    people.mkdir(parents=True)
    models.mkdir(parents=True)
    (people / "jason.md").write_text("---\ntitle: Jason\n---\n# Jason\n\nHe likes the lights low in the evening, and tea without sugar.\n")
    (models / "some-tts.yaml").write_text("id: some-tts\nname: Some TTS\njob: speech\nstatus: in use\ntested: used\n")
    (models / "picks.yaml").write_text("speech: {pick: some-tts, reason: It reads dialogue the way people talk., source: PR 1, date: 2026-01-02}\n")
    srv = make_server(cfg)
    cfg.broadcaster = SectionBroadcaster(section_renderers(cfg), tick_seconds=0.3)
    cfg.broadcaster.start()
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return cfg, srv.server_address[1]


STATE = "() => { const a = document.querySelector('body > audio'); return {at: a.currentTime, paused: a.paused, rate: a.playbackRate, src: a.currentSrc} }"


async def sign_in(ctx, base: str, where: str = "/"):
    page = await ctx.new_page()
    await page.goto(base + where)
    if await page.locator("#loginForm").count():
        await page.fill("#username", "jason")
        await page.fill("#password", PASSWORD)
        await page.click('.login-form button[type="submit"]')
        await page.wait_for_selector("#aliceChat", state="attached")
        await page.goto(base + where)
    return page


async def run(base: str, out: Path, real: bool, look_s: float) -> None:
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        browser = await p.chromium.launch(args=["--no-sandbox"])
        for tag, w, h, phone in VIEWPORTS[:1] if real else VIEWPORTS:
            size = {"viewport": {"width": w, "height": h}, "is_mobile": phone, "has_touch": phone, "device_scale_factor": 2 if phone else 1}
            ctx = await browser.new_context(**size)
            page = await sign_in(ctx, base, "/#page/plan")
            errors: list[str] = []
            page.on("pageerror", lambda e, errors=errors: errors.append(str(e)))
            bar = page.locator("#pageRead .read-bar")
            btn = bar.locator('[data-testid="read-aloud"]')
            await btn.wait_for()
            state = lambda page=page: page.evaluate(STATE)  # noqa: E731
            narrow = lambda page=page: page.evaluate("document.documentElement.scrollWidth <= innerWidth")  # noqa: E731
            check("Read aloud" in await btn.inner_text() and await bar.locator(".read-line").is_hidden(), f"{tag}: a page has the button, and nothing more before the tap")
            await page.screenshot(path=str(out / f"{tag}-page-before.png"))

            if real:
                await page.wait_for_timeout(look_s * 1000)
            t0 = time.monotonic()
            await btn.click()
            await page.wait_for_function("() => document.querySelector('body > audio').currentTime > 0.05", timeout=60000)
            print(f"      {tag}: {time.monotonic() - t0:.2f} s from the tap until it plays", flush=True)
            await page.wait_for_timeout(2500)
            s = await state()
            check(s["at"] > 1.5 and not s["paused"] and "Pause" in await btn.inner_text(), f"{tag}: it plays ({s['at']:.1f} s)")
            check(await narrow(), f"{tag}: no sideways scroll")
            await page.screenshot(path=str(out / f"{tag}-page-playing.png"))
            if real:
                await page.wait_for_timeout(20000)
                s = await state()
                check(s["at"] > 20, f"{tag}: it went on without a gap ({s['at']:.1f} s of 22.5 played)")
                await ctx.close()
                continue

            await bar.locator(".read-line").evaluate("(n) => { n.value = 24; n.dispatchEvent(new Event('input')); n.dispatchEvent(new Event('change')); }")
            await page.wait_for_timeout(700)
            check(24 <= (await state())["at"] < 26, f"{tag}: the line goes there ({(await state())['at']:.1f})")
            await bar.get_by_label("Back 15 seconds").click()
            await page.wait_for_timeout(500)
            check(9 <= (await state())["at"] < 11, f"{tag}: back 15 seconds ({(await state())['at']:.1f})")
            speed = bar.get_by_label("Speed")
            await speed.click()
            check((await state())["rate"] == 1.25 and "1.25" in await speed.inner_text(), f"{tag}: speed 1.25")
            await speed.click()
            await speed.click()
            check((await state())["rate"] == 1, f"{tag}: … 1.5, and 1 again")

            say = lambda who, page=page: page.evaluate("(who) => document.querySelector('#aliceChat').dispatchEvent(new CustomEvent('alice-chat-speaking', {bubbles: true, composed: true, detail: {who}}))", who)  # noqa: E731
            await page.evaluate("document.querySelector('#aliceChat').dispatchEvent(new CustomEvent('alice-chat-conversation', {bubbles: true, detail: {on: true}}))")
            await say("she")
            check((await state())["paused"], f"{tag}: she speaks, it stops")
            await say("nobody")
            await page.wait_for_timeout(900)
            check(not (await state())["paused"], f"{tag}: and goes on after her")
            await say("they")
            await say("nobody")
            await page.wait_for_timeout(1200)
            check((await state())["paused"] and "Go on" in await btn.inner_text(), f"{tag}: somebody speaks, it stops and waits for a tap")
            await page.evaluate("document.querySelector('#aliceChat').dispatchEvent(new CustomEvent('alice-chat-conversation', {bubbles: true, detail: {on: false}}))")

            at = (await state())["at"]
            await page.reload()
            await btn.wait_for()
            check("Go on" in await btn.inner_text(), f"{tag}: after a reload it can go on")
            other = await browser.new_context(**size)
            there = await sign_in(other, base, "/#page/plan")
            b2 = there.locator('#pageRead [data-testid="read-aloud"]')
            await b2.wait_for()
            await b2.click()
            await there.wait_for_timeout(1200)
            s = await there.evaluate(STATE)
            check(at <= s["at"] < at + 3, f"{tag}: on another device, too ({at:.1f} → {s['at']:.1f})")
            await there.locator("#pageRead .read-line").evaluate("(n) => { n.value = n.max - 2; n.dispatchEvent(new Event('input')); n.dispatchEvent(new Event('change')); }")
            await there.wait_for_timeout(4000)
            check("Read aloud" in await b2.inner_text(), f"{tag}: at the end it is as before")
            await other.close()

            await page.evaluate("window.consoleOpenPage('tiny')")
            await page.wait_for_function("() => document.querySelector('#pageBody h1')?.textContent === 'Soon'")
            await page.wait_for_timeout(500)
            check(await bar.count() == 0, f"{tag}: no button where there is nothing to read")

            await page.evaluate("window.consoleOpenReview('house', true)")
            rb = page.locator('#review-read [data-testid="read-aloud"]')
            await rb.wait_for()
            await page.locator('#review-files [data-testid="read-aloud"]').wait_for()
            await rb.click()
            await page.wait_for_timeout(1200)
            check(not (await state())["paused"], f"{tag}: a review page is read")
            await page.screenshot(path=str(out / f"{tag}-review.png"), full_page=True)
            clip = page.locator("#review-files audio")
            await clip.evaluate("a => a.play()")
            await page.wait_for_timeout(400)
            check((await state())["paused"] and not await clip.evaluate("a => a.paused"), f"{tag}: a clip stops the reading")
            await page.locator('#review-files [data-testid="read-aloud"]').click()
            await page.wait_for_timeout(900)
            s = await state()
            check(await clip.evaluate("a => a.paused") and not s["paused"] and "file%2Fhouse" in s["src"], f"{tag}: and its text file, read, stops the clip")
            await page.evaluate("window.consoleActivateTab('about')")
            await page.wait_for_timeout(300)
            check((await state())["paused"], f"{tag}: another tab stops it")
            for name, box in (("about", "#aboutRead"), ("model-notes", "#mnRead")):
                await page.evaluate("(n) => window.consoleActivateTab(n)", name)
                b = page.locator(f'{box} [data-testid="read-aloud"]')
                await b.wait_for()
                await b.click()
                await page.wait_for_timeout(900)
                check(not (await state())["paused"] and await narrow(), f"{tag}: {name} is read")
                await page.screenshot(path=str(out / f"{tag}-{name}.png"))
            check(not errors, f"{tag}: no script errors {errors}")
            await ctx.close()
        await browser.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--voice-dir", type=Path, help="the folder with kokoro/: the real voice, and only the start of a page")
    ap.add_argument("--page", type=Path, help="with --voice-dir: this Markdown file is the page")
    ap.add_argument("--look", type=float, default=3, help="with --voice-dir: seconds between opening the page and the tap")
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="read-aloud-") as t:
        tmp = Path(t)
        _, status_port = seed(tmp, args.page)
        llama = free_port()
        serve(fake_llama(), llama)
        env = {"ALICE_CONSOLE_VOICE": "fake"}
        if args.voice_dir:
            env = {"ALICE_CONSOLE_VOICE": "local", "ALICE_CONSOLE_VOICE_DIR": str(args.voice_dir), "OMP_NUM_THREADS": "4"}
        proc, base = start_console(tmp, "statussite", {"status": status_port, "llama": llama}, tmp, env)
        try:
            asyncio.run(run(base, args.out, bool(args.voice_dir), args.look))
        except BaseException:
            print((tmp / "console.log").read_text()[-3000:])
            raise
        finally:
            proc.terminate()
            proc.wait(20)
    print(f"{len(fails)} failed" if fails else "all good")
    return 1 if fails else 0


if __name__ == "__main__":
    os.environ.pop("ALICE_CONSOLE_AUTH", None)
    sys.exit(main())
