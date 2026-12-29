#!/usr/bin/env python3
"""Activity: "What you asked for" and tiles that open — local, made-up data only.

    temp task store (task request …) + workers.json → REAL status site
        → local console → Activity tab, 1440 and 390 px, dark and light scheme

  * the requests come first, one plain state each; every running job once;
  * a tap / Enter opens a tile in place, several stay open, and a refresh with
    news in it closes nothing, keeps the focus and doesn't move the page;
  * an opened job that ends is still open under Done today;
  * a tile with nothing more to say doesn't open;
  * no handles or task numbers on the page; big enough to tap; nothing wider
    than the phone.

    python3 apps/alice-console/scripts/verify_activity_asked.py --out /tmp/activity-asked
"""
from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[2] / "src"))
from _nav import open_tab  # noqa: E402
from verify_activity_workers import start_status_site, write_workers  # noqa: E402
from verify_local_backends import fake_llama, free_port, serve, start_console  # noqa: E402
from verify_nav_redesign import login  # noqa: E402

from alice_forge import task_store  # noqa: E402

GARDEN, SHED = "bg-0a1b2c3d4e5f", "bg-1a1b2c3d4e5f"
STATES = ["Being worked on", "Being worked on", "Begun, paused", "Written, not live yet", "Not started", "Live"]


def seed_requests(root: Path, now: float) -> None:
    """Six requests, one or more per state, as ``task request`` writes them."""
    store = task_store.TaskStore(root)
    clock = [0.0]
    task_store._utc_now_iso = lambda: datetime.fromtimestamp(clock[0], timezone.utc).isoformat(timespec="seconds")

    def at(minutes_ago: float) -> None:
        clock[0] = now - minutes_ago * 60

    def ask(title: str, minutes_ago: float, **fields: str) -> str:
        at(minutes_ago)
        tid = store.create(title=title, source="jason", tags=[task_store.REQUEST_TAG], reason="asked").id
        if fields:
            store.request_note(tid, fields)
        return tid

    live = ask("Bigger buttons on the watering page", 400, will_have="Buttons you can hit with gloves on.")
    at(300)
    store.request_move(live, "working")
    at(60)
    store.request_move(live, "live", merge_ref="https://github.com/example/garden/pull/12")
    ask("A photo of each bed, every Sunday", 50)
    written = ask("Frost warning the evening before", 200, words="Tell me before the frost, not after.",
                  will_have="A message at six in the evening when the night drops below two degrees.")
    at(180)
    store.request_move(written, "working")
    at(30)
    store.request_note(written, {"line": "Tried against last winter: every frost night was caught.",
                                 "link": "https://github.com/example/garden/pull/14",
                                 "left": "Switching it on.", "waits_for": "The pump job, which uses the same program."})
    store.request_move(written, "written")
    paused = ask("Count the birds at the feeder", 500, words="How many come in a day?")
    at(480)
    store.request_move(paused, "working")
    for title, words, line in (
        ("Water each bed on its own", "I want to water the tomatoes without drowning the herbs.",
         "The valves answer one by one."),
        ("Stop watering when it rains", "Why does it water in the rain?", "The rain gauge is read every minute."),
    ):
        tid = ask(title, 120, words=words, job=GARDEN,
                  will_have="Beds that get water only when they need it.", left="A night of trying it out.")
        at(110)
        store.request_move(tid, "working")
        at(20)
        store.request_note(tid, {"line": line})


def workers(now: float) -> list[dict]:
    def ago(m: float) -> float:
        return now - m * 60
    rows = [
        {"handle": GARDEN, "description": "Watering: every bed by itself, and not in the rain", "status": "running",
         "started_at": ago(110), "steers": 1, "last_active_at": ago(1), "progress": [
             {"at": ago(40), "text": "The valves answer. Next, the rain gauge."},
             {"at": ago(3), "text": "Both work together. One dry run through the night is left."}]},
        {"handle": SHED, "description": "Sort the photos of the shed", "status": "running",
         "started_at": ago(9), "steers": 0},
        {"handle": "bg-2a1b2c3d4e5f", "description": "Repair the greenhouse door", "status": "finished", "outcome": "done",
         "started_at": ago(300), "finished_at": ago(240), "progress": [
             {"at": ago(250), "text": "The door closes by itself again."}],
         "pr_urls": ["https://github.com/example/garden/pull/11"]},
        {"handle": "bg-3a1b2c3d4e5f", "description": "Listen for hedgehogs", "status": "finished", "outcome": "failed",
         "started_at": ago(90), "finished_at": ago(80), "pr_urls": []},
    ]
    # They all count as today's, also when this runs just after midnight.
    midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    for r in rows:
        if "finished_at" in r:
            r["finished_at"] = max(r["finished_at"], midnight + 1)
    return rows


async def shoot(page, path: Path) -> None:
    """The whole page, with the phone's bottom bar at the bottom."""
    size = page.viewport_size
    tall = await page.evaluate("document.documentElement.scrollHeight")
    await page.set_viewport_size({"width": size["width"], "height": max(tall, size["height"])})
    await page.screenshot(path=str(path))
    await page.set_viewport_size(size)


async def refresh(page) -> None:
    """The page's own refresh, now instead of in ten seconds."""
    async with page.expect_response(lambda r: "/api/nav/activity" in r.url):
        await page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    await page.wait_for_timeout(150)


async def check(browser, base: str, wfile: Path, out: Path) -> list[str]:
    fails: list[str] = []
    for width in (1440, 390):
        for scheme in ("dark", "light"):
            tag = f"{width}-{scheme}"

            def want(ok: bool, what: str) -> None:
                if not ok:
                    fails.append(f"{tag}: {what}")

            rows = workers(time.time())
            write_workers(wfile, rows)
            phone = {"has_touch": True, "is_mobile": True, "device_scale_factor": 2} if width < 700 else {}
            ctx = await browser.new_context(viewport={"width": width, "height": 844 if width < 700 else 900},
                                            color_scheme=scheme, **phone)
            page = await ctx.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            await login(page, base)
            await open_tab(page, "activity")
            # The console keeps a snapshot for ten seconds: wait for this round's.
            for _ in range(60):
                await refresh(page)
                if await page.locator(f'#runList [data-key="job:{GARDEN}"]').count() \
                        and not await page.locator("#runList", has_text="seed boxes").count():
                    break
                await page.wait_for_timeout(400)

            chips = await page.eval_on_selector_all("#askedList .status", "es => es.map(e => e.textContent)")
            want(chips == STATES, f"states {chips}")
            first = await page.locator('[data-panel="activity"] .group-head:visible').first.text_content()
            want("What you asked for" in first, f"first group is {first!r}")
            want(await page.locator("#runList [data-key]").count() == 2, "running jobs not shown once each")
            await shoot(page, out / f"activity-{tag}-closed.png")

            tile = page.locator("#askedList .task-card", has_text="Water each bed")
            job = page.locator(f'[data-key="job:{GARDEN}"]')
            await (tile.locator("summary").tap() if width < 700 else tile.locator("summary").click())
            await job.locator("summary").focus()
            await page.keyboard.press("Enter")
            want(await tile.locator("details").evaluate("d => d.open"), "tap didn't open the tile")
            want(await job.locator("details").evaluate("d => d.open"), "Enter didn't open the tile")
            body = await tile.locator(".tile-body").inner_text()
            for needle in ("without drowning the herbs", "What you will have", "What is left", "The valves answer one by one.",
                           "Both work together."):
                want(needle in body, f"request details lack {needle!r}")
            for name in ("A photo of each bed", "Sort the photos of the shed", "Listen for hedgehogs"):
                want(not await page.locator(".task-card", has_text=name).locator("summary").count(),
                     f"{name!r} has no details but opens")
            await page.locator("#askedList .task-card", has_text="Frost warning").locator("summary").click()
            await page.locator("#doneList .task-card", has_text="greenhouse").locator("summary").click()
            await shoot(page, out / f"activity-{tag}-open.png")

            # News above and inside what he reads: nothing closes or jumps.
            await job.locator("summary").focus()
            await page.evaluate("k => { const r = document.querySelector(`[data-key='${k}']`).getBoundingClientRect();"
                                " window.scrollBy(0, r.top - 120); }", f"job:{GARDEN}")
            y = await job.evaluate("e => e.getBoundingClientRect().top")
            rows[0]["progress"].append({"at": time.time(), "text": "The night went well."})
            rows.insert(0, {"handle": "bg-4a1b2c3d4e5f", "description": "Label the seed boxes", "status": "running",
                            "started_at": time.time() - 9000, "steers": 0})
            write_workers(wfile, rows)
            for _ in range(60):
                await refresh(page)
                if "The night went well." in await job.text_content():
                    break
                await page.wait_for_timeout(400)
            want("The night went well." in await job.text_content(), "news didn't arrive")
            want(await page.locator("#runList [data-key]").first.text_content() is not None
                 and "seed boxes" in await page.locator("#runList [data-key]").first.text_content(), "new job isn't above")
            want(await page.locator("details.tile[open]").count() == 4, "the refresh closed a tile")
            moved = await job.evaluate("e => e.getBoundingClientRect().top") - y
            want(abs(moved) < 2, f"the page jumped by {moved:.0f} px")
            focus = await page.evaluate("document.activeElement.closest('[data-key]')?.dataset.key")
            want(focus == f"job:{GARDEN}", f"focus went to {focus}")

            # It ends: still open, now under Done today.
            rows[1].update(status="finished", outcome="done", finished_at=time.time(), pr_urls=[])
            write_workers(wfile, rows)
            ended = page.locator(f'#doneList [data-key="job:{GARDEN}"]')
            for _ in range(60):
                await refresh(page)
                if await ended.count():
                    break
                await page.wait_for_timeout(400)
            want(await ended.count() == 1 and await ended.locator("details").evaluate("d => d.open"),
                 "a finished job didn't stay open")
            want("Begun, paused" in await tile.text_content(), "a request without a running job still looks worked on")
            await tile.locator("summary").click()
            want(not await tile.locator("details").evaluate("d => d.open"), "a second tap didn't close the tile")

            text = await page.locator('[data-panel="activity"]').text_content()
            want(not re.search(r"\bbg-|\btask-\d", text), "a handle or task number is on the page")
            small = await page.eval_on_selector_all(
                '[data-panel="activity"] summary:not([hidden])',
                "es => es.filter(e => e.offsetParent && e.getBoundingClientRect().height < 44).map(e => e.textContent)")
            want(not small, f"too small to tap: {small}")
            over = await page.evaluate("document.documentElement.scrollWidth - innerWidth")
            want(over <= 1, f"{over}px wider than the screen")
            want(not errors, f"page errors {errors[:3]}")
            await ctx.close()
    return fails


async def run(base: str, wfile: Path, out: Path) -> list[str]:
    from playwright.async_api import async_playwright
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=["--no-sandbox"])
        try:
            return await check(browser, base, wfile, out)
        finally:
            await browser.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/activity-asked")
    out = Path(ap.parse_args().out)
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        wfile = root / "workers.json"
        os.environ["ALICE_WORKERS_FILE"] = str(wfile)
        os.environ["ALICE_MIND"] = str(root / "status-mind")
        os.environ.pop("ALICE_STATE_DB_PATH", None)
        seed_requests(root / "status-mind" / "inner" / "tasks", time.time())
        srv, cfg, status_port = start_status_site(root)
        ports = {"status": status_port, "llama": free_port()}
        assert serve(fake_llama(), ports["llama"])
        (root / "bin").mkdir()
        proc, base = start_console(root, "statussite", ports, root / "bin")
        try:
            fails = asyncio.run(run(base, wfile, out))
        finally:
            proc.terminate()
            cfg.broadcaster.stop.set()
            srv.shutdown()
            log = (root / "console.log").read_text()
    for f in fails:
        print("FAIL", f)
    if fails:
        print(log[-2000:])
    print("OK" if not fails else f"{len(fails)} failure(s)")
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
