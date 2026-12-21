#!/usr/bin/env python3
"""Playwright pass: Config → Providers (pi-models.json) editor, LOCAL only.

Starts this tree's console on loopback with a TEMP root (fake HOME, fake
ALICE_MIND holding a synthetic pi-models.json, fake status-site/llama —
see verify_local_backends.py). Never touches a live console or a live
Bazzite/aimax config.

Per viewport (iPhone 390×844, iPad portrait 820×1180, iPad landscape
1180×820, desktop 1440×900):
  * full-page screenshots: default, help open, cost group expanded
  * layout: no page-level horizontal overflow; ID / display name values
    are fully visible (input not clipping its value); numbers show
    thousands separators; phone = stacked single-column cards with
    labels, wide = table header row
  * neighbours intact: provider header, Base URL / API rows, Apply button
    and the config sub-tab strip are inside the viewport, non-overlapping
  * touch: interactive targets ≥ 44 px, input font ≥ 16 px (no iOS zoom)
  * help: hidden by default; tap ⓘ toggles it (touch), hover shows /
    leave hides (desktop); the popover stays inside the viewport
Desktop also drives the round trip through the real UI: Apply with no
edits leaves the file byte-identical; edit max output "16384" + toggle
image → exactly those two keys change.

  python3 apps/alice-console/scripts/verify_pi_models_editor.py --out /tmp/pi-models-shots

Exit 0 = all checks passed.
"""
from __future__ import annotations

import argparse
import asyncio
import copy
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify_local_backends as vlb  # noqa: E402
from _nav import open_tab  # noqa: E402

SYNTHETIC = {
    "providers": {
        "llm-proxy": {
            "baseUrl": "http://alice-llm-proxy:4100/v1",
            "api": "openai-completions",
            "apiKey": "sk-synthetic-not-a-key",
            "models": [
                {"id": "qwen-local", "name": "Qwen4 35B A3B (swift, q5)",
                 "reasoning": True, "input": ["text", "image"],
                 "contextWindow": 262144, "maxTokens": 32768,
                 "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
                 "compat": {"thinkingFormat": "qwen-chat-template"}},
                {"id": "qwen4-35b-a3b-abliterated", "name": "Qwen4 35B A3B abliterated",
                 "reasoning": True, "input": ["text"],
                 "contextWindow": 131072, "maxTokens": 16384,
                 "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0}},
            ],
        },
        "openrouter": {
            "baseUrl": "https://openrouter.ai/api/v1",
            "api": "openai-completions",
            "models": [
                {"id": "anthropic/claude-sonnet-4", "name": "Claude Sonnet 4 (OpenRouter)",
                 "reasoning": True, "input": ["text", "image"],
                 "contextWindow": 1000000, "maxTokens": 64000,
                 "cost": {"input": 3, "output": 15, "cacheRead": 0.3, "cacheWrite": 3.75}},
            ],
        },
    },
}

VIEWPORTS = [
    # name, width, height, touch
    ("iphone", 390, 844, True),
    ("ipad-portrait", 820, 1180, True),
    ("ipad-landscape", 1180, 820, True),
    ("desktop", 1440, 900, False),
]

GEOMETRY_JS = """(touch) => {
  const vw = document.documentElement.clientWidth;
  const sec = document.querySelector('.config-section[data-section="providers"]');
  const out = { vw, scrollWidth: document.documentElement.scrollWidth, clipped: [],
                fmt: [], small: [], smallFont: [], overlaps: [], offscreen: [],
                headVisible: false, labelsVisible: 0, models: 0, narrowFields: [] };
  const vis = (e) => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const head = sec.querySelector('.pm-head');
  out.headVisible = !!head && vis(head);
  out.models = sec.querySelectorAll('.pm-model').length;
  for (const lab of sec.querySelectorAll('.pm-model .pm-label')) if (vis(lab)) out.labelsVisible++;
  for (const inp of sec.querySelectorAll('.pm-model input[data-field="id"], .pm-model input[data-field="name"]')) {
    if (inp.scrollWidth > inp.clientWidth + 1) out.clipped.push(`${inp.dataset.field}=${inp.value} (${inp.clientWidth}/${inp.scrollWidth})`);
  }
  for (const inp of sec.querySelectorAll('.pm-model input[data-field="contextWindow"], .pm-model input[data-field="maxTokens"]')) {
    out.fmt.push(inp.value);
    if (inp.scrollWidth > inp.clientWidth + 1) out.clipped.push(`${inp.dataset.field}=${inp.value}`);
  }
  // phone: every primary field spans (nearly) the full card width
  for (const card of sec.querySelectorAll('.pm-model')) {
    const cs = getComputedStyle(card);
    const cw = card.clientWidth - parseFloat(cs.paddingLeft) - parseFloat(cs.paddingRight);
    for (const f of card.querySelectorAll('.pm-f-id, .pm-f-name, .pm-f-contextWindow, .pm-f-maxTokens')) {
      out.narrowFields.push(f.getBoundingClientRect().width / cw);
    }
  }
  if (touch) {
    const sel = '.pm-model input:not([type=checkbox]), .help-btn, .pm-check, .pm-cost > summary, .pm-remove, .pm-add, .pm-apply';
    for (const e of sec.querySelectorAll(sel)) {
      if (!vis(e)) continue;
      const r = e.getBoundingClientRect();
      if (r.height < 43.5 || r.width < 43.5) out.small.push(`${e.className || e.tagName}:${Math.round(r.width)}x${Math.round(r.height)}`);
    }
    for (const e of sec.querySelectorAll('.pm-model input:not([type=checkbox])')) {
      const fs = parseFloat(getComputedStyle(e).fontSize);
      if (fs < 16) out.smallFont.push(`${e.dataset.field}:${fs}`);
    }
  }
  // neighbours: provider-level rows + apply + sub-tab strip
  const card = sec.querySelector('.provider-card');
  const parts = [...card.querySelectorAll(':scope > .provider-card-head, :scope > .form-row, :scope > .pm-models, :scope > .pm-add, :scope > .pm-apply')];
  for (const e of [...parts, document.querySelector('.config-section-btn[data-section="providers"]')]) {
    const r = e.getBoundingClientRect();
    if (r.left < -0.5 || r.right > vw + 0.5) out.offscreen.push(`${e.className}: ${Math.round(r.left)}..${Math.round(r.right)}`);
  }
  for (let i = 1; i < parts.length; i++) {
    const a = parts[i - 1].getBoundingClientRect(), b = parts[i].getBoundingClientRect();
    if (b.top < a.bottom - 0.5) out.overlaps.push(`${parts[i-1].className} / ${parts[i].className}`);
  }
  return out;
}"""

POP_JS = """() => {
  const p = document.getElementById('helpPop');
  const r = p.getBoundingClientRect();
  const vw = document.documentElement.clientWidth, vh = window.innerHeight;
  return { hidden: p.hidden, text: p.textContent, inside: r.left >= 0 && r.right <= vw + 0.5 && r.top >= 0 && r.bottom <= vh + 0.5 };
}"""


async def open_providers(page, base: str) -> None:
    await page.goto(f"{base}/#config")
    await page.wait_for_selector("#profileBtn", timeout=10000)
    await open_tab(page, 'config')
    await page.locator('.config-section-btn[data-section="providers"]').click()
    await page.wait_for_selector(".pm-model", timeout=10000)


async def login(page, base: str) -> None:
    await page.goto(f"{base}/login")
    await page.fill("#username", "jason")
    await page.fill("#password", vlb.PASSWORD)
    await page.click('.login-form button[type="submit"]')
    await page.wait_for_selector("#profileBtn", timeout=10000)


async def check_viewport(browser, base, name, w, h, touch, out: Path) -> list[str]:
    fails: list[str] = []
    ctx = await browser.new_context(
        viewport={"width": w, "height": h}, has_touch=touch, is_mobile=touch and w < 700,
        device_scale_factor=2,
    )
    page = await ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    await login(page, base)
    await open_providers(page, base)
    await page.wait_for_timeout(300)
    g = await page.evaluate(GEOMETRY_JS, touch)
    await page.screenshot(path=str(out / f"{name}.png"), full_page=True)

    if g["scrollWidth"] > g["vw"] + 1:
        fails.append(f"{name}: page overflows horizontally ({g['scrollWidth']} > {g['vw']})")
    if g["clipped"]:
        fails.append(f"{name}: clipped values {g['clipped']}")
    want_fmt = {"262,144", "32,768", "131,072", "16,384", "1,000,000", "64,000"}
    if set(g["fmt"]) != want_fmt:
        fails.append(f"{name}: number display {sorted(g['fmt'])} != {sorted(want_fmt)}")
    if g["models"] != 3:
        fails.append(f"{name}: {g['models']} model rows, want 3")
    if w >= 1300:
        if not g["headVisible"]:
            fails.append(f"{name}: wide layout should show the table header")
    else:
        if g["headVisible"]:
            fails.append(f"{name}: card layout should hide the table header")
        if g["labelsVisible"] < 3 * 6:
            fails.append(f"{name}: only {g['labelsVisible']} field labels visible")
    if w <= 700 and any(f < 0.95 for f in g["narrowFields"]):
        fails.append(f"{name}: phone fields not full width {g['narrowFields']}")
    if g["small"]:
        fails.append(f"{name}: touch targets < 44px: {g['small'][:8]}")
    if g["smallFont"]:
        fails.append(f"{name}: input font < 16px (iOS zoom): {g['smallFont'][:6]}")
    if g["offscreen"] or g["overlaps"]:
        fails.append(f"{name}: neighbour layout broken {g['offscreen']} {g['overlaps']}")

    # Help: hidden by default, then toggle.
    pop = await page.evaluate(POP_JS)
    if not pop["hidden"]:
        fails.append(f"{name}: help visible before any interaction")
    # In card layouts use the per-field ⓘ; wide layouts use the header's.
    sel = ".pm-head .help-btn[data-help=contextWindow]" if w >= 1300 else \
        ".pm-model .pm-f-contextWindow .help-btn"
    btn = page.locator(sel).first
    await btn.scroll_into_view_if_needed()
    if touch:
        await btn.tap()
    else:
        await btn.hover()
    await page.wait_for_timeout(150)
    pop = await page.evaluate(POP_JS)
    if pop["hidden"] or "compacts" not in pop["text"]:
        fails.append(f"{name}: help did not open ({pop})")
    elif not pop["inside"]:
        fails.append(f"{name}: help popover outside viewport")
    await page.screenshot(path=str(out / f"{name}-help.png"), full_page=False)
    if touch:
        await btn.tap()
    else:
        await page.mouse.move(2, 2)
    await page.wait_for_timeout(150)
    if not (await page.evaluate(POP_JS))["hidden"]:
        fails.append(f"{name}: help did not close")
    # Rightmost/last ⓘ stays inside the viewport too.
    last = page.locator(".pm-model .pm-cost-help .help-btn").last
    await last.scroll_into_view_if_needed()
    await (last.tap() if touch else last.click())
    await page.wait_for_timeout(150)
    pop = await page.evaluate(POP_JS)
    if pop["hidden"] or not pop["inside"] or "1 million" not in pop["text"]:
        fails.append(f"{name}: cost help wrong {pop}")
    await page.keyboard.press("Escape")

    # Cost group expanded.
    for s in await page.locator(".pm-cost > summary").all():
        await s.click()
    await page.wait_for_timeout(150)
    g2 = await page.evaluate(GEOMETRY_JS, touch)
    if g2["scrollWidth"] > g2["vw"] + 1:
        fails.append(f"{name}: overflow with cost open")
    if g2["small"]:
        fails.append(f"{name}: cost open, small targets {g2['small'][:6]}")
    await page.screenshot(path=str(out / f"{name}-cost-open.png"), full_page=True)

    if errors:
        fails.append(f"{name}: page errors {errors}")
    await ctx.close()
    return fails


async def check_round_trip(browser, base, pi_json: Path) -> list[str]:
    fails: list[str] = []
    ctx = await browser.new_context(viewport={"width": 1440, "height": 900})
    page = await ctx.new_page()
    await login(page, base)
    await open_providers(page, base)
    before = pi_json.read_text()
    card = page.locator(".provider-card").first
    await card.locator(".pm-apply").click()
    await page.wait_for_selector("#configApplyResult:not([hidden])", timeout=10000)
    res = await page.locator("#configApplyResult").text_content()
    if "Applied provider" not in (res or ""):
        fails.append(f"round trip: apply result {res!r}")
    if pi_json.read_text() != before:
        fails.append("round trip: Apply with no edits changed the file")
    await page.wait_for_selector(".pm-model", timeout=10000)
    card = page.locator(".provider-card").first
    mt = card.locator('.pm-model').nth(1).locator('input[data-field="maxTokens"]')
    await mt.fill("16384")
    await mt.blur()
    if await mt.input_value() != "16,384":
        fails.append(f"round trip: blur did not reformat ({await mt.input_value()})")
    await card.locator('.pm-model').nth(1).locator('input[data-field="input-image"]').check()
    await mt.fill("20,000")  # separators accepted on input
    await card.locator(".pm-apply").click()
    await page.wait_for_timeout(800)
    want = copy.deepcopy(SYNTHETIC)
    m = want["providers"]["llm-proxy"]["models"][1]
    m["maxTokens"] = 20000
    m["input"] = ["text", "image"]
    got = json.loads(pi_json.read_text())
    if got != want:
        fails.append("round trip: unexpected file after edit (models: "
                     f"{json.dumps(got['providers']['llm-proxy']['models'])[:1200]})")
    # Invalid value blocks Apply.
    await page.wait_for_selector(".pm-model", timeout=10000)
    card = page.locator(".provider-card").first
    await card.locator('.pm-model').first.locator('input[data-field="contextWindow"]').fill("12k")
    if not await card.locator(".pm-apply").is_disabled():
        fails.append("round trip: Apply not disabled for invalid context window")
    await ctx.close()
    return fails


async def run(out: Path) -> int:
    from playwright.async_api import async_playwright

    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="pi-models-verify-") as td:
        root = Path(td)
        ports = {"status": vlb.free_port(), "llama": vlb.free_port()}
        vlb.serve(vlb.fake_status_site([], []), ports["status"])
        vlb.serve(vlb.fake_llama(), ports["llama"])
        bindir = root / "bin"
        bindir.mkdir()
        proc, base = vlb.start_console(root, "statussite", ports, bindir)
        pi_json = root / "mind" / "config" / "pi-models.json"
        pi_json.write_text(json.dumps(SYNTHETIC, indent=2) + "\n")
        fails: list[str] = []
        try:
            async with async_playwright() as p:
                browser = await p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
                for vp in VIEWPORTS:
                    fails += await check_viewport(browser, base, *vp, out)
                fails += await check_round_trip(browser, base, pi_json)
                await browser.close()
        finally:
            proc.terminate()
            if fails:
                print((root / "console.log").read_text()[-3000:])
    for f in fails:
        print("✗", f)
    print(f"screenshots: {out}")
    print("✓ all checks passed" if not fails else f"✗ {len(fails)} failure(s)")
    return 1 if fails else 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, default=Path("/tmp/pi-models-shots"))
    sys.exit(asyncio.run(run(ap.parse_args().out)))
