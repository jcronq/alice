#!/usr/bin/env python3
"""Playwright pass: tap a todo → talk to Alice about it (LOCAL only).

A local console (statussite mode) in front of a local status site whose
chat path is the REAL ``status_site.server.handle_chat`` (temp STATUS_DIR /
surface dir): so the surface file checked here is exactly what Speaking
would get. The Tasks snapshot + Done/Snooze are faked. No live Alice, no
live status site, no LLM.

Desktop 1440x900 and iPhone 13, full-page screenshots. Checks:
  Jason
  * Snooze on a card stays on Tasks (no chat, no chip) and reaches the site.
  * Tapping a card's body → Chat with an "About: <title>" chip; ✕ removes it;
    "💬 Ask" brings it back. Links inside a card don't trigger it.
  * Send → his bubble shows the reference chip; the surface file has
    ``about: {"kind": "task", "id": …}`` + "Jason is asking about todo <id>:
    <title>" + the item's full text.
  * Tapping the bubble chip → back to Tasks with that card highlighted.
  * Phone: no horizontal overflow; the chip stays inside the composer.
  Katie (passkey via a setup link, Chromium virtual authenticator)
  * Tasks tab shows only her item (``for: katie``); tap → chat → send →
    surface in her thread ("Katie is asking about …").
  * Forcing a reference to Jason's item from her session: sent without it.

  python3 apps/alice-console/scripts/verify_todo_chat.py --out /tmp/todo-chat-shots
"""
from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[2] / "src"))
import verify_local_backends as vlb  # noqa: E402
from verify_chat_stream import PASSWORD  # noqa: E402
from verify_household import _virtual_authenticator  # noqa: E402
from status_site import server as ss  # noqa: E402

KEY = "fake-key"
BODY_A = ("The garage door sensor drops off Zigbee about twice a night.\n"
          "1. Swap the CR2032\n2. If it still drops, move the plug-in router closer")


def snapshot() -> dict:
    cards = [
        {"id": "task-0042", "kind": "woy", "chipSet": "todo", "title": "Check the garage door sensor",
         "detailsExcerpt": BODY_A, "when": "2h", "slug": "check-the-garage-door-sensor"},
        {"id": "task-0043", "kind": "woy", "chipSet": "todo", "title": "Renew the domain",
         "detailsExcerpt": "jcronq.com renews on the 30th — see https://example.com/renew", "when": "1d",
         "slug": "renew-the-domain"},
        {"id": "ask-9b1c", "kind": "ask", "title": "Pick a **paint colour** for the office",
         "detailsExcerpt": "1. Sage\n2. Slate", "when": "3h",
         "links": [{"label": "Swatches →", "url": "https://example.com/swatches"}]},
        {"id": "task-0050", "kind": "woy", "chipSet": "todo", "title": "Pick the nursery nightlight colour",
         "detailsExcerpt": "Warm amber or dim red? Both are on the shelf.", "when": "1h", "for": "katie",
         "slug": "pick-the-nursery-nightlight-colour"},
    ]
    return {"type": "snapshot", "ts": datetime.now(timezone.utc).isoformat(), "sections": {
        "your_todo": {"your_todo_cards": cards, "your_todo_md": "", "external_todos_md": "",
                      "prs": [], "design_review": []},
        "in_flight": {"running": [], "pipeline": [], "surfaces": []},
        "blocked": {"rows": []}, "done_today": {"prs": [], "asks_resolved": []}}}


def status_app(cfg: ss.Config, actions: list[dict]) -> FastAPI:
    app = FastAPI()
    snap = snapshot()

    async def keepalive(first: str):
        yield first
        while True:
            await asyncio.sleep(15)
            yield ": keepalive\n\n"

    @app.get("/api/events")
    async def events(k: str = ""):
        if k != KEY:
            return JSONResponse({"error": "bad key"}, status_code=403)
        snap["ts"] = datetime.now(timezone.utc).isoformat()
        return StreamingResponse(keepalive(f": alice-sse v1\n\ndata: {json.dumps(snap)}\n\n"),
                                 media_type="text/event-stream")

    @app.post("/api/woy/action")
    async def woy_action(req: Request):
        d = await req.json()
        if d.get("key") != KEY:
            return JSONResponse({"error": "bad key"}, status_code=403)
        actions.append(d)
        yt = snap["sections"]["your_todo"]
        yt["your_todo_cards"] = [c for c in yt["your_todo_cards"] if c["id"] != d.get("task_id")]
        return {"ok": True}

    @app.get("/api/chat")
    async def get_chat(limit: int = 150, before: str | None = None, thread: str | None = None):
        return {"messages": ss.read_chat(cfg, limit=limit, before=before, thread=thread or None)}

    @app.post("/api/chat")
    async def post_chat(req: Request):
        d = await req.json()
        try:
            res = ss.handle_chat(cfg, d)      # the real thing: row + surface file
        except ss.ReplyError as e:
            return JSONResponse({"error": e.msg}, status_code=e.code)
        thread = ss.chat_thread(d.get("thread"))
        ss.append_chat(cfg, {"from": "alice", "at": ss.now_iso(), "text": f"pong ({thread or 'jason'})"}, thread)
        return res

    @app.get("/api/chat/stream")
    async def stream(thread: str | None = None):
        return StreamingResponse(keepalive(": alice-chat-stream v1\n\n"), media_type="text/event-stream")

    @app.get("/pages.json")
    async def pages():
        return JSONResponse([])

    return app


def surface_for(cfg: ss.Config, text: str) -> str:
    hits = [p.read_text() for p in sorted(cfg.surface_dir.glob("*.md")) if f"\n{text}\n" in p.read_text()]
    return hits[-1] if hits else ""


def about_fm(doc: str) -> dict | None:
    fm = doc.split("---\n")[1] if doc.count("---\n") >= 2 else ""
    line = next((ln for ln in fm.splitlines() if ln.startswith("about: ")), "")
    return json.loads(line[7:]) if line else None


async def run(base: str, out: Path, cfg: ss.Config, actions: list[dict], tokens: list[str]) -> list[str]:
    from playwright.async_api import async_playwright

    fails: list[str] = []
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        iphone = {k: v for k, v in p.devices["iPhone 13"].items() if k != "default_browser_type"}
        views = (("desktop", {"viewport": {"width": 1440, "height": 900}}), ("iphone13", iphone))
        for i, (tag, ctx_opts) in enumerate(views):
            mobile = tag != "desktop"
            ctx = await browser.new_context(**ctx_opts)
            page = await ctx.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            chat = page.locator("alice-chat")

            def nav(k: str) -> str:
                return f'#bottomBar [data-tab="{k}"]' if mobile else f'#tabs [data-tab="{k}"]'

            async def shot(name: str, who: str = "jason"):
                path = out / f"{tag}-{who}-{name}.png"
                await page.screenshot(path=str(path), full_page=True)
                print("screenshot", path)

            async def tab() -> str:
                return await page.evaluate("document.body.dataset.tab || ''")

            async def overflow(what: str):
                if not mobile:
                    return
                sw = await page.evaluate("document.documentElement.scrollWidth")
                if sw > page.viewport_size["width"] + 1:
                    fails.append(f"{tag}: horizontal overflow on {what} (scrollWidth={sw})")

            # ── Jason ──
            await page.goto(f"{base}/login")
            await page.fill("#username", "jason")
            await page.fill("#password", PASSWORD)
            await page.click('.login-form button[type="submit"]')
            await page.wait_for_selector("#profileBtn", timeout=15000)
            await chat.locator("textarea").wait_for(timeout=10000)
            await page.click(nav("tasks"))
            await page.wait_for_selector('#woyList .task-card[data-id="task-0042"]', timeout=10000)
            await shot("1-tasks")
            await overflow("tasks")

            if i == 0:   # Snooze (once: it removes the card from the shared fake list)
                await page.click('#woyList button[data-act="snooze"][data-id="task-0043"]')
                await page.wait_for_timeout(1200)
                if not any(a.get("task_id") == "task-0043" and a.get("action") == "task-snooze" for a in actions):
                    fails.append(f"{tag}: Snooze didn't reach the status site: {actions}")
                if await tab() != "tasks":
                    fails.append(f"{tag}: Snooze switched to the {await tab()!r} tab")
                if await chat.evaluate("el => el.about"):
                    fails.append(f"{tag}: Snooze set a chat reference")
            # A link inside a card opens the link, not the chat.
            await page.evaluate("""() => { document.querySelectorAll('#woyList a').forEach(a =>
                a.addEventListener('click', e => e.preventDefault())); }""")
            if await page.locator('#woyList .task-card[data-id="ask-9b1c"] a.task-link').count():
                await page.click('#woyList .task-card[data-id="ask-9b1c"] a.task-link')
                await page.wait_for_timeout(300)
                if await tab() != "tasks":
                    fails.append(f"{tag}: tapping a link inside a card opened the chat")

            # Tap the card body.
            await page.click('#woyList .task-card[data-id="task-0042"] .task-title')
            await page.wait_for_timeout(500)
            if await tab() != "chat":
                fails.append(f"{tag}: tapping the card left the tab on {await tab()!r}")
            strip = chat.locator(".about-strip")
            if not await strip.is_visible():
                fails.append(f"{tag}: no About chip on the composer")
            label = (await strip.inner_text()).strip() if await strip.count() else ""
            if "Check the garage door sensor" not in label:
                fails.append(f"{tag}: chip text {label!r}")
            await shot("2-chat-with-chip")
            await overflow("chat with chip")
            box, comp = await strip.bounding_box(), await chat.locator("form.chat-composer").bounding_box()
            if box and comp and (box["x"] < comp["x"] - 1 or box["x"] + box["width"] > comp["x"] + comp["width"] + 1):
                fails.append(f"{tag}: chip sticks out of the composer {box} vs {comp}")
            # Removable; 💬 Ask brings it back.
            await chat.locator(".about-strip-x").click()
            if await strip.is_visible() or await chat.evaluate("el => el.about"):
                fails.append(f"{tag}: ✕ didn't remove the chip")
            await page.click(nav("tasks"))
            await page.wait_for_timeout(400)
            await page.click('#woyList .task-card[data-id="task-0042"] button[data-ask]')
            await page.wait_for_timeout(400)
            if await tab() != "chat" or not await strip.is_visible():
                fails.append(f"{tag}: 💬 Ask didn't open the chat with the chip")

            msg = f"what's the fix for this ({tag})?"
            await chat.locator("textarea").fill(msg)
            await chat.locator("textarea").press("Enter")
            try:
                await chat.locator(".chat-bubble", has_text="pong (jason)").last.wait_for(timeout=15000)
            except Exception:
                fails.append(f"{tag}: no reply after the send")
            await page.wait_for_timeout(1500)
            if await strip.is_visible():
                fails.append(f"{tag}: chip still on the composer after sending")
            bubble = chat.locator(".chat-bubble", has_text=msg).last
            ref = bubble.locator(".about-ref")
            if not await ref.count() or "Check the garage door sensor" not in await ref.inner_text():
                fails.append(f"{tag}: his bubble has no reference chip")
            await shot("3-sent")
            await overflow("sent")
            doc = surface_for(cfg, msg)
            fm = about_fm(doc)
            if fm != {"kind": "task", "id": "task-0042", "title": "Check the garage door sensor"}:
                fails.append(f"{tag}: surface about frontmatter = {fm!r}")
            if "Jason is asking about todo task-0042: Check the garage door sensor" not in doc:
                fails.append(f"{tag}: surface lacks the 'asking about' line")
            if "2. If it still drops, move the plug-in router closer" not in doc:
                fails.append(f"{tag}: surface lacks the item's full text")
            if i == 0:
                (out / "surface-jason.md").write_text(doc)

            # Bubble chip → back to the todo.
            if await ref.count():
                await ref.click()
                await page.wait_for_timeout(900)
                if await tab() != "tasks":
                    fails.append(f"{tag}: bubble chip didn't jump to Tasks")
                if not await page.locator('#woyList .task-card.flash[data-id="task-0042"]').count():
                    fails.append(f"{tag}: the todo wasn't highlighted")
                await shot("4-jump-back")
            if errors:
                fails.append(f"{tag}: page errors {errors[:3]}")
            await ctx.close()

            # ── Katie ──
            ctx = await browser.new_context(**ctx_opts)
            page = await ctx.new_page()
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            chat = page.locator("alice-chat")
            await _virtual_authenticator(ctx, page)
            await page.goto(f"{base}/setup#{tokens[i]}")
            await page.click("#setupBtn")
            await page.wait_for_selector("#profileBtn", timeout=15000)
            await chat.locator("textarea").wait_for(timeout=10000)
            await page.wait_for_timeout(1500)
            if not await page.locator(nav("tasks")).is_visible():
                fails.append(f"{tag}: Katie has her own item but no Tasks tab")
            else:
                await page.click(nav("tasks"))
                await page.wait_for_selector("#woyList .task-card", timeout=10000)
            ids = await page.evaluate("[...document.querySelectorAll('#woyList .task-card')].map(c => c.dataset.id)")
            if ids != ["task-0050"]:
                fails.append(f"{tag}: Katie's Tasks shows {ids}")
            await shot("1-tasks", "katie")
            await overflow("katie tasks")
            await page.click('#woyList .task-card[data-id="task-0050"] .task-title')
            await page.wait_for_timeout(500)
            if await tab() != "chat" or not await chat.locator(".about-strip").is_visible():
                fails.append(f"{tag}: Katie's tap didn't open the chat with the chip")
            await shot("2-chat-with-chip", "katie")
            kmsg = f"amber please ({tag})"
            await chat.locator("textarea").fill(kmsg)
            await chat.locator("textarea").press("Enter")
            try:
                await chat.locator(".chat-bubble", has_text="pong (katie)").last.wait_for(timeout=15000)
            except Exception:
                fails.append(f"{tag}: Katie got no reply")
            await page.wait_for_timeout(1200)
            await shot("3-sent", "katie")
            kdoc = surface_for(cfg, kmsg)
            if "chat_thread: katie" not in kdoc or \
                    "Katie is asking about todo task-0050: Pick the nursery nightlight colour" not in kdoc:
                fails.append(f"{tag}: Katie's surface: {kdoc[:400]!r}")
            if i == 0:
                (out / "surface-katie.md").write_text(kdoc)
            # Her session can't reference Jason's item, even by hand.
            sneak = f"sneaky ({tag})"
            st = await page.evaluate("""async (t) => (await fetch('/api/chat', {method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({text: t, about: {kind: 'task', id: 'task-0042', title: 'x'}})})).status""", sneak)
            sdoc = surface_for(cfg, sneak)
            if st != 200 or not sdoc or about_fm(sdoc) or "task-0042" in sdoc:
                fails.append(f"{tag}: Katie's forged reference: status {st}, surface {sdoc[:300]!r}")
            if errors:
                fails.append(f"{tag}: Katie page errors {errors[:3]}")
            await ctx.close()
        await browser.close()
    return fails


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/todo-chat-shots")
    out = Path(ap.parse_args().out)
    out.mkdir(parents=True, exist_ok=True)
    actions: list[dict] = []
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        status = root / "status"
        (status / "threads").mkdir(parents=True)
        cfg = ss.Config(status_dir=status, surface_dir=root / "surface", upload_dir=root / "uploads", key=KEY,
                        port=0, host="127.0.0.1", upload_dir_alias=str(root / "uploads"), max_upload=1 << 20)
        ports = {"status": vlb.free_port(), "llama": vlb.free_port()}
        assert vlb.serve(status_app(cfg, actions), ports["status"])
        assert vlb.serve(vlb.fake_llama(), ports["llama"])
        croot, bindir = root / "console", root / "bin"
        croot.mkdir(), bindir.mkdir()
        proc, base = vlb.start_console(croot, "statussite", ports, bindir)
        try:
            auth = croot / "home/.config/alice-console/auth.json"
            subprocess.run([sys.executable, str(HERE / "add_principal.py"), "katie", "--auth", str(auth)],
                           capture_output=True, text=True, check=True, timeout=60)
            sys.path.insert(0, str(vlb.APP_DIR))
            from backend import setup_links as sl
            tokens = [sl.mint(auth, "katie", "localhost", 3600, "verify") for _ in range(2)]
            base = base.replace("127.0.0.1", "localhost")
            fails = asyncio.run(run(base, out, cfg, actions, tokens))
        finally:
            proc.terminate()
            proc.wait(10)
            log = (croot / "console.log").read_text()
    for f in fails:
        print("FAIL", f)
    if fails:
        print(log[-2500:])
    print("OK" if not fails else f"{len(fails)} failure(s)", f"— screenshots in {out}")
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
