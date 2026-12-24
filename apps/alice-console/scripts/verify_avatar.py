#!/usr/bin/env python3
"""Playwright pass: profile picture, LOCAL fakes only (no live Alice/LLM).

At 1440x900 and 390x844 (phone, touch): log in → the top-bar avatar is
the letter → Profile & sign-in → pick a fixture → the crop dialog opens
(fits the viewport, Save reachable) → Cancel saves nothing → pick again →
zoom (wheel on desktop, two-finger pinch on phone) + drag to the green
top-left corner → Save → the top-bar avatar (and the menu header) show
the image and the stored 256 px webp is green (the crop was honoured) →
a HEIC fixture (when pillow-heif is installed) previews in Chromium →
Remove → the letter is back. Full-page screenshots of each step; no CSP
violations / page errors.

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


def _fixture_image():
    from PIL import Image, ImageDraw

    # blue field, yellow disc in the middle, green block top-left
    im = Image.new("RGB", (800, 600), (30, 140, 220))
    d = ImageDraw.Draw(im)
    d.ellipse((280, 180, 520, 420), fill=(250, 200, 40))
    d.rectangle((0, 0, 230, 230), fill=(20, 200, 60))
    return im


def fixture_png(path: Path) -> Path:
    buf = io.BytesIO()
    _fixture_image().save(buf, format="PNG")
    path.write_bytes(buf.getvalue())
    return path


def fixture_heic(path: Path) -> Path | None:
    try:
        import pillow_heif
    except Exception:
        return None
    buf = io.BytesIO()
    pillow_heif.from_pillow(_fixture_image()).save(buf, quality=85)
    path.write_bytes(buf.getvalue())
    return path


async def crop_ready(page) -> bool:
    try:
        await page.wait_for_function(
            """() => { const i = document.querySelector('#avatarCropImg');
                 return !document.querySelector('#avatarCropModal').hidden && !i.hidden && i.naturalWidth > 0 &&
                        !document.querySelector('#avatarCropSave').disabled; }""", timeout=15000)
        return True
    except Exception:
        return False


async def dialog_fits(page, name: str, vp: dict) -> list[str]:
    r = await page.evaluate("""() => { const c = document.querySelector('.avatar-crop-card').getBoundingClientRect();
        const s = document.querySelector('#avatarCropSave').getBoundingClientRect();
        const st = document.querySelector('#avatarCropStage').getBoundingClientRect();
        return {c: [c.left, c.top, c.right, c.bottom], s: [s.left, s.top, s.right, s.bottom], st: [st.width, st.height],
                sw: document.documentElement.scrollWidth}; }""")
    fails = []
    lft, t, rgt, b = r["c"]
    if lft < 0 or t < 0 or rgt > vp["width"] + 0.5 or b > vp["height"] + 0.5:
        fails.append(f"{name}: crop card overflows the viewport {r['c']}")
    if r["s"][3] > vp["height"] or r["s"][2] > vp["width"]:
        fails.append(f"{name}: Save button off-screen {r['s']}")
    if abs(r["st"][0] - r["st"][1]) > 1 or r["st"][0] < 200:
        fails.append(f"{name}: crop stage not a usable square {r['st']}")
    if r["sw"] > vp["width"] + 1:
        fails.append(f"{name}: page scrolls sideways ({r['sw']}px)")
    return fails


async def touch_drag(page, x0, y0, x1, y1, steps=12) -> None:
    cdp = await page.context.new_cdp_session(page)
    await cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": x0, "y": y0, "id": 1}]})
    for i in range(1, steps + 1):
        f = i / steps
        await cdp.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": [{"x": x0 + (x1 - x0) * f, "y": y0 + (y1 - y0) * f, "id": 1}]})
    await cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
    await page.wait_for_timeout(100)


async def touch_pinch(page, cx, cy, r0, r1, steps=12) -> None:
    """Two fingers on a horizontal line through (cx, cy), spreading r0 → r1."""
    cdp = await page.context.new_cdp_session(page)
    def pts(r):
        return [{"x": cx - r, "y": cy, "id": 1}, {"x": cx + r, "y": cy, "id": 2}]
    await cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": pts(r0)})
    for i in range(1, steps + 1):
        await cdp.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": pts(r0 + (r1 - r0) * i / steps)})
    await cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
    await page.wait_for_timeout(100)


async def check_green(page, base: str, name: str) -> list[str]:
    """The stored avatar should be the green top-left block, not the centre."""
    from PIL import Image

    r = await page.request.get(f"{base}/api/account/avatar")
    if r.status != 200:
        return [f"{name}: GET avatar {r.status}"]
    im = Image.open(io.BytesIO(await r.body())).convert("RGB")
    if im.size != (256, 256):
        return [f"{name}: stored avatar is {im.size}"]
    bad = []
    for xy in ((8, 8), (248, 8), (8, 248), (248, 248), (128, 128)):
        px = im.getpixel(xy)
        if not (px[1] > 150 and px[0] < 90 and px[2] < 120):
            bad.append(f"{xy}={px}")
    if bad:
        return [f"{name}: crop not honoured — expected all green, got {bad}"]
    return []


async def img_shown(page, sel: str) -> bool:
    return await page.evaluate(
        """(sel) => { const i = document.querySelector(sel);
             return !!i && !i.hidden && i.complete && i.naturalWidth === 256 &&
                    i.getBoundingClientRect().width > 0; }""", sel)


async def letter_shown(page, sel: str) -> bool:
    return await page.evaluate(
        """(sel) => { const s = document.querySelector(sel);
             return !!s && !s.hidden && s.textContent.trim() === 'J' && s.getBoundingClientRect().width > 0; }""", sel)


async def run_viewport(browser, base: str, name: str, vp: dict, fixture: Path, heic: Path | None, out: Path) -> list[str]:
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
    phone = name == "phone"

    # -- Cancel saves nothing
    await page.locator("#avatarFile").set_input_files(str(fixture))
    if not await crop_ready(page):
        fails.append(f"{name}: crop dialog didn't show the preview: {await page.locator('#avatarCropMsg').text_content()} / {await page.locator('#avatarMsg').text_content()}")
    fails += await dialog_fits(page, name, vp)
    await page.screenshot(path=str(out / f"{name}-2a-crop-dialog.png"), full_page=True)
    await page.click("#avatarCropCancel")
    await page.wait_for_timeout(200)
    if not await page.locator("#avatarCropModal").is_hidden():
        fails.append(f"{name}: Cancel didn't close the crop dialog")
    me = await (await page.request.get(f"{base}/api/me")).json()
    if me.get("avatar_version"):
        fails.append(f"{name}: Cancel saved a picture")
    if not await letter_shown(page, "#avatarInitial"):
        fails.append(f"{name}: letter gone after Cancel")

    # -- zoom + drag to the green top-left corner → Save
    await page.locator("#avatarFile").set_input_files(str(fixture))
    if not await crop_ready(page):
        fails.append(f"{name}: crop dialog (2nd pick) didn't load")
    box = await page.locator("#avatarCropStage").bounding_box()
    cx, cy = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    # drag start/end stay inside the stage (touches off-screen get dropped)
    x0, y0 = box["x"] + 10, box["y"] + 10
    x1, y1 = box["x"] + box["width"] - 10, box["y"] + box["height"] - 10
    if phone:
        await touch_pinch(page, cx, cy, 30, 130)
        for _ in range(5):
            await touch_drag(page, x0, y0, x1, y1)
    else:
        await page.mouse.move(cx, cy)
        for _ in range(8):
            await page.mouse.wheel(0, -120)
            await page.wait_for_timeout(30)
        for _ in range(5):
            await page.mouse.move(x0, y0)
            await page.mouse.down()
            await page.mouse.move(x1, y1, steps=12)
            await page.mouse.up()
    z = float(await page.locator("#avatarCropZoom").input_value())
    if z < 2.8:  # the 230 px green block covers the view once it's < 230 of 600 px
        fails.append(f"{name}: zoom gesture didn't zoom (z={z:.2f})")
    await page.screenshot(path=str(out / f"{name}-2b-cropped.png"), full_page=True)
    await page.click("#avatarCropSave")
    try:
        await page.locator("#avatarMsg", has_text="updated").wait_for(timeout=10000)
        await page.wait_for_function("() => document.querySelector('#avatarImg').complete && document.querySelector('#avatarImg').naturalWidth > 0", timeout=5000)
    except Exception:
        fails.append(f"{name}: save failed: {await page.locator('#avatarCropMsg').text_content()} / {await page.locator('#avatarMsg').text_content()}")
    if not await page.locator("#avatarCropModal").is_hidden():
        fails.append(f"{name}: crop dialog still open after Save")
    fails += await check_green(page, base, name)
    for sel in ("#avatarImg", "#avatarImgXl"):
        if not await img_shown(page, sel):
            fails.append(f"{name}: {sel} not showing the uploaded image")
    if await letter_shown(page, "#avatarInitial"):
        fails.append(f"{name}: letter still visible over the picture")
    if not await page.locator("#avatarRemoveBtn").is_visible():
        fails.append(f"{name}: Remove button hidden after upload")
    await page.screenshot(path=str(out / f"{name}-2-uploaded.png"), full_page=True)
    if heic:
        await page.locator("#avatarFile").set_input_files(str(heic))
        if not await crop_ready(page):
            fails.append(f"{name}: HEIC preview didn't render in the crop dialog: {await page.locator('#avatarCropMsg').text_content()} / {await page.locator('#avatarMsg').text_content()}")
        await page.screenshot(path=str(out / f"{name}-2c-heic-crop.png"), full_page=True)
        await page.keyboard.press("Escape")
        await page.wait_for_timeout(200)
        if not await page.locator("#avatarCropModal").is_hidden():
            fails.append(f"{name}: Escape didn't close the crop dialog")
    # top-bar close-up
    await page.locator("#profileBtn").screenshot(path=str(out / f"{name}-2b-avatar-closeup.png"))

    # survives a reload (served behind the session, versioned URL)
    await page.reload()
    await page.wait_for_selector("#profileBtn", timeout=10000)
    try:
        await page.wait_for_function("() => document.querySelector('#avatarImg').complete && document.querySelector('#avatarImg').naturalWidth > 0", timeout=5000)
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


async def run(base: str, fixture: Path, heic: Path | None, out: Path) -> list[str]:
    from playwright.async_api import async_playwright

    fails: list[str] = []
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        for name, vp in VIEWPORTS.items():
            fails += await run_viewport(browser, base, name, vp, fixture, heic, out)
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
        heic = fixture_heic(Path(td) / "IMG_0001.HEIC")
        if heic is None:
            print("note: pillow-heif not installed here — HEIC browser step skipped")
        proc, base = vlb.start_console(root, "statussite", ports, bindir)
        try:
            fails = asyncio.run(run(base, fixture, heic, out))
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
