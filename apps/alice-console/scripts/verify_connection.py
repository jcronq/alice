#!/usr/bin/env python3
"""Header connection mark, against a LOCAL console with fake backends.

Phone (390x844, iPhone insets) and desktop (1440x900). The browser reaches
the console through a small TCP relay this script can cut, so "console
unreachable" is a real dropped connection. Checks and screenshots:
connected; a <1 s blip that must not show; reconnecting; disconnected;
recovery; chat service down; Alice's daemon down; device offline / online;
resume from the background with a dead socket; every other tab; keyboard
focus; reduced motion; login + setup pages (plain mark).

  python3 apps/alice-console/scripts/verify_connection.py --out /tmp/conn-shots
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from verify_local_backends import PASSWORD, fake_llama, free_port, serve, start_console  # noqa: E402
from verify_nav_redesign import status_app  # noqa: E402
from verify_pwa_standalone import setup  # noqa: E402

# Lets the script background the page (Playwright can't) and count restarts.
HIDE_JS = """
(() => {
  let hidden = false, skew = 0;
  const real = Date.now.bind(Date);
  Date.now = () => real() + skew;
  Object.defineProperty(document, 'hidden', {get: () => hidden});
  Object.defineProperty(document, 'visibilityState', {get: () => hidden ? 'hidden' : 'visible'});
  window.__hide = (on, awayMs = 0) => { skew += awayMs; hidden = on; document.dispatchEvent(new Event('visibilitychange')); };
  window.__states = [];
  document.addEventListener('DOMContentLoaded', () => {
    const b = document.getElementById('connBtn'); if (!b) return;
    new MutationObserver(() => window.__states.push(b.dataset.state)).observe(b, {attributes: true, attributeFilter: ['data-state']});
  });
})();
"""


class Relay:
    """TCP relay browser → console. mode: up | refuse (cut) | 502 | hang (accept, say nothing)."""

    def __init__(self, target: int):
        self.target, self.port, self.mode = target, free_port(), "up"
        self.conns: set[asyncio.StreamWriter] = set()

    async def start(self):
        self.srv = await asyncio.start_server(self._on, "127.0.0.1", self.port)

    async def _on(self, r, w):
        if self.mode == "refuse":
            w.close()
            return
        if self.mode == "502":   # what Cloudflare / Caddy answer while the console restarts
            await r.read(1024)
            w.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            await w.drain()
            w.close()
            return
        self.conns.add(w)
        try:
            if self.mode == "hang":
                await asyncio.sleep(3600)
            r2, w2 = await asyncio.open_connection("127.0.0.1", self.target)
            self.conns.add(w2)

            async def pipe(a, b):
                try:
                    while (d := await a.read(65536)):
                        if self.mode == "hang":
                            await asyncio.sleep(3600)
                        b.write(d)
                        await b.drain()
                except Exception:
                    pass
                finally:
                    b.close()
            await asyncio.gather(pipe(r, w2), pipe(r2, w))
        except Exception:
            w.close()

    def cut(self):
        self.mode = "refuse"
        for w in self.conns:
            w.transport.abort()
        self.conns.clear()


async def until(page, state: str, timeout: float) -> float:
    t = time.monotonic()
    await page.wait_for_function("s => document.getElementById('connBtn').dataset.state === s", arg=state,
                                 timeout=timeout * 1000)
    return time.monotonic() - t


async def run_view(browser, tag: str, relay: Relay, alive: Path, svc: dict, out: Path, fails: list[str]):
    phone = tag == "phone"
    ctx = await browser.new_context(
        viewport={"width": 390, "height": 844} if phone else {"width": 1440, "height": 900},
        is_mobile=phone, has_touch=phone, device_scale_factor=3 if phone else 1)
    await ctx.add_init_script(HIDE_JS)
    page = await ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("console", lambda m: errors.append(m.text) if "Content Security Policy" in m.text else None)
    if phone:
        await setup(ctx, page, fails)
    base = f"http://127.0.0.1:{relay.port}"

    def check(ok, msg):
        print(("ok   " if ok else "FAIL ") + f"{tag}: {msg}")
        if not ok:
            fails.append(f"{tag}: {msg}")

    async def tip(want: str, shot: str):
        await page.locator("#connBtn").click()
        txt = await page.locator("#connTip").inner_text()
        label = await page.locator("#connBtn").get_attribute("aria-label")
        check(want in txt and txt == label, f"{shot}: tip {txt!r}")
        box = await page.locator("#connTip").bounding_box()
        check(box["x"] >= 0 and box["x"] + box["width"] <= page.viewport_size["width"], f"{shot}: tip on screen")
        await page.screenshot(path=str(out / f"{tag}-{shot}.png"))
        await page.keyboard.press("Escape")
        check(await page.locator("#connTip").is_hidden(), f"{shot}: Escape closes the tip")

    # Plain mark, no state, on the signed-out pages.
    for p in ("login", "setup"):
        await page.goto(f"{base}/{p}")
        check(await page.locator(".alice-mark").count() == 1 and await page.locator("#connBtn").count() == 0,
              f"{p}: plain mark")
        await page.screenshot(path=str(out / f"{tag}-{p}.png"), full_page=True)
    await page.goto(base + "/login")
    await page.fill("#username", "jason")
    await page.fill("#password", PASSWORD)
    await page.click('button[type="submit"]')
    await page.wait_for_selector("#profileBtn")
    check(True, f"connected after {await until(page, 'connected', 8):.1f}s")
    check("reconnecting" not in await page.evaluate("__states"), "ordinary load never shows reconnecting")
    await page.wait_for_timeout(1200)
    await page.screenshot(path=str(out / f"{tag}-1-connected-plain.png"))
    b = await page.locator("#connBtn").bounding_box()
    check(b["width"] >= 44 and b["height"] >= 44, f"tap target {b['width']:.0f}x{b['height']:.0f}")
    await tip("Connected to Alice", "1-connected")

    # Brief blip: dropped and re-opened within the grace period.
    await page.evaluate("__states.length = 0; document.getElementById('aliceChat').reconnectStream()")
    await page.wait_for_timeout(2500)
    check(await page.evaluate("__states") == [], "a brief blip changes nothing")

    # Console unreachable → amber → grey → recovery.
    relay.cut()
    check(True, f"reconnecting after {await until(page, 'reconnecting', 5):.1f}s")
    await tip("Reconnecting", "2-reconnecting")
    check(True, f"disconnected after another {await until(page, 'disconnected', 20):.1f}s")
    await tip("Can't reach the console", "3-disconnected")
    relay.mode = "up"
    took = await until(page, "connected", 20)
    check(took < 17, f"recovered by itself in {took:.1f}s")

    # Console restarting behind a proxy: the browser gives up on a 502 by itself.
    relay.cut()
    relay.mode = "502"
    await until(page, "reconnecting", 5)
    await page.wait_for_timeout(4000)
    check(await page.evaluate("document.getElementById('aliceChat')._es.readyState") in (0, 2), "502: stream down")
    relay.mode = "up"
    check(True, f"502 during a restart: recovered in {await until(page, 'connected', 20):.1f}s")

    # Another tab: same stream, same mark.
    nav = "#bottomBar .bb-item" if phone else "#tabs .tab"
    await page.click(f'{nav}[data-tab="activity"]')
    relay.cut()
    await until(page, "reconnecting", 5)
    await page.screenshot(path=str(out / f"{tag}-4-activity-reconnecting.png"), full_page=True)
    relay.mode = "up"
    check(True, f"Activity tab: back in {await until(page, 'connected', 20):.1f}s")
    await page.click(f'{nav}[data-tab="chat"]')

    # Resume from the background: socket dead without an error event.
    await page.evaluate("__states.length = 0; __hide(true)")
    await page.wait_for_timeout(300)
    await page.evaluate("__hide(false, 120000)")
    await page.wait_for_timeout(2500)
    check(await page.evaluate("document.getElementById('connBtn').dataset.state") == "connected"
          and "disconnected" not in await page.evaluate("__states"), "resume on a good network: quick, never grey")
    await page.evaluate("__hide(true)")
    relay.mode = "hang"
    await page.wait_for_timeout(300)
    await page.evaluate("__hide(false, 120000)")
    check(True, f"resume with no route: reconnecting after {await until(page, 'reconnecting', 5):.1f}s")
    relay.cut()
    relay.mode = "up"
    check(True, f"resume: recovered in {await until(page, 'connected', 20):.1f}s")

    # Device offline / online.
    await ctx.set_offline(True)
    await until(page, "disconnected", 5)
    await tip("This device is offline", "5-offline")
    await ctx.set_offline(False)
    check(True, f"online again in {await until(page, 'connected', 10):.1f}s")

    # Console up, Alice's daemon down.
    old = time.time() - 300
    svc["touch"] = False
    os.utime(alive, (old, old))
    await until(page, "disconnected", 15)
    await tip("Alice isn't responding", "6-alice-down")
    svc["touch"] = True
    alive.touch()
    await until(page, "connected", 15)

    # Console up, chat service down.
    svc["down"] = True
    await until(page, "disconnected", 60)
    await tip("chat service is down", "7-service-down")
    svc["down"] = False
    check(True, f"service back in {await until(page, 'connected', 20):.1f}s")

    # Keyboard focus shows it; reduced motion stops the pulse.
    await page.evaluate("document.activeElement?.blur()")
    await page.locator("#connBtn").focus()
    if not phone:
        await page.keyboard.press("Shift+Tab")
        await page.keyboard.press("Tab")
        check(await page.locator("#connTip").is_visible(), "keyboard focus shows the status")
    await page.emulate_media(reduced_motion="reduce")
    relay.cut()
    await until(page, "reconnecting", 5)
    anim = await page.evaluate("getComputedStyle(document.querySelector('#connBtn .alice-mark')).animationName")
    check(anim == "none", "reduced motion: no pulse")
    relay.mode = "up"
    await until(page, "connected", 20)
    # Nothing of ours blurs the header.
    blur = await page.evaluate("""() => [...document.querySelectorAll('.app-header, .app-header *')].filter(e => {
        const s = getComputedStyle(e); return s.filter !== 'none' || (s.backdropFilter || 'none') !== 'none'; }).length""")
    check(blur == 0, "no filter / backdrop-filter in the header")
    over = await page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
    check(over <= 0, "no horizontal overflow")
    check(not errors, f"page errors {errors[:3]}")
    await ctx.close()


async def run(console_port: int, alive: Path, svc: dict, out: Path) -> list[str]:
    from playwright.async_api import async_playwright
    fails: list[str] = []
    relay = Relay(console_port)
    await relay.start()

    async def toucher():
        while True:
            if svc["touch"]:
                alive.touch()
            await asyncio.sleep(2)
    t = asyncio.create_task(toucher())
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=["--no-sandbox"])
        for tag in ("phone", "desktop"):
            relay.mode = "up"
            await run_view(browser, tag, relay, alive, svc, out, fails)
        await browser.close()
    t.cancel()
    return fails


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/conn-shots")
    out = Path(ap.parse_args().out)
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "bin").mkdir()
        (root / "worker").mkdir()
        alive = root / "worker/speaking-alive"
        alive.touch()
        svc = {"down": False, "touch": True}
        ports = {"status": free_port(), "llama": free_port()}
        app = status_app([])
        inner = app.router.routes

        # The shared fake ends its event stream after 30 s; this one stays up
        # with pings, and dies / refuses while svc["down"].
        app.router.routes = [r for r in inner if getattr(r, "path", "") != "/api/events"]
        from fastapi.responses import JSONResponse, StreamingResponse
        import json
        from verify_nav_redesign import fake_snapshot

        @app.get("/api/events")
        async def events():
            if svc["down"]:
                return JSONResponse({"error": "down"}, status_code=503)

            async def gen():
                yield f"data: {json.dumps(fake_snapshot())}\n\n"
                while not svc["down"]:
                    await asyncio.sleep(0.5)
                    yield ": ping\n\n"
            return StreamingResponse(gen(), media_type="text/event-stream")

        assert serve(app, ports["status"]) and serve(fake_llama(), ports["llama"])
        proc, base = start_console(root, "statussite", ports, root / "bin", extra_env={
            "ALICE_CONSOLE_WORKER_STATE_DIR": str(root / "worker"),
            "ALICE_CONSOLE_USAGE_URL": f"http://127.0.0.1:{ports['status']}/api/oauth/usage"})
        try:
            fails = asyncio.run(run(int(base.rsplit(":", 1)[1]), alive, svc, out))
        finally:
            proc.terminate()
    print("OK" if not fails else f"{len(fails)} failure(s)")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
