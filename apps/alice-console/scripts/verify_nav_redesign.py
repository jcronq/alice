#!/usr/bin/env python3
"""Nav-redesign prototype: run the console LOCALLY on fakes and screenshot it.

All loopback, all fake (no live Alice / status site / LLM):
  * fake status-site: chat rows + SSE + ``pages.json`` + ``<slug>.md``
  * ``ALICE_MIND`` = temp dir holding a COPY of the SM v2 task store's
    ``task.yaml`` files and the vault person note (read-only source).

Screens (desktop 1440x900 and iPhone 390x844):
  top bar on Chat · Tasks · Activity · avatar/System menu open · a page ·
  "What Alice knows about you" · phone Pages sheet.
Also checks Tasks ∩ Activity = ∅ (by task id) and no horizontal overflow on phone.

  python3 apps/alice-console/scripts/verify_nav_redesign.py --out /tmp/nav-shots
"""
from __future__ import annotations

import argparse
import asyncio
import shutil
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from verify_local_backends import fake_status_site, free_port, serve, start_console, fake_llama  # noqa: E402
from verify_chat_stream import PASSWORD, chat  # noqa: E402

REAL_MIND = Path.home() / "alice-mind"
PAGES = [
    {"slug": "index", "title": "Overview"},
    {"slug": "bugs", "title": "Bugs"},
    {"slug": "resources", "title": "Resources"},
    {"slug": "modern-mud-swarm", "title": "MUD swarm"},
    {"slug": "engine", "title": "Engine updates"},
    {"slug": "wave-a", "title": "Howl Wave A"},
    {"slug": "signal-commands", "title": "Signal commands"},
    {"slug": "design-620-sonnet-dispatch", "title": "#620 design", "hidden": True},
]


def seed_mind(root: Path) -> None:
    mind = root / "mind"
    src = REAL_MIND / "inner/tasks"
    for f in src.glob("task-*/task.yaml"):
        dst = mind / "inner/tasks" / f.parent.name / "task.yaml"
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(f, dst)
    person = mind / "cortex-memory/people/jason.md"
    person.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(REAL_MIND / "cortex-memory/people/jason.md", person)


def status_app() -> FastAPI:
    now = datetime.now(timezone.utc)
    rows = [
        {"from": "jason", "at": (now - timedelta(minutes=9)).isoformat(),
         "text": "chat, config, services, inference, models — all of these should be under something else."},
        {"from": "alice", "at": (now - timedelta(minutes=8)).isoformat(),
         "text": "On it. Mocking a top bar of Chat · Tasks · Activity · pages, with the machinery behind your avatar."},
    ]
    app = fake_status_site(rows, [])
    status_dir = REAL_MIND / "inner/status"

    @app.get("/api/oauth/usage")  # fake Anthropic usage endpoint
    async def usage(req: Request):
        if req.headers.get("authorization") != "Bearer fake-oauth-token" \
                or req.headers.get("anthropic-beta") != "oauth-2025-04-20":
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return {"five_hour": None,
                "seven_day": {"utilization": 1.0, "resets_at": "2026-12-28T01:00:00+00:00"}}

    @app.get("/pages.json")
    async def pages():
        return JSONResponse(PAGES)

    @app.get("/{slug}.md")
    async def page(slug: str):
        f = status_dir / f"{slug}.md"
        if f.is_file():
            return PlainTextResponse(f.read_text())
        title = next((p["title"] for p in PAGES if p["slug"] == slug), slug)
        return PlainTextResponse(f"# {title}\n\n*Placeholder page — published by Alice.*\n")

    return app


async def login(page, base: str) -> None:
    """Like verify_chat_stream.login, but waits on the header (the old
    ``.tabs`` row is hidden on phones — the bottom bar replaces it)."""
    await page.goto(f"{base}/login")
    await page.fill("#username", "jason")
    await page.fill("#password", PASSWORD)
    await page.click('.login-form button[type="submit"]')
    await page.wait_for_selector("#profileBtn", timeout=15000)
    await chat(page).locator("textarea").wait_for(timeout=10000)


async def shoot(base: str, out: Path) -> list[str]:
    from playwright.async_api import async_playwright

    fails: list[str] = []
    shots: list[Path] = []
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=["--no-sandbox"])
        for tag, w, h, mobile in (("desktop", 1440, 900, False), ("iphone", 390, 844, True)):
            ctx = await browser.new_context(viewport={"width": w, "height": h}, is_mobile=mobile,
                                            has_touch=mobile, device_scale_factor=2 if mobile else 1)
            page = await ctx.new_page()
            await login(page, base)
            await page.wait_for_timeout(1200)

            async def snap(name: str, full: bool = False):
                path = out / f"{tag}-{name}.png"
                await page.screenshot(path=str(path), full_page=full)
                shots.append(path)
                print("screenshot", path)

            await snap("1-chat")
            nav = (lambda k: f'#bottomBar [data-tab="{k}"]') if mobile else (lambda k: f'#tabs [data-tab="{k}"]')
            await page.click(nav("tasks")); await page.wait_for_timeout(600)
            await snap("2-tasks")
            await page.click(nav("activity")); await page.wait_for_timeout(600)
            await snap("3-activity")
            await page.click("#profileBtn"); await page.wait_for_timeout(300)
            await snap("4-system-menu")
            await page.click('#profileMenu [data-tab="about"]'); await page.wait_for_timeout(600)
            await page.click("#aboutEditBtn"); await page.wait_for_timeout(200)
            await snap("5-about-you")
            if mobile:
                await page.click("#pagesSheetBtn"); await page.wait_for_timeout(300)
                await snap("6-pages-sheet")
                await page.click('#pagesSheetList [data-slug="bugs"]')
            else:
                await page.click("#pagesMoreBtn"); await page.wait_for_timeout(300)
                await snap("6-pages-more")
                await page.click('#pageTabs [data-slug="bugs"]')
            await page.wait_for_timeout(700)
            await snap("7-page-bugs")

            # Tasks ∩ Activity must be empty.
            ids = await page.evaluate("""async () => {
              const t = await (await fetch('/api/nav/tasks')).json();
              const a = await (await fetch('/api/nav/activity')).json();
              return {t: [...t.waiting, ...t.todos].map(x => x.id), a: [...a.running, ...a.stalled, ...a.blocked].map(x => x.id)};
            }""")
            html = await page.content()
            if "fake-oauth-token" in html or "fake-oauth-token" in await page.evaluate(
                    "fetch('/api/nav/usage').then(r => r.text())"):
                fails.append("OAuth token reached the browser")
            overlap = set(ids["t"]) & set(ids["a"])
            if overlap:
                fails.append(f"Tasks/Activity overlap: {sorted(overlap)}")
            if mobile:
                sw = await page.evaluate("document.documentElement.scrollWidth")
                if sw > w + 1:
                    fails.append(f"{tag}: horizontal overflow scrollWidth={sw}")
            await ctx.close()
        await browser.close()
    print("tasks/activity ids:", len(ids["t"]), "/", len(ids["a"]))
    return fails


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/nav-shots")
    args = ap.parse_args()
    out = Path(args.out); out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        bindir = root / "bin"; bindir.mkdir()
        ports = {"status": free_port(), "llama": free_port()}
        assert serve(status_app(), ports["status"])
        assert serve(fake_llama(), ports["llama"])
        proc, base = start_console(root, "statussite", ports, bindir, extra_env={
            "ALICE_CONSOLE_USAGE_URL": f"http://127.0.0.1:{ports['status']}/api/oauth/usage"})
        seed_mind(root)  # after make_home (start_console) created mind/
        creds = root / "home/.claude/.credentials.json"  # fake HOME, fake token
        creds.parent.mkdir(parents=True, exist_ok=True)
        creds.write_text('{"claudeAiOauth": {"accessToken": "fake-oauth-token"}}')
        try:
            fails = asyncio.run(shoot(base, out))
        finally:
            proc.terminate()
            log = (root / "console.log").read_text()
    for f in fails:
        print("FAIL", f)
    if fails:
        print(log[-2000:])
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
