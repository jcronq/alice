#!/usr/bin/env python3
"""The owner's app while Alice waits for her sign-in to the AI model, in a real browser: phone and
desktop, with the system set to light and to dark. A console on loopback, fakes around it, a made-up mind.

The line that says so is on the page, whole and readable, names no page that isn't there, can be closed,
and goes by itself once she has the sign-in.

  python3 apps/alice-console/scripts/verify_owner_app.py --out /tmp/app-shots
Exit 0 = all checks passed.
"""
from __future__ import annotations

import argparse
import asyncio
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
from verify_local_backends import fake_llama, fake_status_site, free_port, serve, start_console  # noqa: E402
from verify_nav_redesign import login  # noqa: E402

PARTS = "chat,tasks,activity,pages,about,config,services,credentials"

#: The lowest contrast of a text in the line against what is behind it (WCAG).
CONTRAST = """() => {
  const rgb = (c) => c.match(/[\\d.]+/g).map(Number);
  const lum = (c) => { const [r, g, b] = rgb(c).map((v) => (v /= 255) <= .03928 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4); return .2126 * r + .7152 * g + .0722 * b; };
  const behind = (n) => { for (; n; n = n.parentElement) { const c = rgb(getComputedStyle(n).backgroundColor); if (c.length < 4 || c[3] === 1) return `rgb(${c.slice(0, 3)})`; } return "rgb(255,255,255)"; };
  return Math.min(...[...document.querySelectorAll(".home-note p, .home-note code, .home-note button")].map((n) => {
    const [a, b] = [lum(getComputedStyle(n).color), lum(behind(n))].sort((x, y) => y - x); return (a + .05) / (b + .05); }));
}"""


async def visit(p, base: str, waiting: Path, out: Path, label: str, phone: bool, scheme: str) -> list[str]:
    fails: list[str] = []

    def bad(ok: bool, what: str) -> None:
        if not ok:
            fails.append(f"{label}: {what}")

    browser = await p.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
    ctx = await browser.new_context(viewport={"width": 390, "height": 664} if phone else {"width": 1440, "height": 900},
                                    is_mobile=phone, has_touch=phone, device_scale_factor=2 if phone else 1,
                                    color_scheme=scheme, service_workers="block")
    page = await ctx.new_page()
    page.on("pageerror", lambda e: fails.append(f"{label}: script error {e}"))
    note = page.locator(".home-note", has_text="Alice can't answer yet")

    waiting.touch()
    await login(page, base)
    await note.wait_for(timeout=10000)
    said = await note.inner_text()
    bad("~/alice/install.sh" in said and "isn't lost" in said, f"it says {said!r}")
    bad("Secrets" not in said, "it names a page that isn't there")
    await page.screenshot(path=str(out / f"{label}-waiting.png"))
    box, size = await note.bounding_box(), page.viewport_size
    bad(box["x"] >= 0 and box["x"] + box["width"] <= size["width"] and box["y"] >= 0, f"it sticks out: {box}")
    text = await page.locator("alice-chat textarea").first.bounding_box()
    bad(text["y"] + text["height"] <= size["height"] and text["y"] > box["y"] + box["height"], "it pushes the message field away")
    bad(await page.evaluate("document.documentElement.scrollWidth - innerWidth") <= 0, "the page is too wide")
    contrast = await page.evaluate(CONTRAST)
    bad(contrast >= 4.5, f"hard to read, contrast {contrast:.1f}")

    waiting.unlink()
    try:
        await note.wait_for(state="detached", timeout=15000)
    except Exception:
        bad(False, "it stays after she has the sign-in")
    await page.screenshot(path=str(out / f"{label}-signed-in.png"))

    waiting.touch()
    await page.reload()
    await note.wait_for(timeout=10000)
    await note.get_by_role("button", name="Close").click()
    bad(await note.count() == 0, "it can't be closed")
    waiting.unlink()

    # ── a Signal number that was never linked: said once, and gone when it is linked ──
    unlinked = waiting.with_name("signal-not-connected")
    signal = page.locator(".home-note", has_text="isn't on Signal")
    unlinked.write_text("not-linked\n")
    await page.reload()
    await signal.wait_for(timeout=10000)
    said = await signal.inner_text()
    bad("Everything else works" in said and "How to link her" in said, f"about Signal it says {said!r}")
    await page.screenshot(path=str(out / f"{label}-no-signal.png"))
    box, text = await signal.bounding_box(), await page.locator("alice-chat textarea").first.bounding_box()
    bad(box["x"] >= 0 and box["x"] + box["width"] <= size["width"], f"the note about Signal sticks out: {box}")
    bad(text["y"] + text["height"] <= size["height"], "the note about Signal pushes the message field away")
    contrast = await page.evaluate(CONTRAST.replace(".home-note button", ".home-note button, .home-note a"))
    bad(contrast >= 4.5, f"the note about Signal is hard to read, contrast {contrast:.1f}")
    unlinked.unlink()
    try:
        await signal.wait_for(state="detached", timeout=15000)
    except Exception:
        bad(False, "the note about Signal stays after it is connected")
    unlinked.write_text("no-answer\n")
    await page.reload()
    await signal.get_by_role("button", name="Close").click()
    await page.reload()
    await page.locator("alice-chat textarea").first.wait_for(timeout=10000)
    await page.wait_for_timeout(1000)
    bad(await signal.count() == 0, "closed, the note about Signal comes back")
    unlinked.unlink()
    await browser.close()
    return fails


async def run(out: Path) -> list[str]:
    from playwright.async_api import async_playwright

    fails: list[str] = []
    async with async_playwright() as p:
        with tempfile.TemporaryDirectory(prefix="owner-app-") as tmp:
            root = Path(tmp)
            (root / "bin").mkdir()
            (root / "state").mkdir()
            ports = {"status": free_port(), "llama": free_port()}
            serve(fake_status_site([], []), ports["status"])
            serve(fake_llama(), ports["llama"])
            proc, base = start_console(root, "statussite", ports, root / "bin", {
                "ALICE_CONSOLE_PARTS": PARTS, "ALICE_UPDATE_NOTICE": "off",
                "ALICE_CONSOLE_WORKER_STATE_DIR": str(root / "state")})
            try:
                for label, phone, scheme in (("phone-dark", True, "dark"), ("phone-light", True, "light"),
                                             ("desktop-dark", False, "dark"), ("desktop-light", False, "light")):
                    fails += await visit(p, base, root / "state/waiting-for-sign-in", out, label, phone, scheme)
            finally:
                proc.kill()
                proc.wait(10)
    return fails


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", type=Path, required=True)
    out = ap.parse_args().out
    out.mkdir(parents=True, exist_ok=True)
    fails = asyncio.run(run(out))
    print("\n".join(fails) or "all checks passed")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
