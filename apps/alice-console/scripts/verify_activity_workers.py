#!/usr/bin/env python3
"""Activity tab shows Speaking's background workers — local only, fixtures only.

Chain under test, all loopback + temp dirs (never the live console / status site):

    fixture workers.json  →  REAL status site (in-process, SSE snapshot)
                          →  local console /api/nav/activity  →  Activity tab

Desktop 1440x900 and iPhone 13 (390x844 @3x):
  * "Running now" lists each running worker by its plain-English title with a
    live dot and an age; the Activity badge (desktop count / phone dot) counts them.
  * "Waiting on you" shows the open ask.
  * "Done today" shows finished workers with outcome + PR links across repos.
  * Live: finishing a worker in workers.json moves it to Done today with no
    reload, inside the 10 s poll + 10 s snapshot cache.
  * Polls every 10 s while Activity is open; not while the page is hidden.
  * Phone: nothing wider than the viewport.

    python3 apps/alice-console/scripts/verify_activity_workers.py --out /tmp/activity-shots
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(REPO / "src"))
from _nav import open_tab  # noqa: E402
from verify_local_backends import fake_llama, free_port, serve, start_console  # noqa: E402
from verify_live_pages import set_hidden  # noqa: E402
from verify_nav_redesign import login  # noqa: E402

KEY = "fake-key"
LIVE_WAIT_S = 30  # 10 s console snapshot cache + 10 s poll + slack


def fixture_workers(now: float) -> list[dict]:
    return [
        {"handle": "bg-a1", "description": "Fix the Activity tab so it shows real work",
         "status": "running", "started_at": now - 7 * 60, "steers": 1},
        {"handle": "bg-a2", "description": "Hunt down the nursery light flicker",
         "status": "running", "started_at": now - 72 * 60, "steers": 0},
        {"handle": "bg-d1", "description": "Merge six old console PRs", "status": "finished",
         "outcome": "done", "started_at": now - 3 * 3600, "finished_at": now - 3600,
         "pr_urls": ["https://github.com/jcronq/alice/pull/1061",
                     "https://github.com/jcronq/modern-mud/pull/214"]},
        {"handle": "bg-d2", "description": "CozyHem: baseboard schedule off by an hour",
         "status": "finished", "outcome": "done", "started_at": now - 2 * 3600,
         "finished_at": now - 1800, "pr_urls": ["https://github.com/jcronq/cozyhem-engine/pull/412"]},
        {"handle": "bg-f1", "description": "Try the new TTS voice", "status": "finished",
         "outcome": "failed", "started_at": now - 1500, "finished_at": now - 1200, "pr_urls": []},
        {"handle": "bg-c1", "description": "Old research task", "status": "finished",
         "outcome": "cancelled", "started_at": now - 900, "finished_at": now - 600, "pr_urls": []},
    ]


def write_workers(path: Path, rows: list[dict]) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"version": 1, "updated_at": time.time(), "workers": rows}))
    os.replace(tmp, path)


def start_status_site(root: Path):
    from status_site.server import Config, SectionBroadcaster, make_server, section_renderers
    sd = root / "status"
    (sd / "threads").mkdir(parents=True)
    (sd / "index.md").write_text("# Overview\n")
    (sd / "pages.json").write_text('[{"slug":"index","title":"Overview"}]')
    (sd / "asks.jsonl").write_text(json.dumps(
        {"id": "a1", "text": "Pick the paint colour for the nursery", "created": "2026-12-21T09:00:00-0500"}) + "\n")
    cfg = Config(status_dir=sd, surface_dir=root / "surface", upload_dir=root / "uploads",
                 key=KEY, port=0, host="127.0.0.1", sse_tick_seconds=0.5)
    srv = make_server(cfg)
    cfg.broadcaster = SectionBroadcaster(section_renderers(cfg), tick_seconds=0.5)
    cfg.broadcaster.start()
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, cfg, srv.server_address[1]


async def check(browser, pw, base: str, wfile: Path, out: Path) -> list[str]:
    fails: list[str] = []
    views = (("desktop", {"viewport": {"width": 1440, "height": 900}}),
             ("iphone13", dict(pw.devices["iPhone 13"])))
    for tag, ctx_args in views:
        now = time.time()
        rows = fixture_workers(now)
        write_workers(wfile, rows)
        ctx = await browser.new_context(**ctx_args)
        page = await ctx.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        polls: list[float] = []
        page.on("request", lambda r: polls.append(time.monotonic()) if "/api/nav/activity" in r.url else None)
        await login(page, base)
        await open_tab(page, "activity")
        await page.wait_for_selector("#runList .worker-card", timeout=15000)

        run_text = await page.inner_text("#runList")
        for title in ("Fix the Activity tab so it shows real work", "Hunt down the nursery light flicker"):
            if title not in run_text:
                fails.append(f"{tag}: running worker {title!r} missing")
        if await page.locator("#runList .worker-card .live-dot").count() != 2:
            fails.append(f"{tag}: expected a live dot on each running worker")
        if "for 7m" not in run_text or "for 1h 12m" not in run_text:
            fails.append(f"{tag}: ages wrong: {run_text!r}")
        if tag == "desktop":
            badge = (await page.inner_text("#activityCount")).strip()
            if badge != "2":
                fails.append(f"{tag}: Activity badge {badge!r}, want 2 running workers")
        elif await page.locator("#activityLiveMobile").is_hidden():
            fails.append(f"{tag}: phone Activity live dot hidden with workers running")
        if await page.locator("#waitGroup").is_hidden() or "Pick the paint colour" not in await page.inner_text("#waitList"):
            fails.append(f"{tag}: Waiting on you missing the open ask")
        # text_content: the links are inside the closed tiles.
        done_text = await page.text_content("#doneList")
        for needle in ("Merge six old console PRs", "alice#1061", "modern-mud#214", "cozyhem-engine#412",
                       "failed", "stopped"):
            if needle not in done_text:
                fails.append(f"{tag}: Done today missing {needle!r}")
        hrefs = await page.eval_on_selector_all("#doneList .tile-links a", "as => as.map(a => a.href)")
        if "https://github.com/jcronq/cozyhem-engine/pull/412" not in hrefs:
            fails.append(f"{tag}: PR links not clickable: {hrefs}")
        if tag != "desktop":
            over = await page.evaluate("document.documentElement.scrollWidth - innerWidth")
            if over > 1:
                fails.append(f"{tag}: page {over}px wider than the phone")
        await page.screenshot(path=str(out / f"activity-{tag}.png"), full_page=True)

        # Live: finish bg-a1 → it moves to Done today without a reload.
        reloads = await page.evaluate("performance.getEntriesByType('navigation').length")
        rows[0].update(status="finished", outcome="done", finished_at=time.time(),
                       pr_urls=["https://github.com/jcronq/alice/pull/1070"])
        write_workers(wfile, rows)
        moved = False
        for _ in range(LIVE_WAIT_S * 4):
            if "alice#1070" in await page.text_content("#doneList") and \
                    "Fix the Activity tab" not in await page.inner_text("#runList"):
                moved = True
                break
            await page.wait_for_timeout(250)
        if not moved:
            fails.append(f"{tag}: finished worker didn't move to Done today within {LIVE_WAIT_S}s")
        if await page.evaluate("performance.getEntriesByType('navigation').length") != reloads:
            fails.append(f"{tag}: page reloaded")
        await page.screenshot(path=str(out / f"activity-{tag}-after-finish.png"), full_page=True)

        # Cadence: ~10 s while open; none while hidden.
        t0 = time.monotonic()
        await page.wait_for_timeout(21000)
        n_open = sum(1 for t in polls if t >= t0)
        if n_open < 2:
            fails.append(f"{tag}: {n_open} Activity polls in 21 s while open (want ≥2)")
        await set_hidden(page, True)
        await page.wait_for_timeout(300)
        t1 = time.monotonic()
        await page.wait_for_timeout(12000)
        n_hidden = sum(1 for t in polls if t >= t1)
        if n_hidden:
            fails.append(f"{tag}: {n_hidden} Activity polls while hidden")
        await set_hidden(page, False)
        if errors:
            fails.append(f"{tag}: page errors {errors[:3]}")
        await ctx.close()
    return fails


async def run(base: str, wfile: Path, out: Path) -> list[str]:
    from playwright.async_api import async_playwright
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=["--no-sandbox"])
        try:
            return await check(browser, p, base, wfile, out)
        finally:
            await browser.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/activity-shots")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        wfile = root / "workers.json"
        # The in-process status site must read only temp fixtures.
        os.environ["ALICE_WORKERS_FILE"] = str(wfile)
        os.environ["ALICE_MIND"] = str(root / "status-mind")
        os.environ.pop("ALICE_STATE_DB_PATH", None)
        srv, cfg, status_port = start_status_site(root)
        ports = {"status": status_port, "llama": free_port()}
        assert serve(fake_llama(), ports["llama"])
        bindir = root / "bin"
        bindir.mkdir()
        proc, base = start_console(root, "statussite", ports, bindir)
        try:
            fails = asyncio.run(run(base, wfile, out))
        finally:
            proc.terminate()
            cfg.broadcaster.stop.set()
            srv.shutdown()
            log = (root / "console.log").read_text() if (root / "console.log").exists() else ""
    for f in fails:
        print("FAIL", f)
    if fails:
        print(log[-2000:])
    print("OK" if not fails else f"{len(fails)} failure(s)")
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
