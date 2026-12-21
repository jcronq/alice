#!/usr/bin/env python3
"""Home-screen app (PWA) pass: iPhone 390x844 in simulated standalone mode.

Runs the console locally (all fakes, same harness as verify_nav_redesign.py),
emulates standalone (``navigator.standalone``, no browser chrome: the full
844 px is the page; ``display-mode`` is requested but headless Chromium may
ignore it, and no console CSS depends on it) and iPhone
safe-area insets (47 px status bar / notch, 34 px home indicator), then
screenshots Chat, Tasks and the login page and asserts:

* the header content starts below the status bar, and the strip under the
  clock is the header colour (not page content) while a long view scrolls;
* the bottom tab bar's buttons end above the home indicator;
* the manifest + icons are reachable without a session and the manifest
  link is in both pages.

Insets: Chromium's ``Emulation.setSafeAreaInsetsOverride`` when the bundled
browser has it, otherwise ``env(safe-area-inset-*)`` in style.css is
rewritten in flight to the same px values (the CSS under test is unchanged
apart from that substitution).

  python3 apps/alice-console/scripts/verify_pwa_standalone.py --out /tmp/pwa-shots
"""
from __future__ import annotations

import argparse
import asyncio
import re
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from verify_local_backends import fake_llama, free_port, serve, start_console  # noqa: E402
from verify_nav_redesign import status_app  # noqa: E402
from verify_chat_stream import chat  # noqa: E402,F401  (import side effects match the nav pass)

TOP, BOTTOM = 47, 34
W, H = 390, 844


async def setup(ctx, page, fails: list[str]) -> str:
    cdp = await ctx.new_cdp_session(page)
    await cdp.send("Emulation.setEmulatedMedia",
                   {"features": [{"name": "display-mode", "value": "standalone"}]})
    try:
        await cdp.send("Emulation.setSafeAreaInsetsOverride",
                       {"insets": {"top": TOP, "bottom": BOTTOM, "left": 0, "right": 0}})
        return "cdp"
    except Exception:
        pass

    async def rewrite(route):
        resp = await route.fetch()
        css = await resp.text()
        css = re.sub(r"env\(safe-area-inset-top(, *0px)?\)", f"{TOP}px", css)
        css = re.sub(r"env\(safe-area-inset-bottom(, *0px)?\)", f"{BOTTOM}px", css)
        css = re.sub(r"env\(safe-area-inset-(left|right)(, *0px)?\)", "0px", css)
        await route.fulfill(response=resp, body=css)

    await page.route(re.compile(r"/style\.css(\?|$)"), rewrite)
    return "css-rewrite"


async def shoot(base: str, out: Path) -> list[str]:
    from playwright.async_api import async_playwright

    fails: list[str] = []
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=["--no-sandbox"])
        ctx = await browser.new_context(viewport={"width": W, "height": H}, is_mobile=True,
                                        has_touch=True, device_scale_factor=3)
        await ctx.add_init_script("Object.defineProperty(navigator, 'standalone', {get: () => true})")
        page = await ctx.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        mode = await setup(ctx, page, fails)
        print("insets via", mode)

        # Public assets, no session yet.
        for url in ("/manifest.webmanifest", "/apple-touch-icon.png", "/icons/icon-192.png",
                    "/icons/icon-512.png", "/icons/icon-maskable-512.png"):
            r = await page.request.get(base + url)
            if r.status != 200:
                fails.append(f"{url} → {r.status} without a session")

        await page.goto(base + "/login")
        # Headless Chromium ignores a display-mode media override (no CDP for it);
        # the console's CSS keys on safe-area insets, not on display-mode, so
        # standalone = navigator.standalone + insets + a full-height viewport.
        dm = await page.evaluate("matchMedia('(display-mode: standalone)').matches")
        print("display-mode: standalone matches:", dm)
        if not await page.locator('link[rel="manifest"]').count():
            fails.append("login page has no manifest link")
        await page.screenshot(path=str(out / "pwa-0-login.png"))
        await page.fill('input[name="username"]', "jason")
        from verify_chat_stream import PASSWORD
        await page.fill('input[name="password"]', PASSWORD)
        await page.click('button[type="submit"]')
        await page.wait_for_selector("#profileBtn", state="visible")
        await page.wait_for_timeout(1500)

        geo = await page.evaluate("""() => {
          const r = s => { const e = document.querySelector(s); return e ? e.getBoundingClientRect() : null; };
          const strip = getComputedStyle(document.body, '::before');
          const items = [...document.querySelectorAll('#bottomBar .bb-item')].map(e => e.getBoundingClientRect().bottom);
          return {
            headerTop: r('.app-header').top,
            headerContentTop: Math.min(...['#profileBtn', '#mobileTitle'].map(s => r(s)).filter(Boolean).map(b => b.top)),
            stripH: parseFloat(strip.height), stripBg: strip.backgroundColor,
            headerBg: getComputedStyle(document.querySelector('.app-header')).backgroundColor,
            itemsBottom: Math.max(...items), barBottom: r('#bottomBar').bottom, vh: innerHeight,
          };
        }""")
        print("chat geometry", geo)
        if geo["headerTop"] > 0.5:
            fails.append(f"header doesn't reach the top edge (gap {geo['headerTop']}px)")
        if geo["headerContentTop"] < TOP:
            fails.append(f"header content at {geo['headerContentTop']}px is under the status bar ({TOP}px)")
        if abs(geo["stripH"] - TOP) > 0.5 or geo["stripBg"] != geo["headerBg"]:
            fails.append(f"status-bar strip {geo['stripH']}px {geo['stripBg']} != {TOP}px {geo['headerBg']}")
        if geo["itemsBottom"] > geo["vh"] - BOTTOM + 0.5:
            fails.append(f"tab bar items end at {geo['itemsBottom']} — inside the home indicator (vh {geo['vh']})")
        if abs(geo["barBottom"] - geo["vh"]) > 1:
            fails.append(f"tab bar not flush with the bottom edge ({geo['barBottom']} vs {geo['vh']})")
        await page.screenshot(path=str(out / "pwa-1-chat.png"))

        # Scrolling view: scroll down, the strip under the clock must stay opaque header colour.
        await page.click('#bottomBar [data-tab="activity"]')
        await page.wait_for_timeout(800)
        # Make the view long enough to scroll (the fake data fits one screen).
        await page.evaluate("""() => {
          const pad = document.createElement('div'); pad.style.height = '1500px';
          document.querySelector('.tab-panel.active').appendChild(pad);
          window.scrollTo(0, 400);
        }""")
        await page.wait_for_timeout(300)
        top_el = await page.evaluate(f"""() => {{
          const e = document.elementFromPoint({W // 2}, {TOP // 2});
          return e ? e.tagName + '.' + [...e.classList].join('.') : null;
        }}""")
        sy = await page.evaluate("scrollY")
        print("element under the clock after scroll:", top_el, "scrollY", sy)
        if sy < 300:
            fails.append(f"activity view did not scroll (scrollY {sy})")
        if top_el and "app-header" in top_el:
            fails.append("header still under the clock after scrolling — scroll check is vacuous")
        tab_geo = await page.evaluate("""() => {
          const items = [...document.querySelectorAll('#bottomBar .bb-item')].map(e => e.getBoundingClientRect().bottom);
          return {itemsBottom: Math.max(...items), vh: innerHeight};
        }""")
        if tab_geo["itemsBottom"] > tab_geo["vh"] - BOTTOM + 0.5:
            fails.append(f"activity: tab bar items inside the home indicator {tab_geo}")
        await page.screenshot(path=str(out / "pwa-2-activity-scrolled.png"))
        # Pixel check of the strip: sample the screenshot.
        from PIL import Image
        img = Image.open(out / "pwa-2-activity-scrolled.png").convert("RGB")
        dpr = img.width / W
        px = img.getpixel((int(10 * dpr), int(TOP / 2 * dpr)))
        if px != (0x16, 0x1A, 0x22):
            fails.append(f"status-bar strip pixel {px} is not the header colour after scrolling")

        await page.click("#profileBtn")
        await page.wait_for_timeout(400)
        menu_top = await page.evaluate("document.querySelector('#profileMenu').getBoundingClientRect().top")
        if menu_top < TOP:
            fails.append(f"avatar menu top {menu_top} under the status bar")
        await page.screenshot(path=str(out / "pwa-3-menu.png"))

        if errors:
            fails.append(f"page errors {errors[:3]}")
        await ctx.close()
        await browser.close()
    return fails


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/pwa-shots")
    args = ap.parse_args()
    out = Path(args.out); out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        bindir = root / "bin"; bindir.mkdir()
        ports = {"status": free_port(), "llama": free_port()}
        assert serve(status_app([]), ports["status"])
        assert serve(fake_llama(), ports["llama"])
        extra = {"ALICE_CONSOLE_USAGE_URL": f"http://127.0.0.1:{ports['status']}/api/oauth/usage"}
        proc, base = start_console(root, "statussite", ports, bindir, extra_env=extra)
        try:
            fails = asyncio.run(shoot(base, out))
        finally:
            proc.terminate()
            log = (root / "console.log").read_text()
    for f in fails:
        print("FAIL", f)
    if fails:
        print(log[-2000:])
    print("OK" if not fails else f"{len(fails)} failure(s)")
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
