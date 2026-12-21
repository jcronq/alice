#!/usr/bin/env python3
"""Playwright pass: Config tab model picker only offers pi-registered models.

Regression for 2026-12-21: the thinking card (harness/backend pi) offered
``llm-proxy/swift-qwen4-35b-a3b-q5`` straight from alice-llm-proxy's live
``/v1/models`` although pi-models.json didn't register it; picking it made
every thinking wake crash. Everything here is local + fake (no live Alice,
no live LLM): a fake alice-llm-proxy ``/v1/models`` listing one registered
and one unregistered model, and a local console on a temp ALICE_MIND.

Checks:
  * the thinking card's unregistered option is disabled + labelled
  * POST apply-hemisphere with the unregistered model is rejected and
    model.yml is untouched; a registered model applies
Screenshots: ``config.png`` (full page) + ``thinking-card.png`` (the open
model <select>'s options, rendered as a list).

  python3 scripts/verify_config_pi_models.py --out /tmp/pi-model-shots
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
import textwrap
from pathlib import Path

from fastapi import FastAPI

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _nav import open_tab  # noqa: E402
from verify_local_backends import (  # noqa: E402
    PASSWORD, fake_llama, fake_status_site, free_port, serve, start_console)

REGISTERED = "llm-proxy/qwen-registered"
UNREGISTERED = "llm-proxy/swift-qwen4-35b-a3b-q5"


def fake_proxy() -> FastAPI:
    app = FastAPI()

    @app.get("/v1/models")
    async def models():
        return {"data": [{"id": "qwen-registered"}, {"id": "swift-qwen4-35b-a3b-q5"}]}

    return app


async def run(base: str, mind: Path, out: Path) -> list[str]:
    from playwright.async_api import async_playwright

    fails: list[str] = []
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        ctx = await browser.new_context(viewport={"width": 1400, "height": 1000})
        page = await ctx.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        await page.goto(f"{base}/login")
        await page.fill("#username", "jason")
        await page.fill("#password", PASSWORD)
        await page.click('.login-form button[type="submit"]')
        await page.wait_for_selector("#profileBtn", timeout=10000)
        await open_tab(page, "config")
        sel = page.locator('[data-hemi="thinking"] select[data-field="model"]')
        await sel.wait_for(timeout=10000)
        await page.wait_for_function(
            """() => { const s = document.querySelector('[data-hemi="thinking"] select[data-field="model"]');
                       return s && !s.disabled; }""", timeout=10000)
        await page.screenshot(path=str(out / "config.png"), full_page=True)
        opts = await sel.evaluate(
            "s => [...s.options].map(o => ({v: o.value, t: o.textContent, d: o.disabled}))")
        # A <select>'s popup isn't in screenshots; render its options as a
        # size=N list box so the shot shows what the user would see.
        await sel.evaluate("s => { s.size = s.options.length + s.querySelectorAll('optgroup').length; }")
        await page.locator('[data-hemi="thinking"]').screenshot(path=str(out / "thinking-card.png"))
        print(json.dumps(opts, indent=1))
        un = [o for o in opts if o["v"] == UNREGISTERED]
        if not un or not un[0]["d"]:
            fails.append(f"{UNREGISTERED} offered as selectable: {un}")
        reg = [o for o in opts if o["v"] == REGISTERED]
        if not reg or reg[0]["d"]:
            fails.append(f"{REGISTERED} missing or disabled: {reg}")

        before = (mind / "config/model.yml").read_text()
        r = await page.request.post(f"{base}/api/config/model-yml/apply-hemisphere", data={
            "hemisphere": "thinking", "data": {"harness": "pi", "backend": "pi", "model": UNREGISTERED}})
        body = await r.json()
        print("apply unregistered →", r.status, body)
        if body.get("ok") or (mind / "config/model.yml").read_text() != before:
            fails.append(f"unregistered apply was not rejected: {body}")
        r = await page.request.post(f"{base}/api/config/model-yml/apply-hemisphere", data={
            "hemisphere": "thinking", "data": {"harness": "pi", "backend": "pi", "model": REGISTERED}})
        body = await r.json()
        print("apply registered →", r.status, body.get("ok"), body.get("error"))
        if not body.get("ok"):
            fails.append(f"registered apply failed: {body}")
        if errors:
            fails.append(f"page errors: {errors}")
        await browser.close()
    return fails


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/pi-model-shots")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    ports = {"status": free_port(), "llama": free_port(), "proxy": free_port()}
    assert serve(fake_status_site([], []), ports["status"])
    assert serve(fake_llama(), ports["llama"])
    assert serve(fake_proxy(), ports["proxy"])
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        bindir = root / "bin"
        bindir.mkdir()
        proc, base = start_console(root, "statussite", ports, bindir, extra_env={
            "ALICE_CONSOLE_LLM_PROXY_URL": f"http://127.0.0.1:{ports['proxy']}"})
        mind = root / "mind"
        (mind / "config/model.yml").write_text(textwrap.dedent(f"""\
            speaking:
              harness: claude-code
              backend: subscription
              model: claude-opus-5-5
            thinking:
              harness: pi
              backend: pi
              model: {REGISTERED}
            """))
        (mind / "config/pi-models.json").write_text(json.dumps(
            {"providers": {"llm-proxy": {"baseUrl": "http://x/v1", "api": "openai-completions",
                                         "models": [{"id": "qwen-registered"}]}}}))
        try:
            fails = asyncio.run(run(base, mind, out))
        finally:
            proc.terminate()
            proc.wait(10)
    for f in fails:
        print("FAIL", f)
    print(f"screenshots: {out}")
    print("OK" if not fails else f"{len(fails)} failure(s)")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
