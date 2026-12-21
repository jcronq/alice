#!/usr/bin/env python3
"""Playwright pass: a second person (household role) on a LOCAL console.

All loopback, all fake (no live Alice, no live status-site, no LLM). A fake
status-site keeps one chat log per thread. Checks, desktop + phone:

  * Katie added with scripts/add_principal.py; first sign-in with the
    initial password lands on Profile & sign-in with nothing else showing,
    and setting her own password unlocks chat.
  * Her view: Chat + her account only (no Tasks/Activity/Pages/System);
    owner-only hash routes bounce to Chat.
  * Her send goes to thread "katie" (never the default thread), renders as
    *her* bubble, gets the reply; Jason's messages never appear.
  * Jason, signed in afterwards, still sees his tabs and his thread only.

  python3 scripts/verify_household.py --out screenshots/household
Exit 0 = all checks passed.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify_local_backends as vlb  # noqa: E402

KATIE_PW = "katie-local-passphrase"


def fake_threaded_status_site(threads: dict[str, list[dict]], sends: list[dict]) -> FastAPI:
    app = FastAPI()

    def log(thread: str | None) -> list[dict]:
        return threads.setdefault(thread or "", [])

    @app.get("/api/chat")
    async def get_chat(limit: int = 200, thread: str | None = None):
        return {"messages": log(thread)[-limit:]}

    @app.post("/api/chat")
    async def post_chat(req: Request):
        d = await req.json()
        sends.append(d)
        t = d.get("thread") or ""
        row = {"from": t or "jason", "at": datetime.now(timezone.utc).isoformat(), "text": d["text"],
               "files": [], "attachments": []}
        if d.get("client_id"):
            row["client_id"] = d["client_id"]
        log(t).append(row)
        log(t).append({"from": "alice", "at": datetime.now(timezone.utc).isoformat(),
                       "text": f"pong ({t or 'jason'})"})
        return {"ok": True}

    async def keepalive(first: bytes):
        yield first
        while True:
            await asyncio.sleep(15)
            yield b": keepalive\n\n"

    @app.get("/api/events")
    async def events():
        return StreamingResponse(keepalive(b'data: {"type":"snapshot"}\n\n'), media_type="text/event-stream")

    @app.get("/api/chat/stream")
    async def stream(thread: str | None = None):
        return StreamingResponse(keepalive(b": alice-chat-stream v1\n\n"), media_type="text/event-stream")

    return app


async def run(base: str, out: Path, threads: dict, sends: list, initial_pw: str) -> list[str]:
    from playwright.async_api import async_playwright

    fails: list[str] = []
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        for label, viewport in (("desktop", {"width": 1400, "height": 900}), ("phone", vlb.PHONE)):
            ctx = await browser.new_context(viewport=viewport)
            page = await ctx.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            pw = initial_pw if label == "desktop" else KATIE_PW
            await page.goto(f"{base}/login")
            await page.fill("#username", "katie")
            await page.fill("#password", pw)
            await page.click('.login-form button[type="submit"]')
            await page.wait_for_selector("#profileBtn", timeout=10000)
            await page.wait_for_timeout(1500)
            if label == "desktop":
                # Initial password: only the account panel.
                if not await page.locator('[data-panel="account"].active').count():
                    fails.append("initial: account panel not active")
                if await page.locator("alice-chat").count():
                    fails.append("initial: chat mounted for initial-password session")
                await page.screenshot(path=str(out / "katie-initial.png"), full_page=True)
                r = await page.evaluate(
                    """async ([cur, nw]) => (await fetch('/api/account/password', {method: 'POST',
                       credentials: 'same-origin', headers: {'Content-Type': 'application/json'},
                       body: JSON.stringify({current: cur, new: nw})})).status""", [pw, KATIE_PW])
                if r != 200:
                    fails.append(f"change password -> {r}")
                await page.goto(f"{base}/")
                await page.wait_for_selector("#profileBtn", timeout=10000)
                await page.wait_for_timeout(1500)
            visible = await page.evaluate("""() => [...document.querySelectorAll('.tab[data-tab]')]
                .filter(e => e.offsetParent !== null).map(e => e.dataset.tab)""")
            bad = sorted(set(visible) - {"chat", "account"})
            if bad:
                fails.append(f"{label}: owner-only tabs visible: {bad}")
            if await page.locator("#pageTabs").is_visible():
                fails.append(f"{label}: page tabs visible")
            ta = page.locator("alice-chat").locator("textarea")
            await ta.wait_for(timeout=10000)
            msg = f"hello from katie {label}"
            await ta.fill(msg)
            await page.locator("alice-chat").locator('form.chat-composer button[type="submit"]').click()
            try:
                await page.locator("alice-chat").locator(".chat-bubble", has_text="pong (katie)").first.wait_for(timeout=15000)
            except Exception:
                fails.append(f"{label}: reply never rendered")
            await page.wait_for_timeout(3500)
            mine = await page.locator("alice-chat").locator(".chat-bubble.jason", has_text=msg).count()
            if mine != 1:
                fails.append(f"{label}: her message as her own bubble x{mine} (want 1)")
            if await page.locator("alice-chat").locator(".chat-bubble", has_text="JASON PRIVATE").count():
                fails.append(f"{label}: Jason's message leaked into Katie's chat")
            await page.screenshot(path=str(out / f"katie-chat-{label}.png"), full_page=True)
            await page.goto(f"{base}/#config")
            await page.wait_for_timeout(2000)
            if not await page.locator('[data-panel="chat"].active').count():
                fails.append(f"{label}: #config did not bounce to chat")
            await vlb_open_menu(page)
            await page.screenshot(path=str(out / f"katie-menu-{label}.png"), full_page=True)
            if errors:
                fails.append(f"{label}: page errors {errors[:3]}")
            await ctx.close()

        # Jason afterwards: his tabs, his thread.
        ctx = await browser.new_context(viewport={"width": 1400, "height": 900})
        page = await ctx.new_page()
        await page.goto(f"{base}/login")
        await page.fill("#username", "jason")
        await page.fill("#password", vlb.PASSWORD)
        await page.click('.login-form button[type="submit"]')
        await page.wait_for_selector("#profileBtn", timeout=10000)
        await page.wait_for_timeout(2500)
        visible = await page.evaluate("""() => [...document.querySelectorAll('.tab[data-tab]')]
            .filter(e => e.offsetParent !== null).map(e => e.dataset.tab)""")
        for t in ("chat", "tasks", "activity"):
            if t not in visible:
                fails.append(f"jason: tab {t} hidden")
        try:
            await page.locator("alice-chat").locator(".chat-bubble", has_text="JASON PRIVATE").first.wait_for(timeout=10000)
        except Exception:
            fails.append("jason: his own message missing")
        if await page.locator("alice-chat").locator(".chat-bubble", has_text="hello from katie").count():
            fails.append("jason: Katie's thread leaked into his chat")
        await page.screenshot(path=str(out / "jason-chat.png"), full_page=True)
        await browser.close()
    if any(s.get("thread") != "katie" for s in sends):
        fails.append(f"a Katie send reached a non-katie thread: {sends}")
    if len(sends) != 2:
        fails.append(f"backend saw {len(sends)} sends (want 2)")
    return fails


async def vlb_open_menu(page) -> None:
    btn = page.locator("#profileBtn")
    if await btn.is_visible():
        await btn.click()
        await page.wait_for_timeout(400)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(vlb.APP_DIR / "screenshots" / "household"))
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    threads: dict[str, list[dict]] = {"": [
        {"from": "jason", "at": "2026-12-21T00:00:00+00:00", "text": "JASON PRIVATE note"}]}
    sends: list[dict] = []
    ports = {"status": vlb.free_port(), "llama": vlb.free_port()}
    assert vlb.serve(fake_threaded_status_site(threads, sends), ports["status"])
    assert vlb.serve(vlb.fake_llama(), ports["llama"])
    with tempfile.TemporaryDirectory() as td:
        root, bindir = Path(td) / "statussite", Path(td) / "bin"
        root.mkdir(), bindir.mkdir()
        proc, base = vlb.start_console(root, "statussite", ports, bindir)
        try:
            r = subprocess.run([sys.executable, str(Path(__file__).with_name("add_principal.py")), "katie",
                                "--auth", str(root / "home/.config/alice-console/auth.json")],
                               capture_output=True, text=True, check=True, timeout=60)
            initial = re.search(r"^password\s*:\s*(\S+)", r.stdout, re.M).group(1)
            fails = asyncio.run(run(base, out, threads, sends, initial))
        finally:
            proc.terminate()
            proc.wait(10)
    for f in fails:
        print("FAIL", f)
    print(f"{'OK' if not fails else 'FAILED'}: screenshots in {out}; threads={json.dumps({k: len(v) for k, v in threads.items()})}")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
