#!/usr/bin/env python3
"""Playwright pass for the Inference tab's slot attribution + Recent
requests table. Read-only: sends NO inference requests, reads no
message content — it only screenshots the tab and checks table shape.

Usage (on the console host):
  ./venv/bin/python scripts/verify_inference_attribution.py \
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


def mint_cookie(auth_file: Path) -> str:
    auth = json.loads(auth_file.read_text())
    k = auth["session_key"]
    key = base64.urlsafe_b64decode(k + "=" * ((-len(k)) % 4))
    payload = {"u": auth["username"], "iat": int(time.time()),
               "exp": int(time.time()) + 600, "nonce": "pw-inf-attr"}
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
    async with async_playwright() as p:
        b = await p.chromium.launch()
        ctx = await b.new_context(viewport={"width": 1600, "height": 1000})
        await ctx.add_cookies([{"name": "alice_console_session", "value": mint_cookie(a.auth),
                                "domain": host, "path": "/"}])
        page = await ctx.new_page()
        await page.goto(f"{a.base}/#inference")
        await open_tab(page, 'inference')
        await page.wait_for_selector(".inf-req-table tbody tr", timeout=20000)
        await page.wait_for_timeout(7000)  # let spend-log refresh + a few polls land
        shot = a.out / f"inf-attribution-{time.strftime('%Y%m%d-%H%M%S')}.png"
        await page.screenshot(path=str(shot), full_page=True)
        headers = await page.eval_on_selector_all(".inf-req-table thead th", "els => els.map(e => e.textContent)")
        widths = await page.eval_on_selector_all(".inf-req-table tbody tr", "els => els.map(e => e.children.length)")
        roles = await page.eval_on_selector_all(".inf-req-role", "els => els.map(e => e.textContent)")
        attrs = await page.eval_on_selector_all(".inf-slot-attr", "els => els.length")
        status = await page.text_content(".inf-req-head span")
        await b.close()
    ok = bool(widths) and all(w == len(headers) or w == 1 for w in widths)
    print(json.dumps({"screenshot": str(shot), "headers": headers, "rows": len(widths),
                      "row_cell_counts_ok": ok, "aux_rows": sum(r.startswith("auxiliary") for r in roles),
                      "grouped_rows": sum(r != "—" for r in roles), "active_slot_attr_lines": attrs,
                      "requests_status": status}, indent=1))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
