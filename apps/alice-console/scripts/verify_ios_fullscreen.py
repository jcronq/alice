#!/usr/bin/env python3
"""iPhone home-screen app fills the whole screen (Chat tab, fitted layout).

iOS 26 standalone (black-translucent + viewport-fit=cover, portrait launch)
starts with a viewport short by the status bar (430x932: innerHeight 873)
and **paints nothing past that short edge** — the strip below is bare window
(black), no element, fixed or not, is drawn there. ``100vh`` / ``100lvh``
already resolve to the full screen; ``100%`` / ``dvh`` / innerHeight are
short. iOS grows the viewport to the full screen (≈0.4-0.9 s later, firing
``resize``) only once the *document* (scroll-view content) is at least screen-tall, and it is
short again while the document is shorter. Chat's fitted layout makes
``body`` position:fixed, so the document was just the short initial
containing block: growing the fixed body (#1045's ``--pwa-gap``) only pushed
the tab bar into the unpainted strip (clipped labels, band still there).

Headless Chromium has no such quirk, so this pass reproduces it for real:
the Playwright viewport (what Chromium paints and reports) is ``h - QUIRK``
while ``screen`` is the full ``h``; served style.css gets ``100vh`` /
``100lvh`` rewritten to ``h`` px (what iOS reports); a watcher grows the
viewport to ``h`` while the document (scrollHeight) is ≥ ``h`` tall and shrinks it back when
not, after ``GROW_MS``. Screenshots are composited onto a black ``h``-tall
screen so the band shows as it does on the phone.

Per phone size (390x844, 430x932; iPhone UA, insets 47/34 via
``Emulation.setSafeAreaInsetsOverride`` or a style.css rewrite):

* the window reaches the screen bottom (innerHeight == h) and the tab bar
  bottom == screen height (no band), labels painted (inside the window),
  its bottom padding == the home-indicator inset (once), buttons end above
  the indicator;
* composer sits on the tab bar (≤ 2 px), chat log fills header → composer;
* <alice-chat>'s own header is hidden on phones, avatar menu has
  "Clear chat view" and it clears the log;
* no horizontal overflow; the fitted page does not scroll;
* simulated keyboard (visual viewport −300 px, chat textarea focused):
  composer bottom within the visual viewport, tab bar hidden; tab bar back
  at the bottom after it closes;
* a scrolling tab (Tasks) also reaches the bottom; back to Chat still does;
* 1440x900 desktop: chat header visible, no bottom bar, no Clear item,
  ``html`` gets no standalone min-height.

  python3 apps/alice-console/scripts/verify_ios_fullscreen.py --out /tmp/ios-fs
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
from verify_local_backends import PASSWORD, fake_llama, free_port, serve, start_console  # noqa: E402
from verify_nav_redesign import status_app  # noqa: E402
from verify_pwa_standalone import setup  # noqa: E402

TOP, BOTTOM, KB = 47, 34, 300
QUIRK = TOP      # iOS: the short viewport is short by the top inset
GROW_MS = 600    # iOS resizes the viewport ~0.4-0.9 s after the document crosses screen height
IPHONE_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 "
             "(KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1")

# navigator.standalone + a keyboard knob (window.__kb px off the visual
# viewport). innerHeight is NOT patched: the real viewport is short.
QUIRK_JS = """
(() => {
  Object.defineProperty(navigator, 'standalone', {get: () => true});
  window.__kb = 0;
  const vd = Object.getOwnPropertyDescriptor(VisualViewport.prototype, 'height');
  Object.defineProperty(VisualViewport.prototype, 'height', {configurable: true,
    get() { return vd.get.call(this) - window.__kb; }});
})();
"""

# The document's content height as WKWebView's UI process sees it (the
# scroll view's contentSize): layout overflow, even under overflow:hidden.
DOC_H = """() => Math.max(document.documentElement.scrollHeight,
                         document.documentElement.getBoundingClientRect().height)"""


async def ios_css(page, h: int):
    """Serve style.css the way iOS standalone resolves it: vh / lvh = full
    screen (even while the viewport is short), insets as env()."""
    async def rewrite(route):
        resp = await route.fetch()
        css = await resp.text()
        css = re.sub(r"\b100l?vh\b", f"{h}px", css)
        css = re.sub(r"env\(safe-area-inset-top(, *0px)?\)", f"{TOP}px", css)
        css = re.sub(r"env\(safe-area-inset-bottom(, *0px)?\)", f"{BOTTOM}px", css)
        css = re.sub(r"env\(safe-area-inset-(left|right)(, *0px)?\)", "0px", css)
        await route.fulfill(response=resp, body=css)
    await page.unroute(re.compile(r"/style\.css(\?|$)"))
    await page.route(re.compile(r"/style\.css(\?|$)"), rewrite)


async def ios_viewport(page, w: int, h: int, stop: asyncio.Event):
    """The iOS 26 short-viewport quirk: full h only while <html> is ≥ h tall."""
    full = False
    while not stop.is_set():
        try:
            tall = await page.evaluate(DOC_H) >= h - 0.5
        except Exception:
            tall = full
        if tall != full:
            await asyncio.sleep(GROW_MS / 1000)
            try:
                tall = await page.evaluate(DOC_H) >= h - 0.5
            except Exception:
                tall = full
            if tall != full:
                full = tall
                await page.set_viewport_size({"width": w, "height": h if full else h - QUIRK})
        await asyncio.sleep(0.1)


async def screen_shot(page, path: Path, w: int, h: int):
    """What the phone shows: the painted window on a black h-tall screen."""
    import io
    from PIL import Image
    png = await page.screenshot()
    shot = Image.open(io.BytesIO(png))
    scale = shot.width / w
    screen = Image.new("RGB", (shot.width, round(h * scale)), (0, 0, 0))
    screen.paste(shot, (0, 0))
    screen.save(path)


GEO = """() => {
  const r = s => { const e = document.querySelector(s); return e ? e.getBoundingClientRect() : null; };
  const ac = document.querySelector('alice-chat').shadowRoot;
  const rr = s => { const e = ac.querySelector(s); return e ? e.getBoundingClientRect() : null; };
  const bar = document.querySelector('#bottomBar');
  const items = [...bar.querySelectorAll('.bb-item')].map(e => e.getBoundingClientRect().bottom);
  const labels = [...bar.querySelectorAll('.bb-item > span:not(.nav-badge):not(.nav-live-dot)')]
    .map(e => e.getBoundingClientRect().bottom);
  const se = document.scrollingElement;
  return {
    H: document.documentElement.clientHeight, W: document.documentElement.clientWidth,
    innerH: window.innerHeight, docH: Math.max(se.scrollHeight, document.documentElement.getBoundingClientRect().height),
    scrollY: window.scrollY + se.scrollTop,
    htmlMinH: getComputedStyle(document.documentElement).minHeight,
    vvH: visualViewport.height, kb: document.documentElement.classList.contains('ac-keyboard-open'),
    hOverflow: Math.max(se.scrollWidth, document.body.scrollWidth) - se.clientWidth,
    body: r('body'), header: r('.app-header'),
    bar: getComputedStyle(bar).display === 'none' ? null : r('#bottomBar'),
    barPadBottom: parseFloat(getComputedStyle(bar).paddingBottom),
    itemsBottom: Math.max(...items), labelsBottom: Math.max(...labels),
    chatHeader: rr('.chat-header'), log: rr('.chat-log'), composer: rr('.chat-composer'),
    msgs: ac.querySelectorAll('.chat-log .msg, .chat-log [data-msg-id], .chat-log .bubble').length,
  };
}"""


async def phone(browser, base: str, out: Path, w: int, h: int, tag: str, fails: list[str]):
    # Real viewport starts short (iOS paints only that); screen is the full phone.
    ctx = await browser.new_context(viewport={"width": w, "height": h - QUIRK}, screen={"width": w, "height": h},
                                    is_mobile=True, has_touch=True, device_scale_factor=3,
                                    user_agent=IPHONE_UA)
    await ctx.add_init_script(QUIRK_JS)
    page = await ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    print(tag, "insets via", await setup(ctx, page, fails))
    await ios_css(page, h)
    stop = asyncio.Event()
    quirk = asyncio.create_task(ios_viewport(page, w, h, stop))
    f = lambda m: fails.append(f"{tag}: {m}")  # noqa: E731

    def check_full(g, where: str):
        if g["innerH"] < h - 0.5:
            f(f"{where}: window still short (innerHeight {g['innerH']}, screen {h}; document {g['docH']:.0f} tall) "
              f"— iOS paints nothing below {g['innerH']}: band of {h - g['innerH']}px")
        if not g["bar"]:
            f(f"{where}: bottom bar not shown")
            return
        if abs(g["bar"]["bottom"] - h) > 1:
            f(f"{where}: band under the tab bar: bar ends at {g['bar']['bottom']:.0f}, screen {h}")
        if g["labelsBottom"] > g["innerH"] + 0.5:
            f(f"{where}: tab labels clipped: they end at {g['labelsBottom']:.0f}, painting stops at {g['innerH']}")
        if g["itemsBottom"] > h - BOTTOM + 0.5:
            f(f"{where}: tab buttons end at {g['itemsBottom']} inside the home indicator")
        if abs(g["barPadBottom"] - BOTTOM) > 1:
            f(f"{where}: tab bar bottom padding {g['barPadBottom']} != one home-indicator inset {BOTTOM}")

    try:
        await page.goto(base + "/login")
        await page.fill('input[name="username"]', "jason")
        await page.fill('input[name="password"]', PASSWORD)
        await page.click('button[type="submit"]')
        await page.wait_for_selector("#profileBtn", state="visible")
        await page.wait_for_timeout(2500)

        g = await page.evaluate(GEO)
        print(tag, "chat", g)
        check_full(g, "chat")
        if g["bar"] and g["composer"] and g["bar"]["top"] - g["composer"]["bottom"] > 2:
            f(f"gap composer→tab bar {g['bar']['top'] - g['composer']['bottom']:.1f}px")
        if g["hOverflow"] > 0:
            f(f"horizontal overflow {g['hOverflow']}px")
        if g["scrollY"]:
            f(f"fitted chat page scrolled by {g['scrollY']}")
        if g["chatHeader"] and g["chatHeader"]["height"] > 0:
            f("inner chat header still shown on phone")
        if g["log"] and g["log"]["top"] - g["header"]["bottom"] > 16:  # page gutter only
            f(f"gap header→log {g['log']['top'] - g['header']['bottom']:.1f}px")
        await screen_shot(page, out / f"{tag}-1-chat.png", w, h)

        # Clear view via the avatar menu.
        await page.click("#profileBtn")
        await page.wait_for_timeout(300)
        if not await page.locator("#clearChatBtn").is_visible():
            f("Clear chat view missing from avatar menu")
        else:
            await screen_shot(page, out / f"{tag}-2-menu.png", w, h)
            await page.click("#clearChatBtn")
            await page.wait_for_timeout(500)
            if await page.locator("#profileMenu").is_visible():
                f("menu still open after Clear chat view")

        # Keyboard: focus the composer, shrink the visual viewport only (iOS).
        await page.locator("alice-chat textarea").focus()
        await page.evaluate(f"() => {{ window.__kb = {KB}; visualViewport.dispatchEvent(new Event('resize')); }}")
        await page.wait_for_timeout(900)
        k = await page.evaluate(GEO)
        print(tag, "keyboard", {x: k[x] for x in ("vvH", "innerH", "kb", "bar", "composer", "body")})
        if not k["kb"]:
            f("keyboard not detected")
        if k["bar"]:
            f("tab bar visible with keyboard up")
        if not k["composer"] or k["composer"]["bottom"] > k["vvH"] + 1 or k["composer"]["top"] < k["header"]["bottom"]:
            f(f"composer not inside the visible area above the keyboard ({k['composer']} vs vv {k['vvH']})")
        await screen_shot(page, out / f"{tag}-3-keyboard.png", w, h)
        await page.locator("alice-chat textarea").blur()
        await page.evaluate("() => { window.__kb = 0; visualViewport.dispatchEvent(new Event('resize')); }")
        await page.wait_for_timeout(1500)
        check_full(await page.evaluate(GEO), "after keyboard closed")

        # A scrolling tab, then back to Chat.
        await page.click('#bottomBar .bb-item[data-tab="tasks"]')
        await page.wait_for_timeout(1500)
        t = await page.evaluate(GEO)
        check_full(t, "tasks")
        await screen_shot(page, out / f"{tag}-4-tasks.png", w, h)
        await page.click('#bottomBar .bb-item[data-tab="chat"]')
        await page.wait_for_timeout(1500)
        c = await page.evaluate(GEO)
        check_full(c, "back on chat")
        await screen_shot(page, out / f"{tag}-5-chat-again.png", w, h)
        if errors:
            f(f"page errors {errors[:3]}")
    finally:
        stop.set()
        await quirk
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
    if g["htmlMinH"] not in ("0px", "auto"):
        fails.append(f"1440: html min-height {g['htmlMinH']} (standalone-only rule leaked)")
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
