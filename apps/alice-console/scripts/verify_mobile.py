#!/usr/bin/env python3
"""Playwright mobile-layout pass for the alice-console Inference tab.

PRIVACY: metadata only. Every request to the LiteLLM host and to the
alice-llm-proxy viewer is aborted at the network layer (neither page is
ever loaded) and no inference is
sent. Checks layout geometry only: horizontal overflow, request-card
field completeness, tap-target sizes, and desktop table shape.

Usage (on the console host):
  ./venv/bin/python scripts/verify_mobile.py \
      --auth ~/.config/alice-console-experimental/auth.json \
      --base http://127.0.0.1:8189 --out /tmp/console-mobile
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
# alice-llm-proxy: its /requests/<id> viewer shows prompts — never load it.
PROXY_PREFIX = "http://10.20.30.177:4100/"
VIEWPORTS = [("390x844", 390, 844, True), ("360x800", 360, 800, True),
             ("1440x900", 1440, 900, False)]
# Fields every stacked request card must carry (data-label on each td).
CARD_FIELDS = ["Time (ET)", "Model", "Client", "Prompt tok", "Completion tok",
               "Duration", "Role", "Concurrent", "Slot", "Request ID"]


def mint_cookie(auth_file: Path) -> str:
    auth = json.loads(auth_file.read_text())
    k = auth["session_key"]
    key = base64.urlsafe_b64decode(k + "=" * ((-len(k)) % 4))
    payload = {"u": auth["username"], "iat": int(time.time()),
               "exp": int(time.time()) + 600, "nonce": "pw-mobile"}
    body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    b64 = base64.urlsafe_b64encode(body).rstrip(b"=").decode()
    mac = hmac.new(key, b64.encode(), hashlib.sha256).digest()
    return f"{b64}.{base64.urlsafe_b64encode(mac).rstrip(b'=').decode()}"


GEOMETRY_JS = """(fields) => {
  const vw = window.innerWidth;
  const out = { vw, scrollWidth: document.documentElement.scrollWidth,
                bodyScrollWidth: document.body.scrollWidth, overflowers: [],
                cards: 0, cardProblems: [], smallTaps: [], tableDisplay: null,
                theadVisible: null, slots: 0, slotCols: [] };
  const panel = document.querySelector('[data-panel="inference"]');
  for (const e of panel.querySelectorAll('*')) {
    const r = e.getBoundingClientRect();
    if (r.width === 0 || r.height === 0) continue;
    // ignore content inside a deliberate horizontal scroll container
    let p = e.parentElement, inScroll = false;
    while (p && p !== panel) {
      const ox = getComputedStyle(p).overflowX;
      if (ox === 'auto' || ox === 'scroll' || ox === 'hidden') { inScroll = true; break; }
      p = p.parentElement;
    }
    if (!inScroll && r.right > vw + 0.5)
      out.overflowers.push(`${e.tagName.toLowerCase()}.${[...e.classList].join('.')} right=${Math.round(r.right)}`);
  }
  out.overflowers = out.overflowers.slice(0, 15);
  const table = panel.querySelector('.inf-req-table');
  if (table) {
    out.tableDisplay = getComputedStyle(table).display;
    const th = table.querySelector('thead');
    out.theadVisible = th ? th.getBoundingClientRect().height > 0 : null;
  }
  const rows = panel.querySelectorAll('.inf-req-table tbody tr.inf-req-row');
  out.cards = rows.length;
  rows.forEach((tr, i) => {
    const tds = [...tr.querySelectorAll('td')];
    const labels = tds.map(td => td.getAttribute('data-label'));
    const missing = fields.filter(f => !labels.includes(f));
    const hidden = tds.filter(td => td.getBoundingClientRect().height === 0)
                      .map(td => td.getAttribute('data-label'));
    const empty = tds.filter(td => !td.textContent.trim()).map(td => td.getAttribute('data-label'));
    if (missing.length || hidden.length || empty.length)
      out.cardProblems.push({ i, missing, hidden, empty });
  });
  for (const a of panel.querySelectorAll('a, button, label.inf-pause, input[type=checkbox]')) {
    const r = a.getBoundingClientRect();
    if (r.width === 0) continue;
    const lab = a.closest('label');  // a checkbox's tap target is its label
    if (lab && lab !== a && lab.getBoundingClientRect().height >= 40) continue;
    if (r.height < 40) out.smallTaps.push(`${a.tagName.toLowerCase()}.${[...a.classList].join('.')} h=${Math.round(r.height)}`);
  }
  for (const t of document.querySelectorAll('#bottomBar .bb-item, #profileBtn')) {
    const r = t.getBoundingClientRect();
    if (r.width === 0) continue;
    if (r.height < 40) out.smallTaps.push(`nav ${t.textContent.trim()} h=${Math.round(r.height)}`);
  }
  out.smallTaps = [...new Set(out.smallTaps)].slice(0, 20);
  const slots = panel.querySelectorAll('.inf-slot');
  out.slots = slots.length;
  slots.forEach(s => out.slotCols.push(getComputedStyle(s).gridTemplateColumns));
  out.slotCols = [...new Set(out.slotCols)];
  out.links = panel.querySelectorAll('a.inf-litellm-link, a.inf-proxy-link').length;
  return out;
}"""


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--auth", type=Path, default=Path.home() / ".config/alice-console/auth.json")
    ap.add_argument("--base", default="http://127.0.0.1:8089")
    ap.add_argument("--out", type=Path, default=Path("/tmp/console-mobile"))
    ap.add_argument("--tag", default="")
    a = ap.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    host = a.base.split("//", 1)[1].split(":")[0]
    failures: list[str] = []
    async with async_playwright() as p:
        b = await p.chromium.launch()
        for name, w, h, mobile in VIEWPORTS:
            ctx = await b.new_context(viewport={"width": w, "height": h},
                                      is_mobile=mobile, has_touch=mobile,
                                      device_scale_factor=2 if mobile else 1)

            async def _block(route):
                await route.abort()

            await ctx.route(LITELLM_PREFIX + "**", _block)
            await ctx.route(PROXY_PREFIX + "**", _block)
            await ctx.add_cookies([{"name": "alice_console_session", "value": mint_cookie(a.auth),
                                    "domain": host, "path": "/"}])
            page = await ctx.new_page()
            await page.goto(a.base + "/", wait_until="domcontentloaded")
            await page.wait_for_selector("#profileBtn")
            try:  # a real tap (avatar → System → Inference) — fails if anything covers it
                await open_tab(page, 'inference')
            except Exception:
                failures.append(f"{name}: Inference tab not tappable (covered)")
                await page.evaluate("window.consoleActivateTab('inference')")
            try:
                await page.wait_for_selector(".inf-req-table tbody tr.inf-req-row", timeout=20000)
            except Exception:
                failures.append(f"{name}: no request rows rendered")
            await page.wait_for_timeout(1500)
            g = await page.evaluate(GEOMETRY_JS, CARD_FIELDS)
            # Mobile Chrome widens the layout viewport to fit overflowing
            # content (innerWidth grows), so compare against the device width.
            if g["vw"] != w:
                failures.append(f"{name}: layout viewport widened to {g['vw']} (content overflow)")
                g["vw"] = w
            shot = a.out / f"inference-{name}{a.tag}.png"
            await page.screenshot(path=str(shot), full_page=True)
            print(f"[{name}] scrollWidth={g['scrollWidth']} vw={g['vw']} cards={g['cards']} "
                  f"links={g['links']} table={g['tableDisplay']} thead={g['theadVisible']} "
                  f"slots={g['slots']} slotCols={g['slotCols']} -> {shot}")
            if g["scrollWidth"] > g["vw"] or g["bodyScrollWidth"] > g["vw"]:
                failures.append(f"{name}: horizontal overflow {g['scrollWidth']}>{g['vw']}")
            if g["overflowers"]:
                print(f"  overflowers: {g['overflowers']}")
                failures.append(f"{name}: {len(g['overflowers'])} elements past viewport")
            if mobile:
                if g["cardProblems"]:
                    print(f"  card problems: {g['cardProblems'][:5]}")
                    failures.append(f"{name}: {len(g['cardProblems'])} cards incomplete")
                if g["smallTaps"]:
                    print(f"  small taps: {g['smallTaps']}")
                    failures.append(f"{name}: tap targets <40px")
                if g["tableDisplay"] == "table" or g["theadVisible"]:
                    failures.append(f"{name}: request table not stacked")
            else:
                if g["tableDisplay"] != "table" or not g["theadVisible"]:
                    failures.append(f"{name}: desktop table layout changed")
            await ctx.close()
        await b.close()
    for f in failures:
        print("FAIL", f)
    print("OK" if not failures else f"{len(failures)} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
