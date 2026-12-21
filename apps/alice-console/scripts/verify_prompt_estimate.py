#!/usr/bin/env python3
"""Playwright pass: Inference tab prompt-processing total estimate.

PRIVACY: metadata only. LiteLLM is blocked at the network layer, no
inference is sent, and the only text read back is the numeric prompt
progress-bar label of slots in the prompt_processing state.

Samples the label of every prompt-processing slot for --samples × --every
seconds and checks the estimated total holds steady (within --tol once
the "~" marker drops) while the processed count grows. Screenshots the
Inference tab at the end.

Usage (on the console host):
  ./venv/bin/python scripts/verify_prompt_estimate.py \
      --auth ~/.config/alice-console-experimental/auth.json \
      --base http://127.0.0.1:8189 --out /tmp/console-pp-estimate
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
from pathlib import Path

from playwright.async_api import async_playwright

from verify_mobile import LITELLM_PREFIX, mint_cookie
from _nav import open_tab  # noqa: E402

LABEL_RE = re.compile(
    r"^(?P<done>[\d,]+) / (?P<approx>~?)(?P<total>[\d,]+) tokens \((?P<pct>\d+)%\)(?: · ETA (?P<eta>.+))?$"
)
READ_JS = """() => [...document.querySelectorAll('[data-panel="inference"] .inf-card')].flatMap(card =>
  [...card.querySelectorAll('.inf-slot.inf-slot-prompt_processing')].map(s => ({
    port: (card.textContent.match(/:(\\d{4,5})/) || [])[1] || null,
    slot: (s.querySelector('.inf-slot-id') || {}).textContent || null,
    task: (s.querySelector('.inf-slot-task') || {}).textContent || null,
    label: (s.querySelector('.inf-bar-row .inf-bar-label') || {}).textContent || null,
  })))"""


def _int(s: str) -> int:
    return int(s.replace(",", ""))


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--auth", type=Path, default=Path.home() / ".config/alice-console/auth.json")
    ap.add_argument("--base", default="http://127.0.0.1:8089")
    ap.add_argument("--out", type=Path, default=Path("/tmp/console-pp-estimate"))
    ap.add_argument("--samples", type=int, default=12)
    ap.add_argument("--every", type=float, default=5.0)
    ap.add_argument("--tol", type=float, default=0.03)
    a = ap.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    host = a.base.split("//", 1)[1].split(":")[0]
    series: dict[str, list[dict]] = {}
    async with async_playwright() as p:
        b = await p.chromium.launch()
        ctx = await b.new_context(viewport={"width": 1440, "height": 1100})

        async def _block(route):
            await route.abort()

        await ctx.route(LITELLM_PREFIX + "**", _block)
        await ctx.add_cookies([{"name": "alice_console_session", "value": mint_cookie(a.auth),
                                "domain": host, "path": "/"}])
        page = await ctx.new_page()
        await page.goto(a.base + "/", wait_until="domcontentloaded")
        await open_tab(page, 'inference')
        await page.wait_for_selector(".inf-slot", timeout=20000)
        for i in range(a.samples):
            for r in await page.evaluate(READ_JS):
                key = f":{r['port']} {r['slot']} {r['task']}"
                series.setdefault(key, []).append({"i": i, "label": r["label"]})
            if i == a.samples - 1 or i == a.samples // 2:
                await page.screenshot(path=str(a.out / f"inference-{i:02d}.png"), full_page=True)
            await asyncio.sleep(a.every)
        await b.close()
    ok = True
    report = {}
    for key, pts in series.items():
        parsed = [m.groupdict() for m in (LABEL_RE.match(p["label"] or "") for p in pts) if m]
        firm = [x for x in parsed if not x["approx"]]
        totals = [_int(x["total"]) for x in firm]
        dones = [_int(x["done"]) for x in parsed]
        spread = (max(totals) - min(totals)) / max(totals) if totals else None
        rep = {"samples": len(pts), "parsed": len(parsed), "firm": len(firm),
               "total_min": min(totals) if totals else None, "total_max": max(totals) if totals else None,
               "spread": round(spread, 4) if spread is not None else None,
               "done_first": dones[0] if dones else None, "done_last": dones[-1] if dones else None,
               "first_label": pts[0]["label"], "last_label": pts[-1]["label"]}
        if len(firm) >= 3:
            if spread is not None and spread > a.tol:
                ok = False
                rep["fail"] = "estimated total not stable"
            if dones and dones[-1] <= dones[0]:
                ok = False
                rep["fail"] = "processed count did not grow"
        report[key] = rep
    print(json.dumps(report, indent=1))
    if not report:
        print("no prompt-processing slot observed — rerun when traffic is in flight")
        return 2
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
