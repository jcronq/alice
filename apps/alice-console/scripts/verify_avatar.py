#!/usr/bin/env python3
"""Playwright pass: profile picture, LOCAL fakes only (no live Alice/LLM).

At 1440x900 and 390x844 (phone): log in → the top-bar avatar is the
letter → Profile & sign-in → upload a fixture PNG → the top-bar avatar
(and the menu header) show the image → Remove → the letter is back.
Full-page screenshots of each step; no CSP violations / page errors.

  python3 scripts/verify_avatar.py --out /tmp/avatar-shots

Exit 0 = all checks passed. Needs playwright (+ chromium), Pillow.
"""
from __future__ import annotations

import argparse
import asyncio
import io
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify_local_backends as vlb  # noqa: E402
from _nav import open_tab  # noqa: E402

VIEWPORTS = {"desktop": {"width": 1440, "height": 900}, "phone": vlb.PHONE}


def fixture_png(path: Path) -> Path:
    from PIL import Image, ImageDraw

    im = Image.new("RGB", (640, 480), (30, 140, 220))
    d = ImageDraw.Draw(im)
    d.ellipse((200, 120, 440, 360), fill=(250, 200, 40))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    path.write_bytes(buf.getvalue())
    return path


async def img_shown(page, sel: str) -> bool:
    return await page.evaluate(
        """(sel) => { const i = document.querySelector(sel);
             return !!i && !i.hidden && i.complete && i.naturalWidth === 256 &&
                    i.getBoundingClientRect().width > 0; }""", sel)


async def letter_shown(page, sel: str) -> bool:
    return await page.evaluate(
        """(sel) => { const s = document.querySelector(sel);
             return !!s && !s.hidden && s.textContent.trim() === 'J' && s.getBoundingClientRect().width > 0; }""", sel)


async def run_viewport(browser, base: str, name: str, vp: dict, fixture: Path, out: Path) -> list[str]:
    fails: list[str] = []
    ctx = await browser.new_context(viewport=vp, is_mobile=name == "phone", has_touch=name == "phone")
    page = await ctx.new_page()
    problems: list[str] = []
    page.on("pageerror", lambda e: problems.append(f"pageerror: {e}"))
    page.on("console", lambda m: problems.append(m.text) if "Content Security Policy" in m.text else None)

    await page.goto(f"{base}/login")
    await page.fill("#username", "jason")
    await page.fill("#password", vlb.PASSWORD)
    await page.click('.login-form button[type="submit"]')
    await page.wait_for_selector("#profileBtn", timeout=10000)
    await page.wait_for_timeout(500)
    if not await letter_shown(page, "#avatarInitial"):
        fails.append(f"{name}: top-bar avatar not the letter before upload")
    await page.screenshot(path=str(out / f"{name}-1-letter.png"), full_page=True)

    await open_tab(page, "account")
    await page.locator("#avatarFile").set_input_files(str(fixture))
    try:
        await page.locator("#avatarMsg", has_text="updated").wait_for(timeout=10000)
        await page.wait_for_function("document.querySelector('#avatarImg').complete && document.querySelector('#avatarImg').naturalWidth > 0", timeout=5000)
    except Exception:
        fails.append(f"{name}: upload failed: {await page.locator('#avatarMsg').text_content()}")
    for sel in ("#avatarImg", "#avatarImgXl"):
        if not await img_shown(page, sel):
            fails.append(f"{name}: {sel} not showing the uploaded image")
    if await letter_shown(page, "#avatarInitial"):
        fails.append(f"{name}: letter still visible over the picture")
    if not await page.locator("#avatarRemoveBtn").is_visible():
        fails.append(f"{name}: Remove button hidden after upload")
    await page.screenshot(path=str(out / f"{name}-2-uploaded.png"), full_page=True)
    # top-bar close-up
    await page.locator("#profileBtn").screenshot(path=str(out / f"{name}-2b-avatar-closeup.png"))

    # survives a reload (served behind the session, versioned URL)
    await page.reload()
    await page.wait_for_selector("#profileBtn", timeout=10000)
    try:
        await page.wait_for_function("document.querySelector('#avatarImg').complete && document.querySelector('#avatarImg').naturalWidth > 0", timeout=5000)
    except Exception:
        pass
    if not await img_shown(page, "#avatarImg"):
        fails.append(f"{name}: picture gone after reload")
    await page.click("#profileBtn")
    await page.wait_for_timeout(200)
    if not await img_shown(page, "#avatarImgLg"):
        fails.append(f"{name}: menu header not showing the picture")
    await page.screenshot(path=str(out / f"{name}-3-menu-with-picture.png"), full_page=True)
    await page.keyboard.press("Escape")
    await page.mouse.click(5, vp["height"] // 2)

    await open_tab(page, "account")
    await page.click("#avatarRemoveBtn")
    try:
        await page.locator("#avatarMsg", has_text="removed").wait_for(timeout=10000)
    except Exception:
        fails.append(f"{name}: remove failed")
    if not await letter_shown(page, "#avatarInitial"):
        fails.append(f"{name}: letter did not come back after remove")
    if await img_shown(page, "#avatarImg"):
        fails.append(f"{name}: picture still visible after remove")
    if await page.locator("#avatarRemoveBtn").is_visible():
        fails.append(f"{name}: Remove button still visible after remove")
    await page.screenshot(path=str(out / f"{name}-4-removed.png"), full_page=True)
    await page.reload()
    await page.wait_for_selector("#profileBtn", timeout=10000)
    await page.wait_for_timeout(500)
    if not await letter_shown(page, "#avatarInitial"):
        fails.append(f"{name}: letter missing after reload post-remove")

    if problems:
        fails.append(f"{name}: CSP / page errors: {problems[:3]}")
    await ctx.close()
    return fails


async def run(base: str, fixture: Path, out: Path) -> list[str]:
    from playwright.async_api import async_playwright

    fails: list[str] = []
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        for name, vp in VIEWPORTS.items():
            fails += await run_viewport(browser, base, name, vp, fixture, out)
        await browser.close()
    return fails


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(vlb.APP_DIR / "screenshots/avatar"))
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    ports = {"status": vlb.free_port(), "llama": vlb.free_port()}
    assert vlb.serve(vlb.fake_status_site([], []), ports["status"])
    assert vlb.serve(vlb.fake_llama(), ports["llama"])
    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "statussite"
        root.mkdir()
        bindir = Path(td) / "bin"
        bindir.mkdir()
        fixture = fixture_png(Path(td) / "me.png")
        proc, base = vlb.start_console(root, "statussite", ports, bindir)
        try:
            fails = asyncio.run(run(base, fixture, out))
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
