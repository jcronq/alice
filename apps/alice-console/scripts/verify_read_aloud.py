#!/usr/bin/env python3
"""Playwright pass for "Read aloud" in the chat message menu — fakes only.

Console (statussite mode) against a fake status-site seeded with a long
markdown Alice reply (code block, bold, link) and a short message from
Jason; ``ALICE_CONSOLE_VOICE=fake`` (beep TTS). No live Alice / TTS / GPU.

Checks:
  * desktop right-click → menu has Read aloud + Rewind / Edit / Delete
  * Read aloud → several sentence-sized /speak requests, no code / markdown
    sent, audio plays, the item turns into "Stop reading"; Stop stops it
    and the item flips back; played to the end it also flips back
  * Jason's own messages can be read aloud too
  * without mutate-url the menu still opens with just Read aloud + Cancel
  * phone (touch, iPhone UA): touch-and-hold opens the menu, no text
    selection, bubble has -webkit-touch-callout: none + user-select: none

    python3 apps/alice-console/scripts/verify_read_aloud.py --out /tmp/read-shots
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
import tempfile
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import StreamingResponse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify_local_backends as vlb  # noqa: E402

LONG = (
    "Here's the **deploy plan** for tonight, Jason. First I'll build the image on aimax1. "
    "Then I'll run the smoke tests against the staging copy.\n\n"
    "```bash\ndocker buildx bake alice. secret-token-xyz\n```\n\n"
    "If those pass, I restart the console while nobody is chatting. "
    "See [the runbook](https://example.com/runbook) for the rollback steps. "
    "The whole thing should take about ten minutes, and I'll ping you when it's done."
)
MINE = "Can you read this one back to me please?"
ROWS = [
    {"from": "jason", "at": "2026-12-19T20:00:00+00:00", "text": MINE, "id": "j1"},
    {"from": "alice", "at": "2026-12-19T20:00:30+00:00", "text": LONG, "id": "a1"},
]
IPHONE_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 "
             "(KHTML, like Gecko) Version/18.1 Mobile/15E148 Safari/604.1")

INIT_JS = """
window.__speak = [];
window.__played = 0;
const _play = HTMLMediaElement.prototype.play;
HTMLMediaElement.prototype.play = function () {
  if (String(this.src || '').startsWith('blob:')) window.__played += 1;
  return _play.call(this);
};
const _f = window.fetch;
window.fetch = function (url, opts) {
  if (String(url).endsWith('/speak')) {
    try { window.__speak.push(JSON.parse(opts.body).text); } catch (e) {}
  }
  return _f.apply(this, arguments);
};
"""


def fake_status_site() -> FastAPI:
    app = FastAPI()

    @app.get("/api/chat")
    async def get_chat(limit: int = 200):
        return {"messages": ROWS[-limit:]}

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


async def check_menu_items(chat, tag: str) -> list[str]:
    """Right after the menu opens (no repaint yet): every item has a visible
    label and the same height. Jason's iPhone showed Read aloud as a blank,
    shorter first item."""
    rows = await chat.locator(".sheet-body .sheet-btn").evaluate_all(
        "bs => bs.map(b => [b.dataset.action, b.innerText.trim(), b.getBoundingClientRect().height])")
    fails = []
    for action, text, _h in rows:
        if not text:
            fails.append(f"{tag}: menu item {action!r} has no label")
    if rows and rows[0][0] == "read-aloud" and rows[0][1] != "🔊 Read aloud":
        fails.append(f"{tag}: read-aloud label {rows[0][1]!r}")
    hs = [round(h) for _a, t, h in rows if t]
    if rows and hs and abs(round(rows[0][2]) - max(set(hs), key=hs.count)) > 2:
        fails.append(f"{tag}: first item height {rows[0][2]:.0f}px vs others {hs}")
    return fails


async def run(base: str, out: Path) -> list[str]:
    from playwright.async_api import async_playwright

    fails: list[str] = []
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=[
            "--no-sandbox", "--disable-dev-shm-usage", "--autoplay-policy=no-user-gesture-required"])

        # ── desktop ──
        ctx = await browser.new_context(viewport={"width": 1280, "height": 860})
        await ctx.add_init_script(INIT_JS)
        page = await ctx.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        await _login(page, base)
        chat = page.locator("alice-chat")
        alice = chat.locator(".chat-bubble.alice", has_text="deploy plan").first
        await alice.wait_for(timeout=10000)
        read = chat.locator('.sheet-btn[data-action="read-aloud"]')

        await alice.click(button="right")
        await read.wait_for(timeout=3000)
        acts = await chat.locator(".sheet-body .sheet-btn").evaluate_all("bs => bs.map(b => b.dataset.action)")
        if acts != ["copy", "copy-code", "read-aloud", "reply", "rewind", "edit", "delete", "cancel"]:  # her reply has a code block
            fails.append(f"desktop menu items: {acts!r}")
        fails += await check_menu_items(chat, "desktop")
        await page.screenshot(path=str(out / "read-menu-desktop.png"))
        await read.click()
        try:
            await chat.locator('.sheet-btn[data-action="read-aloud"][data-state="playing"]').wait_for(timeout=3000)
        except Exception:
            fails.append("item did not turn into Stop while playing")
        if "Stop" not in await read.inner_text():
            fails.append(f"playing label: {await read.inner_text()!r}")
        await page.wait_for_timeout(400)
        await page.screenshot(path=str(out / "read-playing-desktop.png"))
        await read.click()          # Stop
        await page.wait_for_timeout(300)
        paused = await page.evaluate(
            "(() => { const a = document.querySelector('alice-chat')._audio; return !a || a.paused; })()")
        if not paused:
            fails.append("Stop did not stop playback")
        if "Read aloud" not in await read.inner_text():
            fails.append(f"after stop label: {await read.inner_text()!r}")

        # Play to the end; the label flips back by itself.
        await page.evaluate("window.__speak = []")
        await read.click()
        try:
            await chat.locator('.sheet-btn[data-action="read-aloud"]:not([data-state="playing"])').wait_for(timeout=30000)
        except Exception:
            fails.append("label never flipped back after reading finished")
        spoken = await page.evaluate("window.__speak")
        print("chunks:", spoken)
        joined = " ".join(spoken)
        if len(spoken) < 3:
            fails.append(f"long message not chunked by sentence: {spoken!r}")
        for bad in ("```", "secret-token", "docker buildx", "**", "https://"):
            if bad in joined:
                fails.append(f"spoken text contains {bad!r}")
        if not joined.startswith("Here's the deploy plan") or "ping you when it's done." not in joined:
            fails.append(f"spoken text incomplete: {joined[:80]!r}…")
        if await page.evaluate("window.__played") < 3:
            fails.append("audio did not play")
        await chat.locator('.sheet-btn[data-action="cancel"]').click()

        # Jason's own message.
        await page.evaluate("window.__speak = []")
        await chat.locator(".chat-bubble.jason", has_text=MINE).first.click(button="right")
        await read.click()
        await page.wait_for_timeout(800)
        if await page.evaluate("window.__speak") != [MINE]:
            fails.append(f"own message read: {await page.evaluate('window.__speak')!r}")
        await page.keyboard.press("Escape")

        # No mutate-url → menu with only Read aloud + Cancel.
        await page.evaluate("document.querySelector('alice-chat').removeAttribute('mutate-url')")
        await alice.click(button="right")
        await read.wait_for(timeout=3000)
        acts = await chat.locator(".sheet-body .sheet-btn").evaluate_all("bs => bs.map(b => b.dataset.action)")
        if acts != ["copy", "copy-code", "read-aloud", "reply", "cancel"]:
            fails.append(f"menu without mutate-url: {acts!r}")
        await page.screenshot(path=str(out / "read-menu-voice-only.png"))
        if errors:
            fails.append(f"desktop page errors: {errors[:3]}")
        await ctx.close()

        # ── phone: touch-and-hold ──
        ctx = await browser.new_context(viewport=vlb.PHONE, has_touch=True, is_mobile=True,
                                        user_agent=IPHONE_UA, device_scale_factor=2)
        await ctx.add_init_script(INIT_JS)
        page = await ctx.new_page()
        await _login(page, base)
        chat = page.locator("alice-chat")
        alice = chat.locator(".chat-bubble.alice", has_text="deploy plan").first
        await alice.wait_for(timeout=10000)
        style = await alice.evaluate(
            "el => { const s = getComputedStyle(el); return [s.webkitTouchCallout || s.getPropertyValue('-webkit-touch-callout'), s.userSelect || s.webkitUserSelect]; }")
        if style[1] != "none":
            fails.append(f"bubble user-select on touch: {style!r}")
        if style[0] not in ("none", ""):  # Chromium has no touch-callout; WebKit must be none
            fails.append(f"bubble touch-callout: {style!r}")
        box = await alice.bounding_box()
        x, y = box["x"] + box["width"] / 2, box["y"] + 30
        cdp = await ctx.new_cdp_session(page)
        await cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": x, "y": y}]})
        await page.wait_for_timeout(800)
        await cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
        try:
            await chat.locator('.sheet-btn[data-action="read-aloud"]').wait_for(timeout=3000)
        except Exception:
            fails.append("touch-and-hold did not open the menu")
        sel = await page.evaluate("String(window.getSelection())")
        if sel:
            fails.append(f"touch-and-hold selected text: {sel[:40]!r}")
        fails += await check_menu_items(chat, "phone")
        await page.screenshot(path=str(out / "read-menu-phone.png"))
        await chat.locator('.sheet-btn[data-action="read-aloud"]').tap()
        await page.wait_for_timeout(400)
        await page.screenshot(path=str(out / "read-playing-phone.png"))
        if "Stop" not in await chat.locator('.sheet-btn[data-action="read-aloud"]').inner_text():
            fails.append("phone: item not Stop while playing")
        await ctx.close()
        await browser.close()
    return fails


async def run_webkit(base: str, out: Path) -> list[str]:
    """WebKit, iPhone 13 profile: open the menu (contextmenu, which the
    long-press path also ends in) and check the items as Safari renders them."""
    from playwright.async_api import async_playwright

    fails: list[str] = []
    async with async_playwright() as p:
        browser = await p.webkit.launch()
        ctx = await browser.new_context(**p.devices["iPhone 13"])
        page = await ctx.new_page()
        await _login(page, base)
        chat = page.locator("alice-chat")
        alice = chat.locator(".chat-bubble.alice", has_text="deploy plan").first
        await alice.wait_for(timeout=10000)
        await alice.evaluate("el => { const r = el.getBoundingClientRect(); el.dispatchEvent(new MouseEvent("
                             "'contextmenu', {bubbles: true, composed: true, cancelable: true, "
                             "clientX: r.x + 20, clientY: r.y + 20})); }")
        await chat.locator('.sheet-btn[data-action="read-aloud"]').wait_for(timeout=5000)
        fails += await check_menu_items(chat, "webkit-iphone")
        await page.screenshot(path=str(out / "read-menu-webkit-iphone.png"))
        await browser.close()
    return fails


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/read-shots")
    ap.add_argument("--webkit", action="store_true", help="only the WebKit iPhone menu check")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    os.environ["ALICE_CONSOLE_VOICE"] = "fake"
    ports = {"status": vlb.free_port(), "llama": vlb.free_port()}
    assert vlb.serve(fake_status_site(), ports["status"])
    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "console"
        root.mkdir()
        bindir = Path(td) / "bin"
        bindir.mkdir()
        proc, base = vlb.start_console(root, "statussite", ports, bindir)
        try:
            fails = asyncio.run(run_webkit(base, out) if args.webkit else run(base, out))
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
