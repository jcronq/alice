#!/usr/bin/env python3
"""Playwright pass for Reply (message menu + swipe) — fakes only.

Console (statussite mode) against a fake status-site that stores whatever
is posted (reply fields included) and serves it back.

  * desktop: right-click Alice's message → "↩ Reply" → strip above the input
    with "Alice · time" + snippet; ✕ cancels; Reply again, type, send →
    the POST carries reply_to (the message's at) + reply_quote + reply_label;
    the sent bubble renders the quote; tapping the quote highlights the original
  * a reply without voice-url / mutate-url still has the menu (Reply + Cancel)
  * phone (touch): swipe Alice's bubble right → the strip appears; screenshot

    python3 apps/alice-console/scripts/verify_reply.py --out /tmp/reply-shots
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

ALICE_AT = "2026-12-19T21:48:00+00:00"
ROWS = [
    {"from": "jason", "at": "2026-12-19T21:47:00+00:00", "text": "Can you check the garage sensor?", "id": "j1"},
    {"from": "alice", "at": ALICE_AT, "id": "a1",
     "text": "The garage sensor dropped off twice last night, around 2 and 4 AM. Want me to restart its bridge?"},
]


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
        for k in ("client_id", "reply_to", "reply_quote", "reply_label"):
            if d.get(k):
                row[k] = d[k]
        rows.append(row)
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
    await page.wait_for_selector("#profileBtn", timeout=10000)


async def run(base: str, out: Path, sends: list[dict]) -> list[str]:
    from playwright.async_api import async_playwright

    fails: list[str] = []
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        ctx = await browser.new_context(viewport={"width": 1280, "height": 860})
        page = await ctx.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        await _login(page, base)
        chat = page.locator("alice-chat")
        alice = chat.locator(".chat-bubble.alice", has_text="garage sensor dropped").first
        await alice.wait_for(timeout=10000)
        strip = chat.locator(".reply-strip")

        await alice.click(button="right")
        await chat.locator('.sheet-btn[data-action="reply"]').click()
        await strip.wait_for(state="visible", timeout=3000)
        txt = await strip.inner_text()
        if "Alice" not in txt or "garage sensor dropped" not in txt:
            fails.append(f"strip text: {txt!r}")
        await page.screenshot(path=str(out / "reply-strip-desktop.png"))
        await chat.locator(".reply-strip-x").click()
        if await strip.is_visible():
            fails.append("✕ did not cancel the reply")

        await alice.click(button="right")
        await chat.locator('.sheet-btn[data-action="reply"]').click()
        await chat.locator("textarea").fill("Yes, restart it.")
        await chat.locator("textarea").press("Enter")
        mine = chat.locator(".chat-bubble.jason", has_text="Yes, restart it.").first
        await mine.wait_for(timeout=8000)
        await page.wait_for_timeout(1500)   # the stored row replaces the echo
        if not sends or sends[-1].get("reply_to") != ALICE_AT:
            fails.append(f"reply_to not sent: {sends[-1:]}")
        else:
            q, lab = sends[-1].get("reply_quote", ""), sends[-1].get("reply_label", "")
            if not q.startswith("The garage sensor dropped off") or not lab.startswith("Alice, "):
                fails.append(f"reply quote/label: {q!r} / {lab!r}")
        if await strip.is_visible():
            fails.append("strip still showing after send")
        rq = mine.locator(".reply-quote")
        if not await rq.count() or "garage sensor" not in await rq.inner_text():
            fails.append("sent bubble doesn't render the quote")
        else:
            await rq.click()
            try:
                await chat.locator(".chat-bubble.alice.flash").wait_for(timeout=2000)
            except Exception:
                fails.append("tapping the quote didn't highlight the original")
        await page.screenshot(path=str(out / "reply-sent-desktop.png"))

        # No voice / mutate: the menu still opens with Copy + Reply + Cancel.
        await page.evaluate("""() => { const c = document.querySelector('alice-chat');
            c.removeAttribute('mutate-url'); c.removeAttribute('voice-url'); }""")
        await alice.click(button="right")
        acts = await chat.locator(".sheet-body .sheet-btn").evaluate_all("bs => bs.map(b => b.dataset.action)")
        if acts[:2] != ["copy", "reply"] or acts[-1:] != ["cancel"]:
            fails.append(f"menu without voice/mutate: {acts}")
        await page.keyboard.press("Escape")
        if errors:
            fails.append(f"desktop page errors: {errors[:3]}")
        await ctx.close()

        # Phone: swipe right to reply.
        ctx = await browser.new_context(viewport=vlb.PHONE, has_touch=True, is_mobile=True, device_scale_factor=2)
        page = await ctx.new_page()
        await _login(page, base)
        chat = page.locator("alice-chat")
        alice = chat.locator(".chat-bubble.alice", has_text="garage sensor dropped").first
        await alice.wait_for(timeout=10000)
        box = await alice.bounding_box()
        x, y = box["x"] + 30, box["y"] + box["height"] / 2
        cdp = await ctx.new_cdp_session(page)
        await cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": x, "y": y}]})
        for dx in range(0, 101, 10):
            await cdp.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": [{"x": x + dx, "y": y + 2}]})
            await page.wait_for_timeout(16)
        await cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
        try:
            await chat.locator(".reply-strip").wait_for(state="visible", timeout=3000)
        except Exception:
            fails.append("swipe right did not start a reply")
        await page.screenshot(path=str(out / "reply-swipe-phone.png"))
        # A vertical drag is a scroll, not a reply.
        await chat.locator(".reply-strip-x").tap()
        await cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": x, "y": y}]})
        for dy in range(0, 101, 10):
            await cdp.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": [{"x": x + 3, "y": y - dy}]})
        await cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
        await page.wait_for_timeout(300)
        if await chat.locator(".reply-strip").is_visible():
            fails.append("a vertical scroll started a reply")
        await ctx.close()
        await browser.close()
    return fails


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/reply-shots")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    os.environ["ALICE_CONSOLE_VOICE"] = "fake"
    rows = [dict(r) for r in ROWS]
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
