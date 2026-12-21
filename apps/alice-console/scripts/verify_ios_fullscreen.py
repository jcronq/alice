#!/usr/bin/env python3
"""iPhone home-screen app fills the whole screen (Chat tab, fitted layout).

iOS 26 standalone (black-translucent + viewport-fit=cover) reports
``innerHeight`` / ``visualViewport.height`` short by the status-bar height
while the app actually owns the whole screen. <alice-chat fit-viewport>
pinned the page to innerHeight, so a band of bare (black) window showed under
the tab bar. Headless Chromium has no such quirk, so this pass reproduces it:
in "standalone" (``navigator.standalone`` true) ``innerHeight`` and
``visualViewport.height`` report ``QUIRK`` px less than the real viewport.

Per phone size (390x844, 430x932; iPhone UA, insets 47/34 via
``Emulation.setSafeAreaInsetsOverride`` or a style.css rewrite):

* tab bar bottom == screen height (no band), its bottom padding == the
  home-indicator inset (once), buttons end above the indicator;
* composer sits on the tab bar (≤ 2 px), chat log fills header → composer;
* <alice-chat>'s own header is hidden on phones, avatar menu has
  "Clear chat view" and it clears the log;
* no horizontal overflow;
* simulated keyboard (visual viewport −300 px, chat textarea focused):
  composer bottom within the visual viewport, tab bar hidden;
* 1440x900 desktop: chat header visible, no bottom bar, no Clear item.

  python3 apps/alice-console/scripts/verify_ios_fullscreen.py --out /tmp/ios-fs
"""
from __future__ import annotations

import argparse
import asyncio
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from verify_local_backends import PASSWORD, fake_llama, free_port, serve, start_console  # noqa: E402
from verify_nav_redesign import status_app  # noqa: E402
from verify_pwa_standalone import setup  # noqa: E402

TOP, BOTTOM, KB = 47, 34, 300
QUIRK = TOP
IPHONE_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 "
             "(KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1")

# iOS standalone quirk + a keyboard knob (window.__kb px off the visual viewport).
QUIRK_JS = """
(() => {
  Object.defineProperty(navigator, 'standalone', {get: () => true});
  window.__kb = 0;
  const d = Object.getOwnPropertyDescriptor(window, 'innerHeight');
  Object.defineProperty(window, 'innerHeight', {configurable: true,
    get() { return d.get.call(window) - %d; }});
  const vd = Object.getOwnPropertyDescriptor(VisualViewport.prototype, 'height');
  Object.defineProperty(VisualViewport.prototype, 'height', {configurable: true,
    get() { return vd.get.call(this) - %d - window.__kb; }});
})();
""" % (QUIRK, QUIRK)

GEO = """() => {
  const r = s => { const e = document.querySelector(s); return e ? e.getBoundingClientRect() : null; };
  const ac = document.querySelector('alice-chat').shadowRoot;
  const rr = s => { const e = ac.querySelector(s); return e ? e.getBoundingClientRect() : null; };
  const bar = document.querySelector('#bottomBar');
  const items = [...bar.querySelectorAll('.bb-item')].map(e => e.getBoundingClientRect().bottom);
  const se = document.scrollingElement;
  return {
    H: document.documentElement.clientHeight, W: document.documentElement.clientWidth,
    vvH: visualViewport.height, kb: document.documentElement.classList.contains('ac-keyboard-open'),
    gapVar: getComputedStyle(document.documentElement).getPropertyValue('--pwa-gap'),
    hOverflow: Math.max(se.scrollWidth, document.body.scrollWidth) - se.clientWidth,
    body: r('body'), header: r('.app-header'),
    bar: getComputedStyle(bar).display === 'none' ? null : r('#bottomBar'),
    barPadBottom: parseFloat(getComputedStyle(bar).paddingBottom),
    itemsBottom: Math.max(...items),
    chatHeader: rr('.chat-header'), log: rr('.chat-log'), composer: rr('.chat-composer'),
    msgs: ac.querySelectorAll('.chat-log .msg, .chat-log [data-msg-id], .chat-log .bubble').length,
  };
}"""


async def phone(browser, base: str, out: Path, w: int, h: int, tag: str, fails: list[str]):
    ctx = await browser.new_context(viewport={"width": w, "height": h}, screen={"width": w, "height": h},
                                    is_mobile=True, has_touch=True, device_scale_factor=3,
                                    user_agent=IPHONE_UA)
    await ctx.add_init_script(QUIRK_JS)
    page = await ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    print(tag, "insets via", await setup(ctx, page, fails))
    await page.goto(base + "/login")
    await page.fill('input[name="username"]', "jason")
    await page.fill('input[name="password"]', PASSWORD)
    await page.click('button[type="submit"]')
    await page.wait_for_selector("#profileBtn", state="visible")
    await page.wait_for_timeout(1500)

    g = await page.evaluate(GEO)
    print(tag, "chat", g)
    f = lambda m: fails.append(f"{tag}: {m}")  # noqa: E731
    if not g["bar"]:
        f("bottom bar not shown")
    else:
        if abs(g["bar"]["bottom"] - h) > 1:
            f(f"band under the tab bar: bar ends at {g['bar']['bottom']:.0f}, screen {h} (gap {h - g['bar']['bottom']:.0f})")
        if abs(g["barPadBottom"] - BOTTOM) > 1:
            f(f"tab bar bottom padding {g['barPadBottom']} != one home-indicator inset {BOTTOM}")
        if g["itemsBottom"] > h - BOTTOM + 0.5:
            f(f"tab buttons end at {g['itemsBottom']} inside the home indicator")
        if g["composer"] and g["bar"]["top"] - g["composer"]["bottom"] > 2:
            f(f"gap composer→tab bar {g['bar']['top'] - g['composer']['bottom']:.1f}px")
    if g["hOverflow"] > 0:
        f(f"horizontal overflow {g['hOverflow']}px")
    if g["chatHeader"] and g["chatHeader"]["height"] > 0:
        f("inner chat header still shown on phone")
    if g["log"] and g["log"]["top"] - g["header"]["bottom"] > 16:  # page gutter only
        f(f"gap header→log {g['log']['top'] - g['header']['bottom']:.1f}px")
    await page.screenshot(path=str(out / f"{tag}-1-chat.png"))

    # Clear view via the avatar menu.
    await page.click("#profileBtn")
    await page.wait_for_timeout(300)
    if not await page.locator("#clearChatBtn").is_visible():
        f("Clear chat view missing from avatar menu")
    else:
        await page.screenshot(path=str(out / f"{tag}-2-menu.png"))
        await page.click("#clearChatBtn")
        await page.wait_for_timeout(500)
        if await page.locator("#profileMenu").is_visible():
            f("menu still open after Clear chat view")

    # Keyboard: focus the composer, shrink the visual viewport only (iOS).
    await page.locator("alice-chat textarea").focus()
    await page.evaluate(f"() => {{ window.__kb = {KB}; visualViewport.dispatchEvent(new Event('resize')); }}")
    await page.wait_for_timeout(900)
    k = await page.evaluate(GEO)
    print(tag, "keyboard", {x: k[x] for x in ("vvH", "kb", "bar", "composer", "body")})
    if not k["kb"]:
        f("keyboard not detected")
    if k["bar"]:
        f("tab bar visible with keyboard up")
    if not k["composer"] or k["composer"]["bottom"] > k["vvH"] + 1 or k["composer"]["top"] < k["header"]["bottom"]:
        f(f"composer not inside the visible area above the keyboard ({k['composer']} vs vv {k['vvH']})")
    await page.screenshot(path=str(out / f"{tag}-3-keyboard.png"))
    await page.locator("alice-chat textarea").blur()
    await page.evaluate("() => { window.__kb = 0; visualViewport.dispatchEvent(new Event('resize')); }")
    await page.wait_for_timeout(900)
    a = await page.evaluate(GEO)
    if not a["bar"] or abs(a["bar"]["bottom"] - h) > 1:
        f(f"after keyboard closed the tab bar is not at the bottom ({a['bar']})")
    if errors:
        f(f"page errors {errors[:3]}")
    await ctx.close()


async def desktop(browser, base: str, out: Path, fails: list[str]):
    ctx = await browser.new_context(viewport={"width": 1440, "height": 900})
    page = await ctx.new_page()
    await page.goto(base + "/login")
    await page.fill('input[name="username"]', "jason")
    await page.fill('input[name="password"]', PASSWORD)
    await page.click('button[type="submit"]')
    await page.wait_for_selector("#profileBtn", state="visible")
    await page.wait_for_timeout(1500)
    g = await page.evaluate(GEO)
    print("1440", g)
    if g["bar"]:
        fails.append("1440: bottom bar visible")
    if not g["chatHeader"] or g["chatHeader"]["height"] <= 0:
        fails.append("1440: chat header hidden")
    if g["hOverflow"] > 0:
        fails.append(f"1440: horizontal overflow {g['hOverflow']}")
    if g["composer"]["bottom"] > 900 or 900 - g["composer"]["bottom"] > 48:
        fails.append(f"1440: composer bottom {g['composer']['bottom']}")
    await page.click("#profileBtn")
    await page.wait_for_timeout(300)
    if await page.locator("#clearChatBtn").is_visible():
        fails.append("1440: Clear chat view shown in menu (header already has it)")
    await page.keyboard.press("Escape")
    await page.screenshot(path=str(out / "desktop-1440-chat.png"))
    await ctx.close()


async def run(base: str, out: Path) -> list[str]:
    from playwright.async_api import async_playwright
    fails: list[str] = []
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=["--no-sandbox"])
        await phone(browser, base, out, 390, 844, "iphone-390x844", fails)
        await phone(browser, base, out, 430, 932, "iphone-430x932", fails)
        await desktop(browser, base, out, fails)
        await browser.close()
    return fails


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/ios-fs-shots")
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
            fails = asyncio.run(run(base, out))
        finally:
            proc.terminate()
    for f in fails:
        print("FAIL", f)
    print("OK" if not fails else f"{len(fails)} failure(s)")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
