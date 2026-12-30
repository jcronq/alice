#!/usr/bin/env python3
"""A page that is open during a conversation in the phone app leaves the sound alone.

On an iPhone one sound at a time has the microphone: a page in Safari that plays anything takes it
away from the app behind it (live 2026-12-30: the review page read every answer out as well, and
each time the app went deaf for 8 s). All loopback, all invented. In a browser and in the app's own
web view, on several pages, with a conversation going on in the app:
  opening the page, scrolling with a finger, loading it again, pressing Approve, and an answer of
  hers coming in play nothing, open no microphone and don't touch the page's audio session.
  Then he writes on that very page: that answer is read out as always (so the check does hear).

  python3 apps/alice-console/scripts/verify_mic_left_alone.py"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_in_app import UA, fake_site, with_snapshot  # noqa: E402
from verify_local_backends import fake_llama, fake_status_site, free_port, serve, start_console  # noqa: E402
from verify_review_pages import seed, sign_in  # noqa: E402

PATHS = ("/review/voice-phone", "/#page/garden", "/#tasks", "/#chat")
WATCH = """(() => {
  const log = window.sound = [];
  const play = HTMLMediaElement.prototype.play;
  HTMLMediaElement.prototype.play = function () { log.push("play"); return play.call(this); };
  for (const n of ["AudioContext", "webkitAudioContext"]) if (window[n]) window[n] = class extends window[n] { constructor(...a) { super(...a); log.push(n); } };
  if (navigator.mediaDevices) navigator.mediaDevices.getUserMedia = async () => { log.push("microphone"); throw new DOMException("no", "NotAllowedError"); };
  let type = "auto";
  Object.defineProperty(navigator, "audioSession", {configurable: true, value: {get type() { return type; }, set type(t) { type = t; log.push("session " + t); }}});
  window.told = []; window.webkit = {messageHandlers: {alice: {postMessage: m => window.told.push(m)}}};
})();"""


async def run(base: str, rows: list[dict]) -> list[str]:
    from playwright.async_api import async_playwright
    fails: list[str] = []
    n = 0

    def check(ok: object, what: str) -> None:
        print(("ok    " if ok else "FAIL  ") + what, flush=True)
        if not ok:
            fails.append(what)

    def said_in_the_app() -> None:
        nonlocal n
        n += 1
        at = datetime.now(timezone.utc).isoformat()
        rows.append({"id": f"h{n}", "from": "jason", "at": at, "text": f"What about number {n}?", "input": "voice", "client_id": f"app-{n}"})
        rows.append({"id": f"a{n}", "from": "alice", "at": at, "text": f"Number {n} is fine. Nothing to do there.", "kind": "reply", "in_reply_to": at})

    async with async_playwright() as p:
        b = await p.chromium.launch(headless=True, args=["--no-sandbox", "--autoplay-policy=no-user-gesture-required"])
        for tag, agent in (("browser", None), ("app", UA)):
            ctx = await b.new_context(viewport={"width": 390, "height": 700}, is_mobile=True, has_touch=True, **({"user_agent": agent} if agent else {}))
            await ctx.add_init_script(WATCH)
            pg = await ctx.new_page()
            await pg.goto(f"{base}/login")
            await sign_in(pg)
            await pg.wait_for_selector("alice-chat")
            await pg.close()
            for path in PATHS:
                pg = await ctx.new_page()
                await pg.goto(base + path)
                await pg.wait_for_timeout(1500)
                sounds = await pg.evaluate("window.sound")
                if agent:                                      # the app says so; "ambient" is what lets both sound at once
                    await pg.evaluate("window.consoleApp.talking(true)")
                    check(await pg.evaluate("window.sound.pop()") == "session ambient", f"{tag} {path}: the page knows of the conversation")
                said_in_the_app()
                bubble = pg.locator("alice-chat").locator(".chat-bubble.alice", has_text=f"Number {n} is fine")
                await bubble.wait_for(state="attached", timeout=20000)
                cdp = await ctx.new_cdp_session(pg)
                for way in (-900, 500, -300):
                    await cdp.send("Input.synthesizeScrollGesture", {"x": 190, "y": 350, "yDistance": way, "speed": 2500, "gestureSourceType": "touch"})
                await pg.wait_for_timeout(1500)
                approve = pg.get_by_test_id("review-approve")
                if await approve.count() and await approve.is_visible():
                    await approve.click()
                    await pg.wait_for_timeout(500)
                sounds += await pg.evaluate("window.sound")
                await pg.reload()
                await pg.wait_for_timeout(1500)
                sounds += await pg.evaluate("window.sound")
                check(not sounds, f"{tag} {path}: opened, scrolled, answered, loaded again: no sound {sounds}")
                if path == "/#chat" and not agent:
                    chat = pg.locator("alice-chat")
                    await chat.locator("textarea").fill("And here?")
                    await chat.locator('form.chat-composer button[type="submit"]').click()
                    await chat.locator(".chat-bubble", has_text="pong").first.wait_for(timeout=15000)
                    await pg.wait_for_timeout(1500)
                    check("play" in await pg.evaluate("window.sound"), f"{tag}: what he writes here is answered aloud here")
                await pg.close()
            await ctx.close()
        await b.close()
    return fails


def main() -> int:
    os.environ["ALICE_CONSOLE_VOICE"] = "fake"
    rows: list[dict] = []
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        for d in ("bin", "site"):
            (root / d).mkdir()
        ports = {"status": free_port(), "llama": free_port()}
        _, review_port = seed(root / "site", None)
        assert serve(fake_site(with_snapshot(fake_status_site(rows, [])), review_port), ports["status"])
        assert serve(fake_llama(), ports["llama"])
        proc, base = start_console(root, "statussite", ports, root / "bin")
        try:
            fails = asyncio.run(run(base, rows))
        finally:
            proc.terminate()
            proc.wait(10)
    print("FAILED" if fails else "all fine", *fails, sep="\n")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
