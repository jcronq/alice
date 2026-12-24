#!/usr/bin/env python3
"""Model notes page, desktop and phone, whole page.

A local console on loopback with fakes for everything but the notes: either a
made-up set (default) or a real notes directory, copied, with ``--notes DIR``.
Checks, by counting what is on screen against the files: one row per public
note, every heading's count, the filter chips, picks, search, a pick opening
its model, every claim shown with its source, no sideways scroll, and no
private model's name anywhere in the page or the answer it is made from.

  python3 apps/alice-console/scripts/verify_model_notes.py --out /tmp/model-notes [--notes DIR]
Exit 0 = all checks passed.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import sys
import tempfile
from collections import Counter
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
from _nav import open_tab  # noqa: E402
from backend import model_notes as mn  # noqa: E402
from verify_local_backends import fake_llama, fake_status_site, free_port, serve, start_console  # noqa: E402
from verify_nav_redesign import login  # noqa: E402

VIEWPORTS = (("desktop", 1440, 900), ("phone", 390, 844))


def sample(root: Path) -> None:
    claim = {"text": "Clear at normal speed", "source": "a test note", "date": "2026-01-02"}
    for i, (job, status, tested) in enumerate((("chat", "in use", "tested"), ("chat", "rejected", "tested"),
                                               ("speech", "in use", "used"), ("music", "on the shelf", "none"))):
        (root / f"model-{i}.yaml").write_text(yaml.safe_dump({
            "id": f"model-{i}", "name": f"Model {i}", "job": job, "status": status, "tested": tested,
            "size": "7B, 7.8 GB", "runs_on": "a test machine",
            "strengths": [claim] if tested == "tested" else [],
            "weaknesses": [{"text": "Best of all", "source": "model page", "basis": "maker"}]}))
    (root / "quiet.yaml").write_text(yaml.safe_dump({
        "id": "quiet", "name": "Quietmodel", "job": "chat", "status": "in use", "tested": "none", "private": True}))
    (root / mn.PICKS).write_text(yaml.safe_dump({"chat": {
        "pick": "model-0", "runner_up": "model-1", "reason": "Won the test.", "source": "a test note"}}))


async def check(base: str, notes: Path, out: Path) -> list[str]:
    from playwright.async_api import async_playwright

    want = mn.page_view(notes)
    models = {m["id"]: m for m in want["models"]}
    hidden = mn._private_names(notes)
    fails: list[str] = []
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        for label, w, h in VIEWPORTS:
            def bad(ok: bool, what: str) -> None:
                if not ok:
                    fails.append(f"{label}: {what}")

            ctx = await browser.new_context(viewport={"width": w, "height": h})
            page = await ctx.new_page()
            page.on("pageerror", lambda e: fails.append(f"{label}: script error {e}"))
            await login(page, base)
            await open_tab(page, "model-notes")
            await page.wait_for_selector("#mnFilters .mn-chip")
            await page.wait_for_timeout(300)
            await page.screenshot(path=str(out / f"{label}.png"), full_page=True)
            rows = await page.eval_on_selector_all(".mn-model", "r => r.map(e => e.id.slice(3))")
            bad(sorted(rows) == sorted(models), f"rows {len(rows)}, notes {len(models)}")
            heads = await page.evaluate("""() => [...document.querySelectorAll('#mnGroups h3')]
                .map(h => [h.querySelector('.count').textContent, h.nextElementSibling.children.length])""")
            bad(all(int(c) == n for c, n in heads), f"heading counts {heads}")
            per_job = Counter(m["job"] for m in models.values())
            bad(sorted(n for _, n in heads) == sorted(per_job.values()), "groups differ from the notes")
            chips = await page.evaluate("""() => Object.fromEntries([...document.querySelectorAll('.mn-chip')]
                .map(b => [b.dataset.filter, +b.querySelector('.count').textContent]))""")
            tested = Counter(m["tested"] for m in models.values())
            bad(chips == {"all": len(models), **{t: tested[t] for t in mn.TESTED}}, f"chips {chips}")
            for t in mn.TESTED:
                await page.click(f'.mn-chip[data-filter="{t}"]')
                bad(await page.locator(".mn-model").count() == tested[t], f"filter {t}")
            await page.click('.mn-chip[data-filter="all"]')
            bad(await page.locator(".mn-pick").count() == len(want["picks"]), "picks")
            first = next((p for p in want["picks"] if p["pick"]), None)
            if first:
                await page.locator(".mn-pick > .mn-jump").first.click()
                bad(await page.evaluate("id => document.getElementById('mn-' + id).open", first["pick"]["id"]),
                    "a pick doesn't open its model")
            await page.evaluate("document.querySelectorAll('.mn-model').forEach(d => { d.open = true; })")
            claims = sum(len(m[k]) for m in models.values() for k in mn.CLAIM_LISTS)
            bad(await page.locator(".mn-body li:not(.mn-more li) .mn-src").count() == claims, f"not all {claims} findings show")
            await page.evaluate("window.scrollTo(0, 0)")
            await page.wait_for_timeout(400)
            await page.screenshot(path=str(out / f"{label}-open.png"), full_page=True)
            wide = await page.evaluate("document.documentElement.scrollWidth - innerWidth")
            bad(wide <= 0, f"page is {wide}px too wide")
            text = (await page.locator('[data-panel="model-notes"]').inner_html()
                    + await page.evaluate("fetch('/api/nav/model-notes').then(r => r.text())")).lower()
            text = mn._squash(text)
            bad(not any(n in text for n in hidden), "a private model shows")
            some = next(iter(models.values()))
            await page.fill("#mnSearch", some["name"])
            bad(some["id"] in await page.eval_on_selector_all(".mn-model", "r => r.map(e => e.id.slice(3))"), "search")
            await page.fill("#mnSearch", "zzzz nothing")
            bad(await page.locator("#mnEmpty").is_visible(), "no word when nothing matches")
            await page.goto(f"{base}/#model-notes")
            await page.reload()
            await page.wait_for_selector(".mn-model")
            bad(await page.locator('[data-panel="model-notes"]').is_visible(), "the direct link doesn't open it")
            await ctx.close()
        await browser.close()
    print(f"{len(models)} models, {len(want['picks'])} jobs with a pick; "
          + ", ".join(f"{t}: {sum(m['tested'] == t for m in models.values())}" for t in mn.TESTED))
    return fails


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", required=True)
    ap.add_argument("--notes", help="a real notes directory; it is copied, never written")
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        notes = root / "mind/inner/models"
        if a.notes:
            shutil.copytree(a.notes, notes)
        else:
            notes.mkdir(parents=True)
            sample(notes)
        ports = {"status": free_port(), "llama": free_port()}
        servers = [serve(fake_status_site([], []), ports["status"]), serve(fake_llama(), ports["llama"])]
        proc, base = start_console(root, "statussite", ports, root)
        try:
            fails = asyncio.run(check(base, notes, out))
        finally:
            proc.terminate()
            proc.wait(timeout=10)
            for s in servers:
                if hasattr(s, "should_exit"):
                    s.should_exit = True
    print(json.dumps(fails, indent=1) if fails else "all checks passed")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
