#!/usr/bin/env python3
"""Playwright pass for the Inference tab's KV & prompt-cache panel.

PRIVACY: metadata only. LiteLLM UI requests are aborted (never loaded),
no inference is sent, and the only data read is the console's own
numeric /api/inference/cache payload plus llama-server /slots integer
fields (strings dropped on read).

Checks: panel renders for each server, three views present, numbers in
the panel agree with a direct /slots read (pool size, slot count, busy
slot held tokens within tolerance), and screenshots at 1440 + 390.
Overflow / tap-size checks live in verify_mobile.py (it scans the whole
Inference tab, this panel included).

Usage (on the console host):
  ./venv/bin/python scripts/verify_cache_panel.py \
      --auth ~/.config/alice-console-experimental/auth.json \
      --base http://127.0.0.1:8189 --llama-host 10.20.30.177 --out /tmp/console-cache
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import urllib.request
from pathlib import Path

from playwright.async_api import async_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_mobile import LITELLM_PREFIX, mint_cookie  # noqa: E402
from _nav import open_tab  # noqa: E402

VIEWPORTS = [("1440x900", 1440, 900, False), ("390x844", 390, 844, True)]


def slots_numeric(host: str, port: int) -> list[dict[str, int]]:
    with urllib.request.urlopen(f"http://{host}:{port}/slots", timeout=3) as r:
        raw = json.load(r)
    keep = ("id", "n_ctx", "id_task", "n_prompt_tokens", "n_prompt_tokens_cache", "n_prompt_tokens_processed")
    out = []
    for s in raw:
        row = {k: s.get(k) for k in keep if isinstance(s.get(k), int) and not isinstance(s.get(k), bool)}
        row["is_processing"] = bool(s.get("is_processing"))
        nt = s.get("next_token")
        nt = nt[0] if isinstance(nt, list) and nt else nt
        row["n_decoded"] = int((nt or {}).get("n_decoded") or 0)
        out.append(row)
    return out


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--auth", type=Path, default=Path.home() / ".config/alice-console/auth.json")
    ap.add_argument("--base", default="http://127.0.0.1:8089")
    ap.add_argument("--llama-host", default="127.0.0.1")
    ap.add_argument("--out", type=Path, default=Path("/tmp/console-cache"))
    a = ap.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    host = a.base.split("//", 1)[1].split(":")[0]
    failures: list[str] = []
    async with async_playwright() as p:
        b = await p.chromium.launch()
        for name, w, hgt, mobile in VIEWPORTS:
            ctx = await b.new_context(viewport={"width": w, "height": hgt}, is_mobile=mobile,
                                      has_touch=mobile, device_scale_factor=2 if mobile else 1)

            async def _block(route):
                await route.abort()

            await ctx.route(LITELLM_PREFIX + "**", _block)
            await ctx.add_cookies([{"name": "alice_console_session", "value": mint_cookie(a.auth),
                                    "domain": host, "path": "/"}])
            page = await ctx.new_page()
            await page.goto(a.base + "/#inference", wait_until="domcontentloaded")
            await open_tab(page, 'inference')
            try:
                await page.wait_for_selector("#infCachePanel .icache-server", timeout=20000)
            except Exception:
                failures.append(f"{name}: cache panel did not render")
            await page.wait_for_timeout(5000)
            data = await page.evaluate(
                "async () => (await fetch('/api/inference/cache', {credentials: 'same-origin'})).json()")
            dom = await page.evaluate("""() => [...document.querySelectorAll('#infCachePanel .icache-server')].map(s => ({
                blocks: s.querySelectorAll('.icache-block').length,
                segs: s.querySelectorAll('.icache-occ-seg').length,
                slotRows: s.querySelectorAll('.icache-slot-row').length,
                strip: s.querySelectorAll('.icache-hm-row').length,
                bigMiss: s.querySelectorAll('.icache-hm-row.big-miss').length,
            }))""")
            for srv, d in zip(data["servers"], dom):
                live = slots_numeric(a.llama_host, srv["port"])
                print(f"[{name}] {srv['name']}:{srv['port']} pool={srv['pool_tokens']} used={srv['used_tokens']} "
                      f"slots={[(s['id'], s['state'], s['held_tokens']) for s in srv['slots']]} "
                      f"tasks={len(srv['tasks'])} bigMiss={d['bigMiss']} dom={d}")
                print(f"    /slots: {[(s['id'], s['is_processing'], s.get('n_prompt_tokens'), s.get('n_prompt_tokens_cache'), s['n_decoded']) for s in live]}")
                if d["blocks"] != 3:
                    failures.append(f"{name}: {srv['name']} has {d['blocks']} views, want 3")
                if srv["pool_tokens"] != max((s.get("n_ctx") or 0) for s in live):
                    failures.append(f"{name}: pool {srv['pool_tokens']} != /slots n_ctx")
                if len(srv["slots"]) != len(live) or d["slotRows"] != len(live):
                    failures.append(f"{name}: slot count mismatch vs /slots")
                for s, ls in zip(srv["slots"], live):
                    if s["state"] == "idle" and not ls["is_processing"] and s["held_tokens"] != ls.get("n_prompt_tokens"):
                        failures.append(f"{name}: idle slot {s['id']} held {s['held_tokens']} != /slots {ls.get('n_prompt_tokens')}")
                    if s["state"] == "generating" and ls["is_processing"] and ls["n_decoded"]:
                        # Generation moves on between the two reads — allow a few seconds of tokens.
                        if abs(s["held_tokens"] - ls["n_prompt_tokens"]) > 600:
                            failures.append(f"{name}: slot {s['id']} held {s['held_tokens']} vs /slots {ls['n_prompt_tokens']}")
                for t in srv["tasks"]:
                    if t["exact"] and t["cached"] + t["reprocessed"] != t["total"]:
                        failures.append(f"{name}: task {t['task']} split doesn't add up")
                    want = bool(t["total"] and t["total"] > 20000 and t["cached"] is not None and t["cached"] < 0.5 * t["total"])
                    if want != t["big_miss"]:
                        failures.append(f"{name}: task {t['task']} big_miss flag wrong")
            await page.screenshot(path=str(a.out / f"cache-{name}-full.png"), full_page=True)
            panel = await page.query_selector("#infCachePanel")
            if panel:
                await panel.screenshot(path=str(a.out / f"cache-{name}-panel.png"))
            await ctx.close()
        await b.close()
    for f in failures:
        print("FAIL", f)
    print("OK" if not failures else f"{len(failures)} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
