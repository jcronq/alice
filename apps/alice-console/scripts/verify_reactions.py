#!/usr/bin/env python3
"""Playwright pass for emoji reactions: this tree's console in front of this
tree's real status site, both on loopback with a throwaway status directory.

  * phone (touch): hold a message → emoji row on top of the menu → the reaction
    is under the message at once, is stored, survives a reload, and shows on the
    status site's own chat without a reload; tapping it takes it off in both
  * the small smiley opens the row alone (long message, sound message); holding
    the sound player, scrolling and swiping to reply stay what they were
  * Alice's ``status-chat --react`` shows up live on his message
  * a reaction that can't be saved goes away again, with a note
  * 👎 writes one surface with the message, after the wait; ❤️ and 😂 write none
    and come along with his next message

    python3 apps/alice-console/scripts/verify_reactions.py --out /tmp/reaction-shots
"""
from __future__ import annotations

import argparse
import asyncio
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import wave
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(Path(__file__).resolve().parent), str(REPO / "src"), str(REPO)]
import verify_local_backends as vlb  # noqa: E402

from status_site import server  # noqa: E402
from status_site._sse import SectionBroadcaster  # noqa: E402
from status_site.server import Config, make_server, section_renderers  # noqa: E402
from tests import esm_sh  # noqa: E402

KEY = "fake-key"  # what verify_local_backends gives the console
DAY = "2026-12-19"
LONG, SOUND, HIS, SHORT = (f"{DAY}T21:4{i}:00-0500" for i in range(4))
LONG_TEXT = "The garage sensor dropped off twice last night.\n\n" + "\n".join(
    f"- Check {i}: the bridge answered, the signal was weak, and the battery reads fine." for i in range(1, 9)
) + "\n\nI would move the bridge one shelf up before replacing anything."


def start_status_site(root: Path) -> tuple[Config, str]:
    status, uploads = root / "status", root / "uploads"
    sound = uploads / "alice" / DAY / "20261219-214200-0-chime.wav"
    sound.parent.mkdir(parents=True)
    status.mkdir()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setparams((1, 2, 8000, 0, "NONE", ""))
        w.writeframes(b"\0\0" * 8000 * 3)
    sound.write_bytes(buf.getvalue())
    (status / "index.md").write_text("# Overview\n")
    (status / "pages.json").write_text('[{"slug":"index","title":"Overview"}]')
    rows = [
        {"from": "alice", "at": f"{DAY}T20:{i:02d}:00-0500", "text": f"Earlier note {i}."} for i in range(12)
    ] + [
        {"from": "alice", "at": LONG, "text": LONG_TEXT},
        {"from": "alice", "at": SOUND, "text": "", "files": ["chime.wav"], "attachments": [
            {"name": "chime.wav", "path": str(sound), "bytes": sound.stat().st_size, "content_type": "audio/wav"}]},
        {"from": "jason", "at": HIS, "text": "Please move it one shelf up."},
        {"from": "alice", "at": SHORT, "text": "Done."},
    ]
    (status / ".chat.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    cfg = Config(status_dir=status, surface_dir=root / "surface", upload_dir=uploads, key=KEY,
                 port=0, host="127.0.0.1", sse_tick_seconds=0.3)
    srv = make_server(cfg)
    cfg.broadcaster = SectionBroadcaster(section_renderers(cfg), tick_seconds=0.3)
    cfg.broadcaster.start()
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return cfg, f"http://127.0.0.1:{srv.server_address[1]}"


async def login(page, base):
    await page.goto(f"{base}/login")
    await page.fill("#username", "jason")
    await page.fill("#password", vlb.PASSWORD)
    await page.click('.login-form button[type="submit"]')
    await page.wait_for_selector("#profileBtn", timeout=10000)
    await page.locator(".chat-log.react-on").wait_for(timeout=10000)
    # Messages are redrawn, and move, once the markdown library is there.
    await page.wait_for_function("() => document.querySelector('alice-chat')?._marked", timeout=10000)


async def run(base: str, site: str, cfg: Config, out: Path) -> list[str]:
    from playwright.async_api import async_playwright

    fails: list[str] = []

    def check(ok, what):
        print(("ok   " if ok else "FAIL ") + what)
        if not ok:
            fails.append(what)

    def bubble(page, at):
        return page.locator(f'alice-chat .chat-bubble:has(time[datetime="{at}"])')

    async def chips(page, at, want, ms=4000):
        loc = bubble(page, at).locator(".reaction")
        for _ in range(ms // 50):
            # One read: a chip that goes away between count() and nth() is waited for, 30 s.
            got = await loc.evaluate_all("els => els.map(e => e.dataset.emoji)")
            if got == want:
                return True
            await page.wait_for_timeout(50)
        return False

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        errors: list[str] = []
        phone = await browser.new_context(viewport=vlb.PHONE, has_touch=True, is_mobile=True, device_scale_factor=2)
        page = await phone.new_page()
        page.on("pageerror", lambda e: errors.append(str(e)))
        await login(page, base)
        desk = await browser.new_context(viewport={"width": 1440, "height": 900})
        await esm_sh.serve(desk)
        other = await desk.new_page()
        other.on("pageerror", lambda e: errors.append(str(e)))
        await other.add_init_script(f"localStorage.setItem('alice-key', '{KEY}')")
        await other.goto(f"{site}/#chat")
        await bubble(other, SHORT).wait_for(timeout=10000)
        cdp = await phone.new_cdp_session(page)
        sheet = page.locator("alice-chat .msg-sheet")

        async def touch(kind, x=0, y=0):
            await cdp.send("Input.dispatchTouchEvent",
                           {"type": kind, "touchPoints": [] if kind == "touchEnd" else [{"x": x, "y": y}]})

        async def centre(loc):
            await loc.scroll_into_view_if_needed()
            b = await loc.bounding_box()
            return b["x"] + b["width"] / 2, b["y"] + b["height"] / 2

        async def hold(loc, ms=750):
            await touch("touchStart", *await centre(loc))
            await page.wait_for_timeout(ms)
            await touch("touchEnd")
            await page.wait_for_timeout(500)

        # Hold → menu with the emoji row → at once under the message.
        await hold(bubble(page, SHORT).locator(".body"))
        check(await sheet.locator(".react-btn").count() == 5, "holding a message offers the five emoji")
        check(await sheet.locator('[data-action="reply"]').count() == 1, "the menu still has Reply")
        await page.screenshot(path=str(out / "phone-hold-menu.png"))

        async def slow(route):
            await asyncio.sleep(1.5)
            await route.continue_()

        await page.route("**/api/chat/react", slow)
        await sheet.locator('.react-btn[data-emoji="👍"]').tap()
        check(await chips(page, SHORT, ["👍"], 300), "the reaction shows at once")
        await page.wait_for_timeout(2000)
        await page.unroute("**/api/chat/react")
        check(await chips(other, SHORT, ["👍"]), "the status site shows it without a reload")

        # The smiley: the row alone, on a long and on a sound message.
        for at, emoji, name in ((LONG, "❤️", "long"), (SOUND, "😂", "sound")):
            btn = bubble(page, at).locator(".react-add")
            box = await btn.bounding_box()
            check(box["width"] >= 44 and box["height"] >= 36, f"the smiley is big enough to tap ({name})")
            await btn.tap()
            check(await sheet.locator(".sheet-btn").count() == 1, f"the smiley opens the row alone ({name})")
            if name == "sound":
                await page.screenshot(path=str(out / "phone-smiley.png"))
            await sheet.locator(f'.react-btn[data-emoji="{emoji}"]').tap()
            check(await chips(page, at, [emoji]), f"reaction on the {name} message")

        # What was there before still works.
        await hold(bubble(page, SOUND).locator("audio"))
        check(not await sheet.is_visible(), "holding the sound player leaves it to the player")
        x, y = await centre(bubble(page, LONG))
        top = await page.locator("alice-chat .chat-log").evaluate("e => e.scrollTop")
        await touch("touchStart", x, y)
        for i in range(1, 12):
            await touch("touchMove", x, y + 15 * i)
            await page.wait_for_timeout(60)
        await page.wait_for_timeout(300)
        await touch("touchEnd")
        now = await page.locator("alice-chat .chat-log").evaluate("e => e.scrollTop")
        check(now < top and not await sheet.is_visible(), "dragging scrolls and opens nothing")
        x, y = await centre(bubble(page, SHORT).locator(".body"))
        await touch("touchStart", x, y)
        for i in range(1, 10):
            await touch("touchMove", x + 10 * i, y)
        await touch("touchEnd")
        check(await page.locator("alice-chat .reply-strip").is_visible(), "swiping still replies")
        await page.locator("alice-chat .reply-strip-x").tap()

        # Alice reacts to him.
        cli = subprocess.run([str(REPO / "bin/status-chat"), "--react", "👍"], capture_output=True, text=True,
                             env={**os.environ, "ALICE_SRC": str(REPO / "src"), "STATUS_DIR": str(cfg.status_dir)})
        check(cli.returncode == 0, f"status-chat --react: {cli.stdout.strip()}{cli.stderr.strip()}")
        check(await chips(page, HIS, ["👍"], 7000), "Alice's reaction shows live in the console")
        check(await chips(other, HIS, ["👍"], 7000), "Alice's reaction shows live on the status site")

        await page.reload()
        await bubble(page, SHORT).wait_for(timeout=10000)
        check(all([await chips(page, at, [e]) for at, e in
                   ((SHORT, "👍"), (LONG, "❤️"), (SOUND, "😂"), (HIS, "👍"))]), "all still there after a reload")
        log = page.locator("alice-chat .chat-log")
        await page.wait_for_timeout(500)
        await page.screenshot(path=str(out / "phone-bottom.png"))
        await log.evaluate("e => e.scrollTop -= 330")
        await page.wait_for_timeout(300)
        await page.screenshot(path=str(out / "phone-long.png"))
        wide = await page.evaluate("document.documentElement.scrollWidth")
        check(wide <= 390, f"nothing wider than the phone ({wide})")

        d2 = await desk.new_page()
        await login(d2, base)
        await bubble(d2, SHORT).wait_for(timeout=10000)
        await chips(d2, SHORT, ["👍"])
        await d2.screenshot(path=str(out / "desktop-console.png"))
        await bubble(d2, SHORT).click(button="right")
        await d2.screenshot(path=str(out / "desktop-menu.png"))
        await d2.close()
        await other.screenshot(path=str(out / "desktop-status-site.png"))

        # Off again, from the other side.
        await bubble(other, SHORT).locator(".reaction").click()
        check(await chips(other, SHORT, [], 300), "tapping it takes it off at once")
        check(await chips(page, SHORT, [], 7000), "and off in the console, without a reload")

        # Can't be saved: gone again, and he's told.
        await page.route("**/api/chat/react", lambda r: r.fulfill(status=502, body="{}"))
        await bubble(page, SHORT).locator(".react-add").tap()
        await sheet.locator('.react-btn[data-emoji="👎"]').tap()
        await page.locator("alice-chat .copy-toast", has_text="Couldn't save").wait_for(timeout=3000)
        check(await chips(page, SHORT, []), "an unsaved reaction goes away")
        await page.unroute("**/api/chat/react")

        def docs():
            return [f.read_text() for f in sorted(cfg.surface_dir.glob("*.md"))]

        await page.wait_for_timeout(int(server.REACTION_TURN_DELAY_S * 1000) + 500)
        check(not docs(), "none of these started a turn")
        await bubble(page, LONG).locator(".react-add").tap()
        await sheet.locator('.react-btn[data-emoji="👎"]').tap()
        check(await chips(page, LONG, ["👎"], 300), "another emoji replaces the first")
        await page.wait_for_timeout(1000)
        check(not docs(), "👎 waits a few seconds")
        await page.wait_for_timeout(int(server.REACTION_TURN_DELAY_S * 1000))
        check(len(docs()) == 1 and "Jason reacted 👎" in docs()[0] and LONG_TEXT in docs()[0],
              "then starts one turn, with the message")
        await page.locator("alice-chat textarea").fill("Thanks!")
        await page.locator("alice-chat button[type=submit]").tap()
        await page.locator("alice-chat .chat-bubble.jason", has_text="Thanks!").wait_for(timeout=5000)
        await page.wait_for_timeout(1000)
        last = docs()[-1]
        check(len(docs()) == 2 and "Jason reacted 😂 to your message with an attachment" in last
              and "reacted 👍" not in last and "reacted 👎" not in last, "his next message carries the others")
        check(not errors, f"no page errors {errors[:3]}")
        await browser.close()
    return fails


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=Path, default=Path("/tmp/reaction-shots"))
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        cfg, site = start_status_site(root)
        ports = {"status": int(site.rsplit(":", 1)[1]), "llama": vlb.free_port()}
        proc, base = vlb.start_console(root, "statussite", ports, root)
        try:
            fails = asyncio.run(run(base, site, cfg, args.out))
        finally:
            proc.terminate()
            proc.wait(10)
    print("FAILED: " + "; ".join(fails) if fails else f"all checks passed, screenshots in {args.out}")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
