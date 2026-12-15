#!/usr/bin/env python3
"""Playwright screenshot pass for the Inference tab.

Takes four screenshots:
  inf-01_idle.png         — both servers up, at least some slots idle
  inf-02_active.png       — after a real prompt is fired at :8033
  inf-03_mixed.png        — multiple states visible across slots
  inf-04_slot_zoom.png    — zoomed-in slot row

Session is minted from ~/.config/alice-console/auth.json; no password
round-trip needed.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import subprocess
import sys
import time
from pathlib import Path

from playwright.async_api import async_playwright

AUTH_FILE = Path.home() / ".config/alice-console/auth.json"
BASE = "http://127.0.0.1:8089"


def mint_cookie() -> str:
    auth = json.loads(AUTH_FILE.read_text())
    key_b64 = auth["session_key"]
    key = base64.urlsafe_b64decode(key_b64 + "=" * ((-len(key_b64)) % 4))
    payload = {
        "u": auth["username"],
        "iat": int(time.time()),
        "exp": int(time.time()) + 3600,
        "nonce": "pw-inf",
    }
    body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    body_b64 = base64.urlsafe_b64encode(body).rstrip(b"=").decode()
    mac = hmac.new(key, body_b64.encode(), hashlib.sha256).digest()
    mac_b64 = base64.urlsafe_b64encode(mac).rstrip(b"=").decode()
    return f"{body_b64}.{mac_b64}"


def fire_llama(port: int, content: str) -> None:
    """Background: hit chat/completions on llama port so a slot engages."""
    body = json.dumps({
        "model": "swift-qwen4-35b-a3b" if port == 8033 else "qwen4-35b-a3b-abliterated-q4",
        "messages": [{"role": "user", "content": content}],
        "max_tokens": 500,
        "stream": False,
    })
    subprocess.Popen(
        [
            "curl", "-s", "--max-time", "60",
            "-X", "POST",
            f"http://127.0.0.1:{port}/v1/chat/completions",
            "-H", "Content-Type: application/json",
            "-d", body,
            "-o", "/dev/null",
        ],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


async def run(out_dir: Path) -> int:
    out_dir.mkdir(parents=True, exist_ok=True)
    cookie = mint_cookie()
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"]
        )
        ctx = await browser.new_context(viewport={"width": 1440, "height": 900})
        # Preload session cookie so / doesn't bounce to /login.
        await ctx.add_cookies([{
            "name": "alice_console_session",
            "value": cookie,
            "domain": "127.0.0.1",
            "path": "/",
            "httpOnly": False,
            "secure": False,
        }])
        page = await ctx.new_page()

        # Go directly to #inference.
        await page.goto(f"{BASE}/#inference", wait_until="networkidle")
        await page.wait_for_selector(".inf-servers", timeout=5000)
        # Give the poller two cycles (~4s) to populate snapshot + sparkline.
        await page.wait_for_timeout(5000)

        # 1. Idle-ish state (whatever is current — label it).
        await page.screenshot(path=str(out_dir / "inf-01_idle.png"), full_page=True)

        # 2. Fire a long request at :8033 to force a generating slot there.
        fire_llama(8033, "count slowly to 100 pineapple gramophone surveillance")
        # Give the slot time to start decoding (prompt processing is quick on
        # 70-token prompts, and we want tok/s to have populated).
        await page.wait_for_timeout(5000)
        await page.screenshot(path=str(out_dir / "inf-02_active.png"), full_page=True)

        # 3. Mixed state — also push :8034 (q4base probably still has prod
        # traffic making it generate). Fire a long second request against
        # :8033 to drive slot #1 into prompt_processing while slot #0 is
        # still generating.
        fire_llama(8033, "give me a long detailed haiku about " + ("rain " * 80))
        await page.wait_for_timeout(2500)
        await page.screenshot(path=str(out_dir / "inf-03_mixed.png"), full_page=True)

        # 4. Zoomed-in slot row — crop the first non-idle slot.
        card = page.locator(".inf-card").first
        await card.scroll_into_view_if_needed()
        box = await card.bounding_box()
        if box:
            # Clip to the card (header + first couple slots).
            clip = {
                "x": max(0, box["x"] - 4),
                "y": max(0, box["y"] - 4),
                "width": min(1440, box["width"] + 8),
                "height": min(600, box["height"] + 8),
            }
            await page.screenshot(path=str(out_dir / "inf-04_slot_zoom.png"), clip=clip)
        else:
            await page.screenshot(path=str(out_dir / "inf-04_slot_zoom.png"))

        await ctx.close()
        await browser.close()

    print(f"Screenshots: {out_dir}")
    for p_ in sorted(out_dir.glob("inf-*.png")):
        print(f"  {p_.name}  ({p_.stat().st_size // 1024} KB)")
    return 0


if __name__ == "__main__":
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("/tmp/alice-console-inf-shots")
    sys.exit(asyncio.run(run(out)))
