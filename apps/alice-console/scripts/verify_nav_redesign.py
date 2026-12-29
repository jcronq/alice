#!/usr/bin/env python3
"""Primary nav: run the console locally and screenshot every view.

Two data modes:

* default — all fake, all loopback: a fake status site serving chat rows,
  ``pages.json`` / ``<slug>.md``, an ``/api/events`` snapshot shaped like the
  real one (your_todo / in_flight / blocked / done_today) and
  ``/api/woy/action``. Clicks **Done** on a task and asserts the proxy hit
  the status site with ``task-close``.
* ``--live-status http://10.20.30.177:8095`` — REAL data: the local console
  reads the live status site (key from ``~/alice-mind/inner/status-server/key``)
  and the real vault person note. Read-only: no Done/Snooze click, no chat
  send.

Screens (desktop 1440x900 and iPhone 390x844, full page):
  Chat · Tasks · Activity · avatar/System menu · About you · pages overflow /
  phone sheet · one page · every System view (Config/Services/Inference/
  Models/Credentials/Profile).
Checks: Tasks ∩ Activity = ∅, rendered card counts == API counts, no empty
lists when the API has rows, no phone horizontal overflow, no token leak.

  python3 apps/alice-console/scripts/verify_nav_redesign.py --out /tmp/nav-shots [--live-status URL]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from verify_local_backends import fake_status_site, free_port, serve, start_console, fake_llama  # noqa: E402
from verify_chat_stream import PASSWORD, chat  # noqa: E402

REAL_MIND = Path.home() / "alice-mind"
PAGES = [
    {"slug": "index", "title": "Overview"},
    {"slug": "bugs", "title": "Bugs"},
    {"slug": "resources", "title": "Resources"},
    {"slug": "modern-mud-swarm", "title": "MUD swarm"},
    {"slug": "engine", "title": "Engine updates"},
    {"slug": "wave-a", "title": "Howl Wave A"},
    {"slug": "signal-commands", "title": "Signal commands"},
    {"slug": "design-620-sonnet-dispatch", "title": "#620 design", "hidden": True},
]
SYSTEM_TABS = ["config", "services", "inference", "models", "credentials", "account"]


def fake_snapshot() -> dict:
    woy = [{"id": f"task-{1100 + i}", "title": t, "kind": "woy", "chipSet": "todo",
            "slug": t.lower().replace(" ", "-"), "when": f"{i + 1}d", "detailsExcerpt": d}
           for i, (t, d) in enumerate([
               ("Pull dead drive sdb from NAS", "pool_0 resilvered; the dead one is still installed."),
               ("Reboot aimax into BIOS", "Drop UMA frame buffer to minimum."),
               ("Send MAM cookie after next login", "Blocks Katie's book-request pipeline.")])]
    md = "\n".join(f"- [ ] **{c['title']}**: {c['detailsExcerpt']}" for c in woy)
    md += "\n- **Review changes: cozyhem nursery scene**: vault write waiting for a look"

    def pipe(n: int, t: str, s: str) -> dict:
        return {"repo": "jcronq/alice", "number": n, "title": t, "state": s,
                "link": f"https://github.com/jcronq/alice/issues/{n}", "age_seconds": 7200.0}

    return {"type": "snapshot", "ts": datetime.now(timezone.utc).isoformat(), "sections": {
        "your_todo": {
            "your_todo_cards": woy, "your_todo_md": md, "external_todos_md": "",
            "prs": [{"repo": "jcronq/alice", "number": 783, "title": "fix(sandbox): stop self-deploy restarts",
                     "link": "https://github.com/jcronq/alice/pull/783", "age_seconds": 86400.0, "ci": "success"}],
            "design_review": []},
        "in_flight": {
            "running": [{"task_id": "task-1201", "title": "console nav: ship the redesign", "state": "active",
                         "agent_count": 1, "elapsed": "12m", "issue": "", "repo": ""}],
            "pipeline": [pipe(858, "status-site: Overview vanishes on tab-switch", "reviewing")],
            "surfaces": []},
        "blocked": {"rows": [pipe(350, "Signal observability view", "blocked")]},
        "done_today": {"prs": [{"repo": "jcronq/alice", "number": 1034, "title": "voice off caps effort to low",
                                "link": "https://github.com/jcronq/alice/pull/1034"}], "asks_resolved": []},
    }}


def status_app(actions: list[dict]) -> FastAPI:
    now = datetime.now(timezone.utc)
    rows = [
        {"from": "jason", "at": (now - timedelta(minutes=9)).isoformat(), "text": "System's good. Go ahead and proceed."},
        {"from": "alice", "at": (now - timedelta(minutes=8)).isoformat(), "text": "Shipping it."},
    ]
    app = fake_status_site(rows, [])
    # The shared fake answers /api/events with an empty snapshot; replace it.
    app.router.routes = [r for r in app.router.routes if getattr(r, "path", "") != "/api/events"]
    snap = fake_snapshot()

    @app.get("/api/events")
    async def events(k: str = ""):
        if k != "fake-key":
            return JSONResponse({"error": "bad key"}, status_code=403)

        async def gen():
            yield ": alice-sse v1\n\n"
            yield f"data: {json.dumps(snap)}\n\n"
            await asyncio.sleep(30)
        return StreamingResponse(gen(), media_type="text/event-stream")

    @app.post("/api/woy/action")
    async def woy_action(req: Request):
        d = await req.json()
        if d.get("key") != "fake-key":
            return JSONResponse({"error": "bad key"}, status_code=403)
        actions.append(d)
        yt = snap["sections"]["your_todo"]
        yt["your_todo_cards"] = [c for c in yt["your_todo_cards"] if c["id"] != d.get("task_id")]
        yt["your_todo_md"] = "\n".join(f"- [ ] **{c['title']}**: {c['detailsExcerpt']}"
                                       for c in yt["your_todo_cards"])
        return {"ok": True}

    @app.get("/api/oauth/usage")  # fake Anthropic usage endpoint
    async def usage(req: Request):
        if req.headers.get("authorization") != "Bearer fake-oauth-token" \
                or req.headers.get("anthropic-beta") != "oauth-2025-04-20":
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return {"five_hour": {"utilization": 12.0, "resets_at": None},
                "seven_day": {"utilization": 41.0, "resets_at": "2026-12-28T01:00:00+00:00"}}

    @app.get("/pages.json")
    async def pages():
        return JSONResponse(PAGES)

    @app.get("/{slug}.md")
    async def page(slug: str):
        title = next((p["title"] for p in PAGES if p["slug"] == slug), slug)
        return PlainTextResponse(f"# {title}\n\n*Published by Alice.*\n\n| a | b |\n|---|---|\n| 1 | 2 |\n"
                                 "\n<img src=x onerror=\"window.__xss=1\"><a href=\"javascript:alert(1)\">x</a>\n")

    return app


async def login(page, base: str) -> None:
    await page.goto(f"{base}/login")
    await page.fill("#username", "jason")
    await page.fill("#password", PASSWORD)
    await page.click('.login-form button[type="submit"]')
    await page.wait_for_selector("#profileBtn", timeout=15000)
    await chat(page).locator("textarea").wait_for(timeout=10000)


async def shoot(base: str, out: Path, live: bool, actions: list[dict]) -> list[str]:
    from playwright.async_api import async_playwright

    fails: list[str] = []
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=["--no-sandbox"])
        for tag, w, h, mobile in (("desktop", 1440, 900, False), ("iphone", 390, 844, True)):
            ctx = await browser.new_context(viewport={"width": w, "height": h}, is_mobile=mobile,
                                            has_touch=mobile, device_scale_factor=2 if mobile else 1)
            page = await ctx.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            await login(page, base)
            await page.wait_for_timeout(1500)

            async def snap(name: str):
                path = out / f"{tag}-{name}.png"
                await page.screenshot(path=str(path), full_page=True)
                print("screenshot", path)

            async def count(sel: str) -> int:
                return await page.locator(f"{sel} > li.task-card").count()

            await snap("1-chat")

            def nav(k: str) -> str:
                return f'#bottomBar [data-tab="{k}"]' if mobile else f'#tabs [data-tab="{k}"]'

            api = await page.evaluate("""async () => ({
              t: await (await fetch('/api/nav/tasks')).json(),
              a: await (await fetch('/api/nav/activity')).json()})""")
            t, a = api["t"], api["a"]
            if not t.get("available") or not a.get("available"):
                fails.append(f"{tag}: nav data unavailable: {t.get('reason')} / {a.get('reason')}")
            print(f"{tag}: tasks waiting={len(t['waiting'])} reviews={len(t['reviews'])} notes={len(t['notes'])}"
                  f" | activity running={len(a['running'])}+{len(a['surfaces'])} pipeline={len(a['pipeline'])}"
                  f" blocked={len(a['blocked'])} done={len(a['done_today'])}")

            if not live and not mobile and not (t["waiting"] and t["reviews"] and t["notes"] and a["running"] and a["blocked"]):
                fails.append(f"{tag}: fake snapshot did not come through: {t} {a}")

            await page.click(nav("tasks")); await page.wait_for_timeout(800)
            await snap("2-tasks")
            for sel, rows in (("#woyList", t["waiting"]), ("#reviewList", t["reviews"]), ("#notesList", t["notes"])):
                got = await count(sel)
                if got != len(rows):
                    fails.append(f"{tag}: {sel} renders {got} cards, API has {len(rows)}")
            badge = await page.locator("#tasksBadgeMobile" if mobile else "#tasksBadge").text_content()
            if t["count"] and badge != str(t["count"]):
                fails.append(f"{tag}: tasks badge {badge!r} != {t['count']}")

            await page.click(nav("activity")); await page.wait_for_timeout(800)
            await snap("3-activity")
            for sel, n in (("#runList", len(a["workers"]) + len(a["running"])), ("#noteList", len(a["surfaces"])), ("#pipeList", len(a["pipeline"])),
                           ("#blockedList", len(a["blocked"])), ("#doneList", len(a["done_workers"]) + len(a["done_today"]))):
                got = await count(sel)
                if got != n:
                    fails.append(f"{tag}: {sel} renders {got} cards, API has {n}")

            # Disjoint: nothing on Tasks also shows on Activity (by title).
            t_titles = {x["title"] for x in t["waiting"] + t["reviews"] + t["notes"]}
            a_titles = {x["title"] for x in a["running"] + a["pipeline"] + a["blocked"]}
            if t_titles & a_titles:
                fails.append(f"Tasks/Activity overlap: {sorted(t_titles & a_titles)}")

            await page.click("#profileBtn"); await page.wait_for_timeout(1200)
            await snap("4-system-menu")
            for k in SYSTEM_TABS + ["about"]:
                if not await page.locator(f'#profileMenu [data-tab="{k}"]').count():
                    fails.append(f"{tag}: System menu missing {k}")
            await page.click('#profileMenu [data-tab="about"]'); await page.wait_for_timeout(800)
            await snap("5-about-you")
            if not (await page.locator("#aboutBody").inner_text()).strip():
                fails.append(f"{tag}: About you is empty")

            pages = (await page.evaluate("fetch('/api/nav/pages').then(r => r.json())"))["pages"]
            if pages:
                if mobile:
                    await page.click("#pagesSheetBtn"); await page.wait_for_timeout(300)
                    await snap("6-pages-sheet")
                    await page.click(f'#pagesSheetList [data-slug="{pages[0]["slug"]}"]')
                else:
                    if await page.locator("#pagesMoreBtn").is_visible():
                        await page.click("#pagesMoreBtn"); await page.wait_for_timeout(300)
                        await snap("6-pages-more")
                        await page.keyboard.press("Escape")
                    await page.click(f'#pageTabs [data-slug="{pages[0]["slug"]}"]')
                await page.wait_for_timeout(900)
                await snap(f"7-page-{pages[0]['slug']}")
                if not (await page.locator("#pageBody").inner_text()).strip():
                    fails.append(f"{tag}: page {pages[0]['slug']} rendered empty")
            elif live:
                fails.append("live status site published no pages")
            if await page.evaluate("window.__xss === 1"):
                fails.append("page markdown ran an inline handler")

            for i, k in enumerate(SYSTEM_TABS):
                await page.click("#profileBtn"); await page.wait_for_timeout(200)
                await page.click(f'#profileMenu [data-tab="{k}"]'); await page.wait_for_timeout(1500)
                await snap(f"8{i}-system-{k}")
                if not await page.locator(f'[data-panel="{k}"]').is_visible():
                    fails.append(f"{tag}: System → {k} panel not visible")

            usage_txt = await page.evaluate("fetch('/api/nav/usage').then(r => r.text())")
            if "fake-oauth-token" in usage_txt or "fake-oauth-token" in await page.content():
                fails.append("OAuth token reached the browser")
            if mobile:
                for k in ("chat", "tasks", "activity"):
                    await page.click(nav(k)); await page.wait_for_timeout(300)
                    sw = await page.evaluate("document.documentElement.scrollWidth")
                    if sw > w + 1:
                        fails.append(f"{tag}/{k}: horizontal overflow scrollWidth={sw}")
                    if k != "chat":  # scrolled to the end, the last line clears the bottom bar
                        gap = await page.evaluate(f"""() => {{ window.scrollTo(0, 1e6);
                          document.querySelectorAll('.app-main, [data-panel="{k}"]').forEach(e => {{ e.scrollTop = 1e6; }});
                          const last = document.querySelector('[data-panel="{k}"] .backlog-line');
                          return document.querySelector('#bottomBar').getBoundingClientRect().top
                                 - last.getBoundingClientRect().bottom; }}""")
                        await page.screenshot(path=str(out / f"{tag}-{k}-scrolled-end.png"))
                        if gap < 0:
                            fails.append(f"{tag}/{k}: last line hidden under bottom bar by {-gap:.0f}px")

            if not live and not mobile and t["waiting"]:
                await page.click(nav("tasks")); await page.wait_for_timeout(300)
                first = t["waiting"][0]["id"]
                await page.click(f'#woyList button[data-act="done"][data-id="{first}"]')
                await page.wait_for_timeout(1200)
                if not any(x.get("task_id") == first and x.get("action") == "task-close" for x in actions):
                    fails.append(f"Done click did not reach /api/woy/action: {actions}")
                if await page.locator(f'#woyList button[data-id="{first}"]').count():
                    fails.append("Done task still listed after click")
                await snap("9-tasks-after-done")
            if errors:
                fails.append(f"{tag}: page errors {errors[:3]}")
            await ctx.close()
        await browser.close()
    return fails


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/nav-shots")
    ap.add_argument("--live-status", default="", help="real status-site URL (read-only real-data pass)")
    args = ap.parse_args()
    out = Path(args.out); out.mkdir(parents=True, exist_ok=True)
    live = bool(args.live_status)
    actions: list[dict] = []
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        bindir = root / "bin"; bindir.mkdir()
        ports = {"status": free_port(), "llama": free_port()}
        assert serve(status_app(actions), ports["status"])
        assert serve(fake_llama(), ports["llama"])
        extra = {"ALICE_CONSOLE_USAGE_URL": f"http://127.0.0.1:{ports['status']}/api/oauth/usage"}
        if live:
            extra["ALICE_CONSOLE_STATUS_SITE_URL"] = args.live_status.rstrip("/")
        proc, base = start_console(root, "statussite", ports, bindir, extra_env=extra)
        mind = root / "mind"
        person = mind / "cortex-memory/people/jason.md"
        person.parent.mkdir(parents=True, exist_ok=True)
        src = REAL_MIND / "cortex-memory/people/jason.md"
        if live and src.is_file():
            shutil.copyfile(src, person)
            shutil.copyfile(REAL_MIND / "inner/status-server/key", mind / "inner/status-server/key")
        else:
            person.write_text("---\ntitle: Jason\nupdated: 2026-12-20\n---\n# Jason\n\n- Lifts Sun/Mon/Wed/Fri.\n")
        creds = root / "home/.claude/.credentials.json"  # fake HOME, fake token
        creds.parent.mkdir(parents=True, exist_ok=True)
        creds.write_text('{"claudeAiOauth": {"accessToken": "fake-oauth-token"}}')
        try:
            fails = asyncio.run(shoot(base, out, live, actions))
        finally:
            proc.terminate()
            log = (root / "console.log").read_text()
    for f in fails:
        print("FAIL", f)
    if fails:
        print(log[-2000:])
    print("OK" if not fails else f"{len(fails)} failure(s)")
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
