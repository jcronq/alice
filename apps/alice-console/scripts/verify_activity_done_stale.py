#!/usr/bin/env python3
"""Activity "Done today" asks + Stale group — local only, fixtures only.

Chain under test, all loopback + temp dirs (never the live console / status site):

    fixture asks.jsonl + pipeline cache + merged PRs
        →  REAL status site (in-process, SSE snapshot)
        →  local console /api/nav/activity  →  Activity tab

Reproduces Jason's 2026-12-21 13:18 screenshot: one ask re-posted twice
(three "Turn off email-code login" rows, raw ``**`` / ``[label](url)``
markdown) and a 44-day-old "worker vanished" row looking live.

Desktop 1440x900 and iPhone 13 (390x844 @3x):
  * Done today: the ask shows ONCE, as its plain bold title — no ``**``, no
    raw ``](``, no URL text. Tapping expands the full ask rendered as
    markdown with a tappable link (opens a new tab); nothing overflows.
  * Done today PRs include modern-mud + alice-tools; a PR a finished worker
    already links isn't listed twice.
  * The 44-day vanished row and a 43-day "reviewing" row are out of In flight /
    Blocked and in a collapsed "Stale" group with the reason; a genuinely
    blocked row stays in Blocked.

    python3 apps/alice-console/scripts/verify_activity_done_stale.py --out /tmp/activity-done-shots
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(REPO / "src"))
from _nav import open_tab  # noqa: E402
from verify_activity_workers import KEY, write_workers  # noqa: E402
from verify_local_backends import fake_llama, free_port, serve, start_console  # noqa: E402
from verify_nav_redesign import login  # noqa: E402

DAY = 86400
URL = "https://one.dash.cloudflare.com/b9f6a6d90f4b9b503829e09a09c1b4dc/access/apps"


def iso(t: float) -> str:
    return datetime.fromtimestamp(t).astimezone().strftime("%Y-%m-%dT%H:%M:%S%z")


def fixture_asks(now: float) -> list[dict]:
    """The live 2026-12-21 shape: edit = resolve old + post new, same second."""
    t = now - 3600
    return [
        {"id": "4300f026", "resolved": True, "created": iso(t), "resolved_at": iso(t + 61),
         "text": "**Turn off email-code login for the console**: 1 minute in the dashboard. Go to "
                 "Cloudflare Zero Trust → Access → Applications → alice-console → Edit → Login methods."},
        {"id": "3a831e3a", "resolved": True, "created": iso(t + 61), "resolved_at": iso(t + 83),
         "text": "**Turn off email-code login**: Cloudflare Zero Trust, then the alice-console app, "
                 "then Login methods; untick One-time PIN and Save."},
        {"id": "15716862", "resolved": True, "created": iso(t + 83), "resolved_at": iso(t + 1100),
         "text": f"**Turn off email-code login**: [open the console's Access apps]({URL}), then "
                 "alice-console, Edit, Login methods; untick One-time PIN and Save."},
        {"id": "aa11", "resolved": True, "resolution": "resolved", "created": iso(t + 1500),
         "resolved_at": iso(t + 1600), "text": "Throwaway live-check"},
        {"id": "p1", "resolved": False, "created": iso(t + 1700), "text": "Pick the paint colour for the nursery"},
    ]


def start_status_site(root: Path, now: float):
    """verify_activity_workers.start_status_site, with fixture asks and the
    pollers cache seeded BEFORE the section renderers capture it."""
    import threading
    from status_site.server import Config, SectionBroadcaster, make_server, section_renderers
    sd = root / "status"
    (sd / "threads").mkdir(parents=True)
    (sd / "index.md").write_text("# Overview\n")
    (sd / "pages.json").write_text('[{"slug":"index","title":"Overview"}]')
    (sd / "asks.jsonl").write_text("".join(json.dumps(a) + "\n" for a in fixture_asks(now)))
    cfg = Config(status_dir=sd, surface_dir=root / "surface", upload_dir=root / "uploads",
                 key=KEY, port=0, host="127.0.0.1", sse_tick_seconds=0.5)
    srv = make_server(cfg)
    seed_pollers(cfg, now)
    cfg.broadcaster = SectionBroadcaster(section_renderers(cfg), tick_seconds=0.5)
    cfg.broadcaster.start()
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, cfg, srv.server_address[1]


def seed_pollers(cfg, now: float) -> None:
    from status_site import server as S
    from status_site.sources import done_today as D
    from status_site.sources import pipeline as P

    pol = S.OverviewPollers(cfg)
    issue = lambda n, title, state, age: {  # noqa: E731
        "repo": "jcronq/alice", "number": n, "title": title, "state": state,
        "url": f"https://github.com/jcronq/alice/issues/{n}", "updated_epoch": now - age}
    pol._set("pipeline", {"issues": [
        issue(900, "Console: Activity done-today rendering", "building", 600),
        issue(858, "status-site: Overview vanishes on tab-switch", "reviewing", 43 * DAY),
        issue(853, "bug: gh_poll not populating items/state_machine", "reviewing", 44 * DAY),
        issue(350, "Signal observability view", "blocked", 45 * DAY),
    ], "failed": []})
    today = D.today_local()
    pr = lambda repo, n, title: D.MergedPR(repo, n, title, f"https://github.com/{repo}/pull/{n}", iso(now - 600))  # noqa: E731
    pol._set("done_today", {"today": today, "failed": [], "prs": [
        pr("jcronq/alice", 1061, "Activity: show background workers"),       # also on a worker → once
        pr("jcronq/modern-mud", 214, "mud: fix combat log wrap"),
        pr("jcronq/alice-tools", 37, "tools: notify retries"),
    ]})
    cfg.pollers = pol

    # The status site's liveness scan sees no worker for #853 (the live
    # "worker vanished — no live signal found" row); #858 / #900 are live.
    class Scan:
        is_observable = True
    S._pipeline_liveness.LivenessScan.collect = staticmethod(lambda: Scan())
    P.is_task_live = lambda r, scan: ((False, "no live signal found") if r.get("number") == 853
                                      else (True, "fixture"))


async def check(browser, pw, base: str, out: Path) -> list[str]:
    fails: list[str] = []
    views = (("desktop", {"viewport": {"width": 1440, "height": 900}}),
             ("iphone13", dict(pw.devices["iPhone 13"])))
    for tag, ctx_args in views:
        ctx = await browser.new_context(**ctx_args)
        page = await ctx.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        await login(page, base)
        await open_tab(page, "activity")
        await page.wait_for_selector("#doneList .done-ask", timeout=20000)

        done = page.locator("#doneList")
        done_text = await done.inner_text()
        inside = await done.text_content()   # links are inside the closed tiles
        n = done_text.count("Turn off email-code login")
        if n != 1:
            fails.append(f"{tag}: email-code ask shown {n}x, want 1")
        for raw in ("**", "](", "one.dash.cloudflare.com", "for the console"):
            if raw in done_text:
                fails.append(f"{tag}: collapsed Done today shows raw {raw!r}")
        for needle in ("modern-mud#214", "alice-tools#37", "Throwaway live-check"):
            if needle not in inside:
                fails.append(f"{tag}: Done today missing {needle!r}")
        if inside.count("alice#1061") != 1:
            fails.append(f"{tag}: worker PR alice#1061 listed {inside.count('alice#1061')}x")

        # Stale group: collapsed, holds #853 (vanished) + #858 (idle), with reasons.
        if await page.locator("#staleGroup").is_hidden():
            fails.append(f"{tag}: Stale group hidden")
        if await page.locator("#staleGroup").get_attribute("open") is not None:
            fails.append(f"{tag}: Stale group should start collapsed")
        if (await page.inner_text("#staleCount")).strip() != "2":
            fails.append(f"{tag}: stale count {await page.inner_text('#staleCount')!r}, want 2")
        live_text = await page.inner_text("#pipeList") + await page.inner_text("#blockedList")
        for gone in ("gh_poll not populating", "Overview vanishes"):
            if gone in live_text:
                fails.append(f"{tag}: stale row {gone!r} still in the live lists")
        if "Signal observability view" not in await page.inner_text("#blockedList"):
            fails.append(f"{tag}: genuinely blocked row left Blocked")
        if "Activity done-today rendering" not in await page.inner_text("#pipeList"):
            fails.append(f"{tag}: fresh in-flight row missing")
        await page.screenshot(path=str(out / f"activity-done-{tag}.png"), full_page=True)

        await page.click("#staleGroup > summary")
        stale_text = await page.inner_text("#staleList")
        if "worker vanished — no live signal found" not in stale_text or "44d" not in stale_text:
            fails.append(f"{tag}: stale reason missing: {stale_text!r}")
        if "no worker activity for 43d" not in stale_text:
            fails.append(f"{tag}: idle in-flight reason missing: {stale_text!r}")

        # Tap the ask → full markdown, link tappable, nothing wider than the screen.
        ask = page.locator("#doneList .done-ask", has_text="Turn off email-code login")
        await ask.locator("summary").click()
        body = ask.locator(".task-md")
        await body.wait_for(state="visible", timeout=5000)
        body_text = await body.inner_text()
        if "**" in body_text or "](" in body_text or "Turn off email-code login" not in body_text:
            fails.append(f"{tag}: expanded ask not rendered as markdown: {body_text!r}")
        if await body.locator("strong").count() < 1:
            fails.append(f"{tag}: expanded ask lost its bold title")
        a = body.locator("a")
        if await a.count() != 1 or await a.get_attribute("href") != URL or await a.get_attribute("target") != "_blank":
            fails.append(f"{tag}: expanded ask link not tappable")
        elif (await a.inner_text()).strip() != "open the console's Access apps":
            fails.append(f"{tag}: link label wrong: {await a.inner_text()!r}")
        if tag != "desktop":
            over = await page.evaluate("document.documentElement.scrollWidth - innerWidth")
            if over > 1:
                fails.append(f"{tag}: page {over}px wider than the phone")
        await page.screenshot(path=str(out / f"activity-done-{tag}-expanded.png"), full_page=True)
        await ask.scroll_into_view_if_needed()
        await page.locator("#doneList").screenshot(path=str(out / f"activity-done-{tag}-donelist.png"))
        if errors:
            fails.append(f"{tag}: page errors {errors[:3]}")
        await ctx.close()
    return fails


async def run(base: str, out: Path) -> list[str]:
    from playwright.async_api import async_playwright
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=["--no-sandbox"])
        try:
            return await check(browser, p, base, out)
        finally:
            await browser.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/activity-done-shots")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        wfile = root / "workers.json"
        os.environ["ALICE_WORKERS_FILE"] = str(wfile)
        os.environ["ALICE_MIND"] = str(root / "status-mind")
        os.environ.pop("ALICE_STATE_DB_PATH", None)
        now = time.time()
        write_workers(wfile, [
            {"handle": "bg-d1", "description": "Show background workers on Activity", "status": "finished",
             "outcome": "done", "started_at": now - 3 * 3600, "finished_at": now - 3600,
             "pr_urls": ["https://github.com/jcronq/alice/pull/1061"]},
        ])
        srv, cfg, status_port = start_status_site(root, now)
        ports = {"status": status_port, "llama": free_port()}
        assert serve(fake_llama(), ports["llama"])
        bindir = root / "bin"
        bindir.mkdir()
        proc, base = start_console(root, "statussite", ports, bindir)
        log = ""
        try:
            fails = asyncio.run(run(base, out))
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
