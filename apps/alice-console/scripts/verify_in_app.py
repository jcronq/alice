#!/usr/bin/env python3
"""The console inside the iPhone app (frontend/in_app.js), as the app's web view shows it.

All loopback, all invented: this tree's console, in front of a fake status site whose
review pages come from the REAL one on a temporary directory. The browser gets the app's
user agent and a stand-in for its message handler. Checks:
  each view   no header, tab bar or second title; nothing wider than the screen; its name
              is told to the app.
  links       a review on Tasks, a page and a review on Pages, "Ask" on a to-do: handed to
              the app, the page stays; the next page then does what was asked.
  chat        no microphone buttons; the composer is at the bottom, and text can be sent.
  menu        GET /api/nav/app: views, numbers, nothing that has no panel yet.
  a browser   without that user agent everything is as before.

  python3 apps/alice-console/scripts/verify_in_app.py --out /tmp/in-app-shots

The app's own simulator tests use ``fake_site`` too (alice-ios, ios/tools/fake-console.py)."""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[2] / "src"))
from fastapi import FastAPI, Request  # noqa: E402
from fastapi.responses import PlainTextResponse, Response  # noqa: E402
from verify_local_backends import fake_llama, fake_status_site, free_port, serve, start_console  # noqa: E402
from verify_review_pages import seed, sign_in  # noqa: E402

UA = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148 AliceApp/1"
PHONES = (("small", 375, 667), ("large", 440, 956))
VIEWS = ("chat", "tasks", "activity", "pages", "account", "about", "config")
PAGES = [{"slug": "index", "title": "Overview"}, {"slug": "garden", "title": "Garden plan"}, {"slug": "lighthouse", "title": "The lighthouse story"}]
MD = {
    "garden": "# Garden plan\n\nWhat goes where this spring.\n\n| Bed | Plant | From |\n|---|---|---|\n| North | Peas | March |\n| South | Tomatoes | May |\n\n"
              + "\n\n".join(f"**Week {i}.** Water in the morning, and look for snails under the boards." for i in range(1, 16)),
    "lighthouse": "# The lighthouse story\n\nThe lamp has been out for nine days.\n",
}


def snapshot() -> dict:
    now = datetime.now(timezone.utc)
    cards = [{"id": f"task-{9000 + i}", "title": t, "kind": "woy", "when": f"{i + 1}d", "detailsExcerpt": d}
             for i, (t, d) in enumerate([("Pick a colour for the shed", "Green or red. The paint is ordered on Friday."),
                                         ("Read the letter from the choir", "They ask whether Tuesdays still work.")])]
    return {"type": "snapshot", "ts": now.isoformat(), "sections": {
        "your_todo": {"your_todo_cards": cards, "your_todo_md": "", "external_todos_md": "", "reviews": [
            {"slug": "voice-phone", "title": "Hear the shopkeeper", "summary": "The shopkeeper has a new voice.",
             "asked_at": (now - timedelta(hours=2)).isoformat()}]},
        "in_flight": {"running": [{"task_id": "task-9100", "title": "Drawing the harbour map", "agent_count": 1, "elapsed": "12m"}],
                      "pipeline": [], "surfaces": []},
        "blocked": {"rows": []}, "done_today": {"prs": [], "asks_resolved": []}}}


def fake_site(app: FastAPI, review_port: int) -> FastAPI:
    """Tasks, Activity, Pages and reviews for a fake status site that has only the chat."""
    app.router.routes = [r for r in app.router.routes if getattr(r, "path", "") != "/pages.json"]

    @app.get("/pages.json")
    async def pages():
        return PAGES

    async def real(req: Request) -> Response:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{review_port}") as c:
            r = await c.request(req.method, req.url.path, params=dict(req.query_params), content=await req.body(),
                                headers={k: v for k, v in req.headers.items() if k in ("range", "content-type")})
        return Response(r.content, r.status_code, {k: v for k, v in r.headers.items() if k in ("content-type", "content-range", "accept-ranges")})

    for path in ("/api/review-items", "/api/review", "/api/review-action", "/review-file/{rest:path}"):
        app.add_api_route(path, real, methods=["GET", "POST"])

    @app.get("/{slug}.md")
    async def page(slug: str):
        return PlainTextResponse(MD.get(slug, ""), 200 if slug in MD else 404)
    return app


def with_snapshot(app: FastAPI) -> FastAPI:
    """The first frame of /api/events, for a fake that has none."""
    from fastapi.responses import StreamingResponse
    app.router.routes = [r for r in app.router.routes if getattr(r, "path", "") != "/api/events"]

    @app.get("/api/events")
    async def events():
        async def gen():
            yield f"data: {json.dumps(snapshot())}\n\n"
            await asyncio.sleep(30)
        return StreamingResponse(gen(), media_type="text/event-stream")
    return app


async def run(base: str, out: Path) -> list[str]:
    from playwright.async_api import async_playwright
    fails: list[str] = []

    def check(ok: object, what: str) -> None:
        print(("ok    " if ok else "FAIL  ") + what, flush=True)
        if not ok:
            fails.append(what)

    async with async_playwright() as p:
        b = await p.chromium.launch(headless=True, args=["--no-sandbox"])
        for tag, w, h in PHONES:
            ctx = await b.new_context(viewport={"width": w, "height": h}, is_mobile=True, has_touch=True, device_scale_factor=2, user_agent=UA)
            await ctx.add_init_script("window.told = []; window.webkit = {messageHandlers: {alice: {postMessage: m => window.told.push(m)}}};")
            first = await ctx.new_page()
            await first.goto(f"{base}/login")
            await sign_in(first)
            await first.wait_for_url(f"{base}/**")
            await first.wait_for_selector("alice-chat")
            await first.close()

            async def view(path: str):
                pg = await ctx.new_page()
                pg.errors = []
                pg.on("pageerror", lambda e: pg.errors.append(str(e)))
                await pg.goto(base + path)
                await pg.wait_for_selector("html:not(.in-app-starting)")
                await pg.wait_for_timeout(900)
                return pg

            async def opened(pg) -> list[str]:
                return [m["open"] for m in await pg.evaluate("window.told") if "open" in m]

            for path in [f"/#{v}" for v in VIEWS] + ["/#page/garden", "/review/voice-phone"]:
                pg, name = await view(path), path.strip("/#").replace("/", "-")
                await pg.screenshot(path=str(out / f"{tag}-{name}.png"))
                seen = await pg.evaluate("""() => ({bars: [...document.querySelectorAll('.app-header, .bottom-bar, .panel-head h2')].filter(e => e.offsetParent || e.getClientRects().length).length,
                  wide: document.documentElement.scrollWidth - innerWidth, titles: window.told.filter(m => m.title).map(m => m.title), bg: getComputedStyle(document.body).backgroundColor})""")
                check(not seen["bars"] and seen["wide"] <= 1 and seen["bg"] == "rgb(0, 0, 0)" and not pg.errors, f"{tag} {name}: only the view, black, not too wide {seen} {pg.errors}")
                check(seen["titles"], f"{tag} {name}: tells its name {seen['titles']}")
                check(not await opened(pg), f"{tag} {name}: opens nothing by itself")
                await pg.close()

            pg = await view("/#tasks")
            await pg.click("#reviewList a")
            check(await opened(pg) == ["/review/voice-phone"] and await pg.locator('[data-panel="tasks"]').is_visible(), f"{tag}: a review on Tasks is the app's next screen, Tasks stays")
            await pg.click("#woyList .task-card >> nth=0", position={"x": 20, "y": 14})
            check((await opened(pg))[-1] == "/#chat" and await pg.locator('[data-panel="tasks"]').is_visible(), f"{tag}: Ask opens the chat the same way")
            nxt = await view("/#chat")
            check("Pick a colour for the shed" in await nxt.locator("alice-chat").locator(".chat-composer").inner_text(), f"{tag}: and the chat knows what it is about")
            await nxt.screenshot(path=str(out / f"{tag}-chat-about.png"))
            check(not await nxt.locator("alice-chat").locator("button[class*=mic], button[class*=conv]").filter(visible=True).count(), f"{tag}: no microphone in the chat")
            box = await nxt.locator("alice-chat").locator(".chat-composer").bounding_box()
            check(h - 6 <= box["y"] + box["height"] <= h + 1, f"{tag}: the composer is at the bottom {box}")
            await nxt.locator("alice-chat").locator("textarea").fill("Green, please.")
            await nxt.locator("alice-chat").locator('form.chat-composer button[type="submit"]').click()
            await nxt.locator("alice-chat").locator(".chat-bubble", has_text="pong").first.wait_for(timeout=15000)
            await nxt.close(); await pg.close()
            pg = await view("/#pages")
            await pg.click('#pagesView [data-slug="garden"]'); review = pg.locator("#pagesView [data-review]").first
            slug = await review.get_attribute("data-review"); await review.click()      # only the newest few are listed at once
            check(await opened(pg) == ["/#page/garden", f"/review/{slug}"], f"{tag}: Pages opens both kinds {await opened(pg)}")
            menu = await pg.evaluate("fetch('/api/nav/app').then(r => r.json())")
            check([(m["id"], m["count"]) for m in menu["menu"]][:4] == [("chat", 0), ("tasks", 2), ("activity", 0), ("pages", 1)] and menu["known"], f"{tag}: the menu {menu['menu']}")
            await ctx.close()

        ctx = await b.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
        pg = await ctx.new_page()
        await pg.goto(f"{base}/login"); await sign_in(pg); await pg.wait_for_selector("#bottomBar"); await pg.wait_for_timeout(1000)
        check(await pg.locator("#bottomBar").is_visible() and await pg.evaluate("!window.consoleApp"), "a browser: the tab bar is there")
        await pg.click('#bottomBar [data-tab="tasks"]'); await pg.wait_for_timeout(500); await pg.click("#reviewList a"); await pg.wait_for_timeout(500)
        check(pg.url.endswith("/review/voice-phone") and await pg.locator('[data-panel="review"]').is_visible(), "a browser: a review opens in place")
        await b.close()
    return fails


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="/tmp/in-app-shots")
    out = Path(ap.parse_args().out)
    out.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    rows = [{"from": w, "at": (now - timedelta(minutes=30 - i)).isoformat(), "text": t} for i, (w, t) in enumerate([
        ("jason", "Is the shed door locked?"), ("alice", "Locked since nine. The lamp above it is still on, though."),
        ("jason", "Turn it off, please."), ("alice", "Done. I'll do that every night at ten, unless you say no.")])]
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        for d in ("bin", "site"):
            (root / d).mkdir()
        ports = {"status": free_port(), "llama": free_port()}
        _, review_port = seed(root / "site", None)
        assert serve(fake_site(with_snapshot(fake_status_site(rows, [])), review_port), ports["status"])
        assert serve(fake_llama(), ports["llama"])
        proc, base = start_console(root, "statussite", ports, root / "bin")
        try:
            fails = asyncio.run(run(base, out))
        finally:
            proc.terminate()
    print("FAILED" if fails else "all fine", *fails, sep="\n")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
