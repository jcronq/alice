#!/usr/bin/env python3
"""Playwright pass: the "what Alice is doing" line on a LOCAL console.

All loopback, all fake. Runs the real daemon-side tracker
(alice_speaking.internal.activity) against the console's mind dir, so the whole
path is covered: tracker → file → per-person stream → chat. Jason and Katie are
signed in at the same time, phone and desktop.

  PYTHONPATH=src python3 apps/alice-console/scripts/verify_activity_line.py --out /tmp/activity-line
Exit 0 = all checks passed.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parents[2] / "src")]
import verify_local_backends as vlb  # noqa: E402
from verify_household import fake_threaded_status_site  # noqa: E402

from alice_speaking.internal.activity import OTHER, ActivityTracker, Origin  # noqa: E402

TEXT = "document.querySelector('alice-chat').shadowRoot.querySelector('.activity-text')?.textContent || ''"
SIGNAL = Origin("Answering you on Signal", detail=True, steps=True)
LONG = ("Compare the temperatures of every room with the readings from yesterday and the forecast")


async def until(page, want: str, timeout: float = 5.0) -> float:
    t = time.monotonic()
    await page.wait_for_function(f"w => ({TEXT}).startsWith(w)", arg=want, timeout=timeout * 1000)
    return time.monotonic() - t


async def sign_in(browser, base: str, user: str, phone: bool):
    ctx = await browser.new_context(
        viewport=vlb.PHONE if phone else {"width": 1440, "height": 900},
        is_mobile=phone, has_touch=phone, device_scale_factor=2 if phone else 1)
    page = await ctx.new_page()
    page.errs = []
    page.on("pageerror", lambda e: page.errs.append(str(e)))
    # Everything the server ever says about activity, for the privacy check.
    page.frames_seen = []
    await page.expose_function("__seen", lambda s: page.frames_seen.append(s))
    await page.add_init_script("""
      const ES = window.EventSource;
      window.EventSource = class extends ES { constructor(...a) { super(...a);
        this.addEventListener('message', e => { if (e.data.includes('alice.activity')) window.__seen(e.data); }); } };""")
    await page.goto(base + "/login")
    await page.fill("#username", user)
    await page.fill("#password", vlb.PASSWORD)
    await page.click('.login-form button[type="submit"]')
    await page.wait_for_selector("#profileBtn", timeout=15000)
    return page


async def run(base: str, path: Path, out: Path) -> list[str]:
    from playwright.async_api import async_playwright

    fails: list[str] = []

    def check(ok, msg):
        print(("ok   " if ok else "FAIL ") + msg)
        if not ok:
            fails.append(msg)

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=["--no-sandbox"])
        views = {
            (who, size): await sign_in(browser, base, who, size == "phone")
            for who in ("jason", "katie") for size in ("phone", "desktop")
        }

        async def everyone(jason: str, katie: str, shot: str):
            for (who, size), page in views.items():
                want = jason if who == "jason" else katie
                try:
                    took = await until(page, want)
                    check(took < 3, f"{shot}: {who} {size} sees {want!r} after {took:.1f}s")
                except Exception:  # noqa: BLE001
                    check(False, f"{shot}: {who} {size} shows {await page.evaluate(TEXT)!r}, want {want!r}")
                await page.screenshot(path=str(out / f"{who}-{size}-{shot}.png"), full_page=True)

        for (who, size), page in views.items():
            await page.locator("alice-chat .chat-bubble").first.wait_for(timeout=10000)
        # Before the daemon has this feature: no file.
        for size in ("phone", "desktop"):
            await until(views["jason", size], "Live status starts after")
            await views["jason", size].screenshot(path=str(out / f"jason-{size}-0-before-reload.png"), full_page=True)

        t = ActivityTracker(path, owner="Jason", names=["Katie"])
        t.start()
        beating = True

        async def beat():
            while True:
                if beating:
                    t.beat()
                await asyncio.sleep(1)
        beater = asyncio.create_task(beat())
        await everyone("Idle", "Idle", "1-idle")

        t.begin_turn("t1", SIGNAL)
        t.tool_start("a", "Bash", {"command": "curl secret-host", "description": "Check the power readings"})
        t.job_start("bg-1", "Fix the MUD take button", started_at=time.time() - 640)
        t.job_start("bg-2", "Review Katie's calendar", started_at=time.time() - 75)
        t.job_start("bg-3", LONG, started_at=time.time() - 5000)
        await everyone("Checking the power readings", "Working", "2-working")
        for size in ("phone", "desktop"):
            page = views["jason", size]
            await page.locator("alice-chat .activity-line").click()
            rows = await page.locator("alice-chat .activity-jobs li").all_inner_texts()
            check(len(rows) == 3 and any("A background job" in r for r in rows), f"{size}: jobs {rows}")
            await page.screenshot(path=str(out / f"jason-{size}-3-jobs-open.png"), full_page=True)
            await page.locator("alice-chat .activity-line").click()
            k = views["katie", size].locator("alice-chat")
            check(await k.locator(".activity-more").is_hidden()
                  and await k.locator(".activity-line .activity-time").inner_text() == "",
                  f"{size}: Katie sees no jobs and no times")

        t.tool_start("b", "Bash", {"description": LONG})
        await everyone("Comparing the temperatures", "Working", "4-long")
        for (who, size), page in views.items():
            over = await page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
            check(over <= 0, f"{who} {size}: no sideways scroll")
        t.end_turn("t1")
        t.begin_turn("t2", OTHER)
        t.tool_start("c", "Bash", {"description": "Check the power readings"})
        await everyone("In another conversation", "Working", "5-someone-else")
        t.end_turn("t2")
        await everyone("Working on 3 background jobs", "Working", "6-between-turns")

        # Crash: no more heartbeats.
        t.begin_turn("t3", SIGNAL)
        t.flush()
        beating = False
        await asyncio.sleep(1.5)
        old = time.time() - 120
        os.utime(path, (old, old))
        await everyone("Alice isn't responding", "Alice isn't responding", "7-daemon-down")
        t = ActivityTracker(path, owner="Jason")
        t.start()
        beating = True
        await everyone("Idle", "Idle", "8-restarted")

        for (who, size), page in views.items():
            seen = [json.loads(s) for s in page.frames_seen]
            if who == "katie":
                bad = [e for e in seen if set(e) != {"type", "state", "text", "now"}
                       or e["text"] not in ("", "Working", "Idle", "Alice isn't responding")]
                check(bool(seen) and not bad, f"katie {size}: {len(seen)} frames, all one word {bad[:1]}")
            raw = " ".join(page.frames_seen)
            check(not any(s in raw for s in ("secret-host", "calendar", "Katie", "bg-1")),
                  f"{who} {size}: nothing private on the wire")
            check(not page.errs, f"{who} {size}: page errors {page.errs[:2]}")
        beater.cancel()
        await browser.close()
    return fails


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/activity-line")
    out = Path(ap.parse_args().out)
    out.mkdir(parents=True, exist_ok=True)
    now = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() - 300))
    threads = {
        "": [{"from": "jason", "at": now, "text": "How warm is the barn office?"},
             {"from": "alice", "at": now, "text": "**64°F**, and holding. The baseboard has been off since noon."}],
        "katie": [{"from": "katie", "at": now, "text": "Can you add oat milk to the list?"},
                  {"from": "alice", "at": now, "text": "Added."}],
    }
    ports = {"status": vlb.free_port(), "llama": vlb.free_port()}
    assert vlb.serve(fake_threaded_status_site(threads, []), ports["status"])
    assert vlb.serve(vlb.fake_llama(), ports["llama"])
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "bin").mkdir()
        proc, base = vlb.start_console(root, "statussite", ports, root / "bin")
        try:
            # Katie: household role, same test password, her own session key.
            conf = root / "home/.config/alice-console"
            auth = json.loads((conf / "auth.json").read_text())
            katie = conf / "users/katie"
            katie.mkdir(parents=True)
            (katie / "auth.json").write_text(json.dumps(
                {**auth, "username": "katie", "session_key": auth["session_key"][::-1]}))
            (conf / "principals.yaml").write_text(
                "principals:\n  jason: {role: owner, primary: true, display_name: Jason}\n"
                "  katie: {role: household, display_name: Katie}\n")
            fails = asyncio.run(run(base, root / "mind/inner/state/activity.json", out))
        finally:
            proc.terminate()
            proc.wait(10)
    print("OK" if not fails else f"{len(fails)} failure(s)", "screenshots in", out)
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
