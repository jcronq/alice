#!/usr/bin/env python3
"""Playwright pass for the Inference tab's LiteLLM Logs links.

PRIVACY: never loads any LiteLLM page — every request to the LiteLLM
host:port is aborted at the network layer. Checks only link attributes
(href / target / rel), table shape, and that a click copies the request
id (captured by stubbing document.execCommand). Sends no inference.

Usage (on the console host):
  ./venv/bin/python scripts/verify_litellm_links.py \
      --auth ~/.config/alice-console-experimental/auth.json --base http://127.0.0.1:8189
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import hmac
import json
import time
from pathlib import Path

from playwright.async_api import async_playwright

LITELLM_PREFIX = "http://10.20.30.177:4000/"


def mint_cookie(auth_file: Path) -> str:
    auth = json.loads(auth_file.read_text())
    k = auth["session_key"]
    key = base64.urlsafe_b64decode(k + "=" * ((-len(k)) % 4))
    payload = {"u": auth["username"], "iat": int(time.time()),
               "exp": int(time.time()) + 600, "nonce": "pw-litellm-links"}
    body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    b64 = base64.urlsafe_b64encode(body).rstrip(b"=").decode()
    mac = hmac.new(key, b64.encode(), hashlib.sha256).digest()
    return f"{b64}.{base64.urlsafe_b64encode(mac).rstrip(b'=').decode()}"


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--auth", type=Path, default=Path.home() / ".config/alice-console/auth.json")
    ap.add_argument("--base", default="http://127.0.0.1:8089")
    ap.add_argument("--out", type=Path, default=Path(__file__).resolve().parent.parent / "screenshots")
    a = ap.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    host = a.base.split("//", 1)[1].split(":")[0]
    blocked: list[str] = []
    async with async_playwright() as p:
        b = await p.chromium.launch()
        ctx = await b.new_context(viewport={"width": 1600, "height": 1000})

        async def _block(route):
            blocked.append(route.request.url.split("?")[0])
            await route.abort()

        await ctx.route(LITELLM_PREFIX + "**", _block)
        await ctx.add_cookies([{"name": "alice_console_session", "value": mint_cookie(a.auth),
                                "domain": host, "path": "/"}])
        page = await ctx.new_page()
        await page.goto(f"{a.base}/#inference")
        await page.click('button.tab[data-tab="inference"]')
        await page.wait_for_selector(".inf-req-table tbody tr", timeout=20000)
        await page.wait_for_timeout(7000)
        shot = a.out / f"inf-litellm-links-{time.strftime('%Y%m%d-%H%M%S')}.png"
        await page.screenshot(path=str(shot), full_page=True)
        headers = await page.eval_on_selector_all(".inf-req-table thead th", "els => els.map(e => e.textContent)")
        widths = await page.eval_on_selector_all(".inf-req-table tbody tr", "els => els.map(e => e.children.length)")
        links = await page.eval_on_selector_all(
            ".inf-req-table a.inf-litellm-link",
            "els => els.map(e => ({href: e.href, target: e.target, rel: e.rel,"
            " col: e.closest('td').className, rid: e.dataset.requestId}))")
        id_cells = await page.eval_on_selector_all(".inf-req-table td.inf-req-id", "els => els.length")
        slot_matched = await page.eval_on_selector_all(
            ".inf-req-table td.inf-req-slot", "els => els.filter(e => e.textContent.startsWith('#')).length")
        slot_card_links = await page.eval_on_selector_all(".inf-slots a", "els => els.length")
        copied = None
        if links:
            await page.evaluate("""() => { window.__copied = null; const orig = document.execCommand.bind(document);
              document.execCommand = (c, ...r) => { if (c === 'copy') window.__copied = document.activeElement && document.activeElement.value; return true; };
              if (navigator.clipboard) navigator.clipboard.writeText = (t) => { window.__copied = t; return Promise.resolve(); }; }""")
            first = page.locator(".inf-req-table td.inf-req-id a.inf-litellm-link").first
            want = await first.get_attribute("data-request-id")
            try:
                async with ctx.expect_page(timeout=5000) as pop:
                    await first.click()
                popup = await pop.value
                await popup.close()
            except Exception:
                pass
            got = await page.evaluate("() => window.__copied")
            copied = got == want
        await b.close()
    shape_ok = bool(widths) and all(w == len(headers) for w in widths)
    href_ok = bool(links) and all(l["href"].startswith(LITELLM_PREFIX + "ui/") and "page=logs" in l["href"]
                                  and l["target"] == "_blank" and "noopener" in l["rel"] for l in links)
    print(json.dumps({
        "screenshot": str(shot), "headers": headers, "rows": len(widths), "row_cell_counts_ok": shape_ok,
        "request_id_cells": id_cells, "links": len(links),
        "id_links": sum("inf-req-id" in l["col"] for l in links),
        "slot_links": sum("inf-req-slot" in l["col"] for l in links), "slot_matched_cells": slot_matched,
        "hrefs": sorted({l["href"] for l in links}), "href_target_ok": href_ok,
        "slot_card_links": slot_card_links, "click_copied_request_id": copied,
        "litellm_requests_blocked": sorted(set(blocked)),
    }, indent=1))
    return 0 if (shape_ok and href_ok and copied and slot_card_links == 0) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
