"""Playwright helpers for the console's primary nav (shared by verify_*.py).

Chat / Tasks / Activity sit in the top bar (desktop) or the bottom bar
(phone ≤720px); Config / Services / Inference / Models / Credentials /
Profile / About sit behind the avatar menu (``#profileBtn``).
"""
from __future__ import annotations

# Visible on every viewport once the app shell has rendered.
SHELL = "#profileBtn"
MENU_TABS = {"config", "services", "inference", "models", "credentials", "account", "about", "model-notes", "secrets"}


async def open_tab(page, name: str) -> None:
    """Open a console view the way a user would."""
    if await page.locator(f'[data-panel="{name}"].active').count():
        return
    # The phone bottom bar hides while the on-screen keyboard is up; a
    # user dismisses the keyboard before tapping it.
    await page.evaluate("document.activeElement && document.activeElement.blur && document.activeElement.blur()")
    await page.wait_for_timeout(150)
    # The buttons are in the HTML before nav.js wires them up; an earlier click is lost.
    await page.wait_for_load_state("load")
    if name in MENU_TABS:
        if not await page.locator("#profileMenu").is_visible():
            await page.click("#profileBtn")
        await page.click(f'#profileMenu [data-tab="{name}"]')
        return
    for sel in (f'#tabs [data-tab="{name}"]', f'#bottomBar [data-tab="{name}"]'):
        loc = page.locator(sel)
        if await loc.count() and await loc.first.is_visible():
            try:
                await loc.first.click(timeout=8000)
            except Exception:
                import os
                await page.screenshot(path=os.environ.get("NAV_DEBUG_SHOT", "/tmp/nav-debug.png"))
                info = await page.evaluate("""() => { const b = document.querySelector('#bottomBar');
                  const r = b.getBoundingClientRect(); return {cls: document.documentElement.className,
                  disp: getComputedStyle(b).display, r: [r.top, r.height], ih: innerHeight, iw: innerWidth,
                  sw: document.documentElement.scrollWidth, vv: [visualViewport.width, visualViewport.height, visualViewport.scale],
                  wide: [...document.querySelectorAll('[data-panel].active *')].filter(e => e.getBoundingClientRect().right > 392).slice(0, 4).map(e => e.tagName + '.' + e.className + ' ' + Math.round(e.getBoundingClientRect().right))}; }""")
                raise AssertionError(f"nav click failed: {info}")
            return
    raise AssertionError(f"no visible nav entry for {name!r}")
