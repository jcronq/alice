#!/usr/bin/env python3
"""Playwright smoke test for alice-console.

Produces the screenshots the spec requires:

  01_login.png        — login form
  02_chat.png         — chat tab after a one-turn exchange
  03_config.png       — config tab, model.yml + hemispheres summary
  04_config_diff.png  — diff preview after a trivial edit
  05_services.png     — services tab
  06_models.png       — models tab
  07_credentials.png  — credentials masked + Change dialog open

Usage:
  python3 verify_playwright.py \
      --base http://127.0.0.1:8089 \
      --password <plaintext-from-init_auth> \
      --out ../screenshots

Env fallbacks:
  ALICE_CONSOLE_BASE        — base URL
  ALICE_CONSOLE_PASSWORD    — login password (plaintext, DO NOT commit)
  ALICE_CONSOLE_SHOTS       — output dir
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

from playwright.async_api import async_playwright


async def run(base: str, password: str, out_dir: Path) -> int:
    out_dir.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"]
        )
        ctx = await browser.new_context(viewport={"width": 1400, "height": 900})
        page = await ctx.new_page()

        # 1. Login page
        await page.goto(f"{base}/login", wait_until="networkidle")
        await page.wait_for_selector("#loginForm", timeout=5000)
        await page.screenshot(path=str(out_dir / "01_login.png"), full_page=True)

        # Login
        await page.fill("#username", "jason")
        await page.fill("#password", password)
        async with page.expect_response(lambda r: r.url.endswith("/login") and r.request.method == "POST"):
            await page.click('.login-form button[type="submit"]')
        await page.wait_for_load_state("networkidle")

        # Should land on / now. If the page auto-redirects via JS, give it a sec.
        await page.wait_for_selector(".tabs", timeout=5000)

        # 2. Chat tab — drive the shared <alice-chat> web component.
        #
        # The composer lives inside the component's shadow DOM, so we
        # reach it via Playwright's shadow-piercing locators. Phase 3
        # retired the inline chat; there is no more #chatForm /
        # #chatInput to target.
        await page.click('.tab[data-tab="chat"]')
        await page.wait_for_selector("alice-chat", timeout=3000)
        chat_textarea = page.locator("alice-chat").locator("textarea")
        await chat_textarea.wait_for(timeout=5000)
        await chat_textarea.fill("What color is a ripe banana?")
        # Submit via the component's own composer form.
        await page.locator("alice-chat").locator(
            'form.chat-composer button[type="submit"]'
        ).click()
        # Give the status-site POST + any immediate echo a chance (we don't
        # block on Alice's reply — can take minutes in prod).
        await page.wait_for_timeout(2500)
        await page.screenshot(path=str(out_dir / "02_chat.png"), full_page=True)

        # 3. Config tab — model.yml
        await page.click('.tab[data-tab="config"]')
        await page.wait_for_selector("#configFileList li", timeout=5000)
        # Click the model.yml row
        await page.click('.config-file-list li:has-text("model.yml")')
        await page.wait_for_function(
            "document.getElementById('configEditor').value.length > 50",
            timeout=5000,
        )
        await page.screenshot(path=str(out_dir / "03_config.png"), full_page=True)

        # 4. Config diff — insert a trivial comment line and preview
        trivial = await page.evaluate(
            "() => { const t=document.getElementById('configEditor'); t.value = '# alice-console diff preview smoke ' + Date.now() + '\\n' + t.value; return true; }"
        )
        assert trivial
        await page.click("#configDiffBtn")
        await page.wait_for_selector("#configDiffBox:not([hidden])", timeout=5000)
        await page.wait_for_timeout(400)
        await page.screenshot(path=str(out_dir / "04_config_diff.png"), full_page=True)

        # 5. Services tab
        await page.click('.tab[data-tab="services"]')
        await page.wait_for_selector("#servicesBody tr", timeout=10000)
        # Let the s6-svstat sweep finish for all services
        await page.wait_for_timeout(1500)
        await page.screenshot(path=str(out_dir / "05_services.png"), full_page=True)

        # 6. Models tab
        await page.click('.tab[data-tab="models"]')
        await page.wait_for_selector(".models-grid", timeout=5000)
        await page.wait_for_timeout(1200)
        await page.screenshot(path=str(out_dir / "06_models.png"), full_page=True)

        # 7. Credentials tab + modal open
        await page.click('.tab[data-tab="credentials"]')
        await page.wait_for_selector("#credsBody tr", timeout=5000)
        # Open Change dialog on the FIRST row (LITELLM_MASTER_KEY).
        await page.click("#credsBody tr:first-child button.btn-link")
        await page.wait_for_selector("#credsModal:not([hidden])", timeout=3000)
        await page.screenshot(path=str(out_dir / "07_credentials.png"), full_page=True)
        # Close without saving
        await page.click("#credsModalCancel")

        await ctx.close()
        await browser.close()

    print(f"Screenshots written to {out_dir}")
    for p in sorted(out_dir.glob("*.png")):
        print(f"  {p.name}  ({p.stat().st_size // 1024} KB)")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=os.environ.get("ALICE_CONSOLE_BASE", "http://127.0.0.1:8089"))
    ap.add_argument("--password", default=os.environ.get("ALICE_CONSOLE_PASSWORD"))
    ap.add_argument("--out", default=os.environ.get("ALICE_CONSOLE_SHOTS", "screenshots"))
    args = ap.parse_args()
    if not args.password:
        print("ERROR: --password or $ALICE_CONSOLE_PASSWORD required", file=sys.stderr)
        return 2
    out = Path(args.out).resolve()
    return asyncio.run(run(args.base, args.password, out))


if __name__ == "__main__":
    sys.exit(main())
