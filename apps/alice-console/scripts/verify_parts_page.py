#!/usr/bin/env python3
"""Config → Background in a real browser, phone and desktop, with the system set to light and to dark:
a console on loopback, fakes around it, a made-up mind.

Both switches are found by tapping, show how the part really is, change the file and nothing else in it,
say so when that fails, and don't come back through an "Apply" on the Models page.

  python3 apps/alice-console/scripts/verify_parts_page.py --out /tmp/parts-shots
Exit 0 = all checks passed.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
from _nav import open_tab  # noqa: E402
from verify_local_backends import fake_llama, fake_status_site, free_port, serve, start_console  # noqa: E402
from verify_nav_redesign import login  # noqa: E402

MODEL_YML = """\
# my own words
speaking:
  harness: claude-code
  backend: subscription
  model: opus-latest
thinking:
  harness: claude-code
  backend: subscription
  model: sonnet-latest  # the cheaper one
"""


async def visit(p, base: str, root: Path, out: Path, label: str, phone: bool, scheme: str) -> list[str]:
    fails: list[str] = []
    config, state = root / "mind/config", root / "state"

    def bad(ok: bool, what: str) -> None:
        if not ok:
            fails.append(f"{label}: {what}")

    browser = await p.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
    ctx = await browser.new_context(viewport={"width": 390, "height": 664} if phone else {"width": 1440, "height": 900},
                                    is_mobile=phone, has_touch=phone, device_scale_factor=2 if phone else 1,
                                    color_scheme=scheme, service_workers="block")
    page = await ctx.new_page()
    page.on("pageerror", lambda e: fails.append(f"{label}: script error {e}"))
    await login(page, base)

    async def snap(name: str) -> None:
        """The whole page: it scrolls inside the console, so the window is made long."""
        size = page.viewport_size
        await page.set_viewport_size({"width": size["width"], "height": 1100 if phone else 900})
        await page.wait_for_timeout(250)
        await page.screenshot(path=str(out / f"{label}-{name}.png"), full_page=True)
        await page.set_viewport_size(size)

    def part(name: str):
        return page.locator(f'[data-part="{name}"]')

    async def shows(name: str, on: bool, chip: str, text: str = "") -> None:
        try:
            await part(name).locator(".part-state", has_text=chip).wait_for(timeout=10000)
        except Exception:
            pass
        said = await part(name).inner_text()
        bad(await part(name).locator("[role=switch]").get_attribute("aria-checked") == str(on).lower(), f"{name}: the switch is wrong")
        bad(chip in said and text in said, f"{name}: expected {chip!r} and {text!r}, it says {said!r}")

    await open_tab(page, "config")
    await page.get_by_role("button", name="Background").first.click()
    await part("thinking").wait_for(timeout=10000)

    # ── a new install ──
    await shows("thinking", False, "Off", "Uses your subscription also when you aren't talking to her")
    await shows("memory", True, "Running", "Nothing from your subscription")
    bad("aren't filed until you switch it on again" in await part("memory").inner_text(), "what is lost without memory isn't said")
    await snap("new")

    # ── on ──
    await part("thinking").locator("[role=switch]").click()
    await shows("thinking", True, "Starting", "within a few minutes")
    text = (config / "model.yml").read_text()
    bad(text == MODEL_YML.replace("thinking:\n", "thinking:\n  enabled: true\n"), f"model.yml has become {text!r}")
    (state / "thinking.log").write_text(json.dumps({"ts": time.time(), "event": "wake_start"}) + "\n")
    await shows("thinking", True, "Running", "Last seen at work")         # by itself, without a reload
    await snap("on")

    # ── something is wrong ──
    (state / "thinking.log").write_text(json.dumps({"ts": time.time(), "event": "exception", "type": "KernelError"}) + "\n")
    await page.reload()
    await open_tab(page, "config")
    await page.get_by_role("button", name="Background").first.click()
    await shows("thinking", True, "Not working", "The last run broke off (KernelError)")
    await snap("failed")

    # ── off again, after the Models page was drawn with it on ──
    await page.locator('.config-section-btn[data-section="models"]').click()
    card = page.locator('[data-hemi="thinking"]')
    await card.wait_for(timeout=10000)
    bad("Thinking is on" in await card.inner_text() and await card.locator('[data-field="enabled"]').count() == 0, "two switches for thinking")
    await card.get_by_role("button", name="Background").click()
    await part("thinking").locator("[role=switch]").click()
    await shows("thinking", False, "Off")
    apply = page.locator('[data-hemi="thinking"]').get_by_role("button", name="Apply")
    await page.evaluate("""() => { document.querySelector('[data-section=models].config-section').classList.add('active'); }""")
    if await apply.count():
        page.on("dialog", lambda d: asyncio.ensure_future(d.accept()))
        await apply.first.click()
        await page.wait_for_timeout(800)
    bad("enabled: false" in (config / "model.yml").read_text(), "Apply on the Models page switched thinking on again")
    await page.locator('.config-section-btn[data-section="parts"]').click()

    # ── memory off, with notes waiting ──
    await part("memory").locator("[role=switch]").click()
    await shows("memory", False, "Off", "3 notes are waiting to be filed")
    await snap("memory-off")
    bad(json.loads((config / "alice.config.json").read_text())["memory_worker"] == {"enabled": False, "stage_d": {"enabled": False}}, "memory's setting is wrong")
    await part("memory").locator("[role=switch]").press("Space")            # with the keyboard
    await shows("memory", True, "Running")

    # ── it can't be written ──
    good = (config / "alice.config.json").read_text()
    (config / "alice.config.json").write_text("{ broken")
    held = asyncio.Event()                      # an answer from before the tap that comes after it

    async def late(route) -> None:
        answer = await route.fetch()
        await held.wait()
        await route.fulfill(response=answer)
    await page.route("**/api/parts", late)
    await page.locator('.config-section-btn[data-section="parts"]').click()
    await page.wait_for_timeout(300)
    await part("memory").locator("[role=switch]").click()
    await part("memory").locator(".part-now.err").wait_for(timeout=10000)
    held.set()
    await page.wait_for_timeout(500)
    await part("memory").locator(".part-now.err").wait_for(timeout=10000)
    bad("Not changed" in await part("memory").inner_text(), "a failure isn't said")
    bad(await part("memory").locator("[role=switch]").get_attribute("aria-checked") == "true", "the switch lies after a failure")
    await snap("not-changed")
    (config / "alice.config.json").write_text(good)

    wide = await page.evaluate("document.documentElement.scrollWidth - innerWidth")
    bad(wide <= 0, f"{wide}px too wide")
    small = await page.evaluate("""() => [...document.querySelectorAll('#partsList .part-switch')].filter(b => {
        const r = b.getBoundingClientRect(); return r.height < 44 || r.width < 44; }).length""")
    bad(not small, "a switch is too small for a finger")
    await browser.close()
    return fails


async def run(out: Path) -> list[str]:
    from playwright.async_api import async_playwright

    fails: list[str] = []
    async with async_playwright() as p:
        for label, phone, scheme in (("phone-dark", True, "dark"), ("phone-light", True, "light"),
                                     ("desktop-dark", False, "dark"), ("desktop-light", False, "light")):
            with tempfile.TemporaryDirectory(prefix="parts-page-") as tmp:
                root = Path(tmp)
                (root / "bin").mkdir()
                (root / "state").mkdir()
                ports = {"status": free_port(), "llama": free_port()}
                serve(fake_status_site([], []), ports["status"])
                serve(fake_llama(), ports["llama"])
                proc, base = start_console(root, "statussite", ports, root / "bin",
                                           {"ALICE_CONSOLE_WORKER_STATE_DIR": str(root / "state")})
                mind = root / "mind"
                (mind / "config/model.yml").write_text(MODEL_YML)
                (mind / "config/alice.config.json").write_text(
                    '{\n  "memory_worker": {\n    "enabled": true,\n    "stage_d": {"enabled": false}\n  }\n}\n')
                (mind / "inner/notes").mkdir(parents=True, exist_ok=True)
                for n in range(3):
                    (mind / f"inner/notes/2026-12-30-{n}.md").write_text("made up")
                old = time.time() - 40 * 60
                (root / "state/memory-worker.log").write_text(json.dumps({"ts": old + 1200, "event": "memory_worker_heartbeat"}) + "\n")
                try:
                    fails += await visit(p, base, root, out, label, phone, scheme)
                finally:
                    proc.kill()
                    proc.wait(10)
                    if fails and os.environ.get("SHOW_LOG"):
                        print((root / "console.log").read_text()[-3000:])
    return fails


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", type=Path, required=True)
    out = ap.parse_args().out
    out.mkdir(parents=True, exist_ok=True)
    fails = asyncio.run(run(out))
    print("\n".join(f"FAIL {f}" for f in fails) or "all checks passed")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
