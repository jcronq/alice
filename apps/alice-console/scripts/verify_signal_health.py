#!/usr/bin/env python3
"""Services → Signal in a real browser: phone and desktop, light and dark, in each state. A console on loopback,
a made-up status file, no Signal and no Alice.

One sentence says how it is, tapping shows the three parts, the time in it is the browser's own, and nothing
sticks out or is hard to read.

  python3 apps/alice-console/scripts/verify_signal_health.py --out /tmp/signal-shots
Exit 0 = all checks passed.
"""
from __future__ import annotations

import argparse
import asyncio
import json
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
from verify_owner_app import CONTRAST  # noqa: E402
from verify_services_no_s6 import FAKE_PODMAN  # noqa: E402

PARTS = "chat,tasks,activity,about,config,services,credentials"


def doc(**changes) -> dict:
    now = time.time()
    base = {
        "version": 1, "enabled": True, "receives": True, "phase": "running", "started_at": now - 9000, "updated_at": now,
        "receiving": {"linked": True, "refused": False, "unreachable_since": None, "line_down_since": None, "reader_at": now,
                      "behind_since": None, "last_message_at": now - 240, "last_good_at": now},
        "sending": {"last_good_at": now - 230, "failures": 0, "since": None, "why": None, "held": 0, "quiet": False},
        "answering": {"last_good_at": now - 230, "failures": 0, "since": None, "why": None, "told": False},
        "aside": {"count": 0, "last_at": None},
    }
    return base | {k: base[k] | v if isinstance(v, dict) else v for k, v in changes.items()}


def states() -> dict[str, tuple[dict | None, str, str]]:
    """Name → the file, the word on the pill, and something of the sentence."""
    now = time.time()
    return {
        "works": (doc(), "works", "messages arrive, and I answer"),
        "replies-stopped": (doc(answering={"last_good_at": now - 2700, "failures": 5, "since": now - 2400, "why": "safety", "told": True},
                                aside={"count": 2, "last_at": now - 2300}),
                            "doesn't work", "my replies have been stopped since"),
        "nothing-goes-out": (doc(sending={"last_good_at": now - 1000, "failures": 3, "since": now - 900, "why": "rate"}), "doesn't work", "too many"),
        "one-failed": (doc(answering={"failures": 1, "since": now - 60, "why": "timeout"}), "partly", "it took too long"),
        "not-running": (doc(updated_at=now - 86400), "doesn't work", "haven't been running since yesterday"),
        "no-word-yet": (None, "not known", "no word about Signal yet"),
    }


async def visit(p, base: str, file: Path, out: Path, label: str, phone: bool, scheme: str) -> list[str]:
    fails: list[str] = []

    def bad(ok: bool, what: str) -> None:
        if not ok:
            fails.append(f"{label}: {what}")

    browser = await p.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
    ctx = await browser.new_context(viewport={"width": 390, "height": 844} if phone else {"width": 1440, "height": 900},
                                    is_mobile=phone, has_touch=phone, device_scale_factor=2 if phone else 1,
                                    color_scheme=scheme, service_workers="block")
    page = await ctx.new_page()
    page.on("pageerror", lambda e: fails.append(f"{label}: script error {e}"))
    await login(page, base)
    await open_tab(page, "services")
    card = page.locator("#signalCard")
    await card.wait_for(timeout=10000)
    await page.wait_for_selector("#servicesBody tr", timeout=20000)
    for name, (content, pill, words) in states().items():
        file.unlink(missing_ok=True)
        if content is not None:
            file.write_text(json.dumps(content))
        async with page.expect_response("**/api/services/signal"):
            await page.click("#servicesRefreshBtn")
        await page.wait_for_function("w => document.querySelector('#signalLine').textContent.includes(w)", arg=words, timeout=5000)
        state = (await page.locator("#signalState").inner_text()).lower()
        bad(state == pill, f"{name}: the pill says {state!r}")
        bad(await page.locator("#servicesBody tr").count() == 4, f"{name}: the list of services is gone")
        bad("{at}" not in await card.inner_text(), f"{name}: a time is missing")
        has_parts = name not in ("not-running", "no-word-yet")
        if has_parts:
            bad(not await page.locator(".signal-part").first.is_visible(), f"{name}: the parts show before a tap")
            await card.locator("summary").click()
            bad(await page.locator("div.signal-part").count() == 3, f"{name}: not three parts")
            bad(await page.locator("div.signal-part").last.is_visible(), f"{name}: a tap shows nothing")
        bad(await page.evaluate("document.documentElement.scrollWidth - innerWidth") <= 0, f"{name}: the page is too wide")
        box = await card.bounding_box()
        table = await page.locator("#servicesTable").bounding_box()
        bad(table["x"] + table["width"] <= box["x"] + box["width"], f"{name}: the list of services sticks out of its card")
        bad(box["x"] >= 0 and box["x"] + box["width"] <= (390 if phone else 1440), f"{name}: the card sticks out")
        contrast = await page.evaluate(CONTRAST.replace(".home-note p, .home-note code, .home-note button", "#signalCard p, #signalLine, #signalCard b"))
        bad(contrast >= 4.5, f"{name}: hard to read, contrast {contrast:.1f}")
        await page.wait_for_timeout(300)
        await page.screenshot(path=str(out / f"{label}-{name}.png"), full_page=True)
        if has_parts:
            await card.locator("summary").click()
    await browser.close()
    return fails


async def run(out: Path) -> list[str]:
    from playwright.async_api import async_playwright

    fails: list[str] = []
    async with async_playwright() as p:
        with tempfile.TemporaryDirectory(prefix="signal-health-") as tmp:
            root = Path(tmp)
            (root / "bin").mkdir()
            (root / "state").mkdir()
            runtime = root / "bin/no-such-runtime"           # as start_console calls it
            runtime.write_text(FAKE_PODMAN)
            runtime.chmod(0o755)
            ports = {"status": free_port(), "llama": free_port()}
            serve(fake_status_site([], []), ports["status"])
            serve(fake_llama(), ports["llama"])
            proc, base = start_console(root, "statussite", ports, root / "bin", {
                "ALICE_CONSOLE_PARTS": PARTS, "ALICE_UPDATE_NOTICE": "off", "FAKE_S6": "1",
                "ALICE_CONSOLE_WORKER_STATE_DIR": str(root / "state")})
            try:
                for label, phone, scheme in (("phone-dark", True, "dark"), ("phone-light", True, "light"),
                                             ("desktop-dark", False, "dark"), ("desktop-light", False, "light")):
                    fails += await visit(p, base, root / "state/signal-health.json", out, label, phone, scheme)
            finally:
                proc.kill()
                proc.wait(10)
    return fails


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/signal-shots")
    out = Path(ap.parse_args().out)
    out.mkdir(parents=True, exist_ok=True)
    fails = asyncio.run(run(out))
    print("\n".join(f"FAIL {f}" for f in fails) or "OK")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
