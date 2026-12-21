#!/usr/bin/env python3
"""Playwright pass for the Inference tab's LiteLLM Logs links.

PRIVACY: never loads any LiteLLM page — every request to the LiteLLM
host:port is aborted at the network layer. Checks only link attributes
(href / target / rel) on the Recent requests table AND every slot tile,
table shape, and that a click copies the request id (captured by stubbing document.execCommand). Sends no inference.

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
from _nav import open_tab  # noqa: E402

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
        await open_tab(page, 'inference')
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
        # Slot tiles: every tile with a task line (in-flight or last
        # finished) must carry exactly one LiteLLM Logs link.
        tiles = await page.eval_on_selector_all(
            ".inf-slots .inf-slot",
            "els => els.map(e => { const a = e.querySelectorAll('a.inf-litellm-link');"
            " const r = a[0] ? a[0].getBoundingClientRect() : null;"
            " return {attr: !!e.querySelector('.inf-slot-attr'), last: !!e.querySelector('.inf-slot-last'),"
            " n: a.length, href: a[0] ? a[0].href : null, target: a[0] ? a[0].target : null,"
            " rel: a[0] ? a[0].rel : null, rid: a[0] ? (a[0].dataset.requestId || null) : null,"
            " note: (e.querySelector('.inf-slot-link-note') || {}).textContent || null,"
            " h: r ? r.height : null}; })")
        slot_card_links = sum(t["n"] for t in tiles)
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
        slot_copied = None
        matched_tile = page.locator(".inf-slots a.inf-litellm-link[data-request-id]").first
        if await matched_tile.count():
            want = await matched_tile.get_attribute("data-request-id")
            await page.evaluate("() => { window.__copied = null; }")
            try:
                async with ctx.expect_page(timeout=5000) as pop:
                    await matched_tile.click()
                await (await pop.value).close()
            except Exception:
                pass
            slot_copied = (await page.evaluate("() => window.__copied")) == want
        await b.close()
    tiles_with_task = [t for t in tiles if t["attr"]]
    slot_tiles_ok = all(
        t["n"] == 1 and t["href"].startswith(LITELLM_PREFIX + "ui/") and "page=logs" in t["href"]
        and t["target"] == "_blank" and "noopener" in t["rel"] and (t["rid"] or t["note"])
        for t in tiles_with_task) and slot_card_links == len(tiles_with_task)
    shape_ok = bool(widths) and all(w == len(headers) for w in widths)
    href_ok = bool(links) and all(l["href"].startswith(LITELLM_PREFIX + "ui/") and "page=logs" in l["href"]
                                  and l["target"] == "_blank" and "noopener" in l["rel"] for l in links)
    print(json.dumps({
        "screenshot": str(shot), "headers": headers, "rows": len(widths), "row_cell_counts_ok": shape_ok,
        "request_id_cells": id_cells, "links": len(links),
        "id_links": sum("inf-req-id" in l["col"] for l in links),
        "slot_links": sum("inf-req-slot" in l["col"] for l in links), "slot_matched_cells": slot_matched,
        "hrefs": sorted({l["href"] for l in links}), "href_target_ok": href_ok,
        "slot_tiles": len(tiles), "slot_tiles_with_task": len(tiles_with_task),
        "slot_tiles_last_finished": sum(t["last"] for t in tiles),
        "slot_card_links": slot_card_links,
        "slot_links_with_request_id": sum(bool(t["rid"]) for t in tiles),
        "slot_link_notes": sorted({t["note"] for t in tiles if t["note"]}),
        "slot_link_heights": sorted({round(t["h"]) for t in tiles if t["h"]}),
        "slot_tiles_ok": slot_tiles_ok, "slot_click_copied_request_id": slot_copied,
        "click_copied_request_id": copied,
        "litellm_requests_blocked": sorted(set(blocked)),
    }, indent=1))
    return 0 if (shape_ok and href_ok and copied and slot_tiles_ok and slot_copied is not False) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
