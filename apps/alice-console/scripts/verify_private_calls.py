#!/usr/bin/env python3
"""Playwright pass for the words of private calls: this tree's console in front of this tree's real
status site, both on loopback with throwaway folders. Everything said in it is invented.

  * phone and computer: the owner sees both halves, each message says that only they do; what
    isn't kept shows the marker
  * during a call: his words are there at once; hers replace the marker as soon as they are kept
  * the loudspeaker reads a new answer aloud, but never one from a private call
  * menu: no "edit" or "rewind" for such a message; deleting a call's words asks first
  * account page: the calls with their times, deleting one or all, asks first
  * the status site's own chat page has the marker, and nothing at all without the key

    python3 apps/alice-console/scripts/verify_private_calls.py --out /tmp/private-calls-shots
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(Path(__file__).resolve().parent), str(REPO / "src"), str(REPO / "apps/alice-console"), str(REPO)]
import verify_local_backends as vlb  # noqa: E402

from backend.calls.kept import Kept  # noqa: E402
from backend.calls.private import SAID  # noqa: E402
from status_site._sse import SectionBroadcaster  # noqa: E402
from status_site.server import Config, make_server, section_renderers  # noqa: E402
from tests import esm_sh  # noqa: E402

KEY = "fake-key"  # what verify_local_backends gives the console
CALL, OLD, NOW = ("talk-" + c * 32 for c in "abc")
WORDS = ("orchid", "harbour", "heron")
TALK = [("him", "Did the letter from the orchid society come?"),
        ("her", "It did, this morning. They like your harbour picture and want it for the spring issue."),
        ("him", "Good. Don't tell anybody yet, it's a surprise."),
        ("her", "My lips are sealed. Shall I put the deadline in your own calendar? It's the …")]


def stamp(minutes_ago: float, *, hers=False) -> str:
    t = datetime.now().astimezone() - timedelta(minutes=minutes_ago)
    s = t.strftime("%Y-%m-%dT%H:%M:%S%z")
    return s[:-2] + ":" + s[-2:] if hers else s


def his(key: str, at: str, text=SAID) -> dict:
    return {"id": f"id-{key}", "client_id": key, "from": "jason", "at": at, "text": text, "input": "voice", "speaker": "jason",
            "voice_mode": "call"}


def hers(key: str, at: str, text=SAID, **more) -> dict:
    return {"id": key, "from": "alice", "at": at, "text": text, "kind": "reply", "by": "quick", **more}


def start(root: Path) -> tuple[Config, str, Kept]:
    status, words = root / "status", Kept(root / "words")
    status.mkdir()
    (status / "index.md").write_text("# Overview\n")
    (status / "pages.json").write_text('[{"slug":"index","title":"Overview"}]')
    rows = [{"id": f"n{i}", "from": "alice", "at": stamp(300 - i), "text": f"Earlier note {i}."} for i in range(6)]
    rows += [his("old", stamp(120)), hers("old-a", stamp(119.9, hers=True))]        # not kept any more
    for i, (who, text) in enumerate(TALK):
        at = stamp(30 - i / 5, hers=who == "her")
        rows.append((his if who == "him" else hers)(f"c{i}", at))
        words.put("jason", CALL, f"c{i}", text, who, at=time.time() - 60 * (30 - i / 5))
    rows += [his("open", stamp(28), "Hi Sam! Alice, can you turn the light on?"), hers("open-a", stamp(27.9, hers=True), "It's on."),
             {"id": "t1", "from": "jason", "at": stamp(5), "text": "Did the filter arrive?"},
             {"id": "t2", "from": "alice", "at": stamp(4, hers=True), "text": "Yes, it's in the hall."}]
    words.put("jason", OLD, "gone", "The heron is back.", "him", at=time.time() - 86400 * 2)
    (status / ".chat.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    cfg = Config(status_dir=status, surface_dir=root / "surface", upload_dir=root / "up", key=KEY, port=0, host="127.0.0.1",
                 sse_tick_seconds=0.3)
    srv = make_server(cfg)
    cfg.broadcaster = SectionBroadcaster(section_renderers(cfg), tick_seconds=0.3)
    cfg.broadcaster.start()
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return cfg, f"http://127.0.0.1:{srv.server_address[1]}", words


async def login(page, base):
    await page.goto(f"{base}/login")
    await page.fill("#username", "jason")
    await page.fill("#password", vlb.PASSWORD)
    await page.click('.login-form button[type="submit"]')
    await page.wait_for_selector("#profileBtn", timeout=10000)
    await page.wait_for_function("() => document.querySelector('alice-chat')?._marked", timeout=10000)
    await page.locator("alice-chat .chat-bubble", has_text="in the hall").wait_for(timeout=10000)


async def run(base: str, site: str, cfg: Config, words: Kept, out: Path) -> list[str]:
    from playwright.async_api import async_playwright

    fails: list[str] = []

    def check(ok, what):
        print(("ok   " if ok else "FAIL ") + what)
        if not ok:
            fails.append(what)

    def add(row):
        with cfg.chat_log.open("a") as fh:
            fh.write(json.dumps(row) + "\n")

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage",
                                                               "--autoplay-policy=no-user-gesture-required"])
        errors: list[str] = []
        phone = await browser.new_context(viewport=vlb.PHONE, has_touch=True, is_mobile=True, device_scale_factor=2)
        desk = await browser.new_context(viewport={"width": 1440, "height": 900})
        await esm_sh.serve(desk)
        pages = {"phone": await phone.new_page(), "computer": await desk.new_page()}
        read_out: list[str] = []
        for name, page in pages.items():
            page.on("pageerror", lambda e: errors.append(str(e)))
            await login(page, base)
            log = page.locator("alice-chat .chat-log")
            for _, text in TALK:
                check(await log.locator(".chat-bubble", has_text=text).count() == 1, f"{name}: {text[:24]}…")
            check(await log.locator(".private-tag", has_text="only you see this").count() == 4, f"{name}: four say that only he sees them")
            check(await log.locator(".private-tag", has_text="🔒 private").count() == 2 and await log.get_by_text(SAID).count() == 2,
                  f"{name}: what isn't kept shows the marker")
            check(await log.locator(".chat-bubble", has_text="It's on.").locator(".private-tag").count() == 0, f"{name}: a careful one says nothing")
            await page.screenshot(path=str(out / f"{name}-chat.png"))
        page = pages["computer"]
        page.on("request", lambda r: read_out.append(r.post_data or "") if "/api/voice/speak" in r.url else None)
        log = page.locator("alice-chat .chat-log")

        # A call is going on: another part of the console writes the words, this page only hears of it.
        await page.evaluate("() => { const a = document.querySelector('alice-chat'); a._speakOn = true; a._speakSince = Date.now() / 1000 - 1; }")
        words.put("jason", NOW, "now", "The heron stands at the harbour.", "him")
        add(his("now", stamp(0)))
        await log.locator(".chat-bubble", has_text="The heron stands").wait_for(timeout=8000)
        check(True, "during a call his words are there")
        add(hers("now-a", stamp(0, hers=True)))
        await log.locator(".chat-bubble", has_text=SAID).nth(2).wait_for(timeout=8000)
        words.put("jason", NOW, "now-a", "I'll wave to the heron.", "her")
        await log.locator(".chat-bubble", has_text="wave to the heron").wait_for(timeout=15000)
        check(await log.locator(".chat-bubble", has_text=SAID).count() == 2, "hers take the place of the marker")
        await page.screenshot(path=str(out / "computer-during-a-call.png"))
        add({"id": "loud", "from": "alice", "at": stamp(0, hers=True), "text": "The laundry is done.", "kind": "reply"})
        await log.locator(".chat-bubble", has_text="laundry").wait_for(timeout=8000)
        for _ in range(60):
            if any("laundry" in x for x in read_out):
                break
            await page.wait_for_timeout(100)
        check(any("laundry" in x for x in read_out), "a new answer is read aloud")
        check(not any(w in x for x in read_out for w in (*WORDS, "private")), f"…but nothing from a private call {read_out if len(read_out) < 9 else ''}")

        sheet = page.locator("alice-chat .msg-sheet")
        await log.locator(".chat-bubble", has_text=TALK[1][1]).click(button="right")
        await sheet.locator('[data-action="forget-call"]').wait_for(timeout=4000)
        check(await sheet.locator('[data-action="edit"], [data-action="rewind"]').count() == 0, "it can't be edited or sent again")
        await sheet.locator('[data-action="forget-call"]').click()
        await sheet.get_by_text("Delete all that was said in private on this call").wait_for(timeout=4000)
        check(len(words.calls("jason")) == 3, "deleting asks first")
        await page.screenshot(path=str(out / "computer-delete-call.png"))
        await sheet.locator('[data-action="back"]').click()

        page = pages["phone"]
        asked: list[str] = []
        answer = {"yes": False}

        async def dialog(d):
            asked.append(d.message)
            await (d.accept() if answer["yes"] else d.dismiss())

        page.on("dialog", dialog)
        await page.goto(f"{base}/#account")
        await page.reload()
        section = page.locator("#privateCallsSection")
        if not await section.is_visible():
            await page.locator("#profileBtn").tap()
            await page.locator('.menu-item[data-tab="account"]').tap()
        await section.wait_for(timeout=8000)
        await section.scroll_into_view_if_needed()
        check(await section.locator("li").count() == 3, "account page: three calls")
        await page.screenshot(path=str(out / "phone-account.png"))
        await section.locator("li button").nth(1).tap()
        await page.wait_for_timeout(500)
        check(len(asked) == 1 and len(words.calls("jason")) == 3, "saying no keeps them")
        answer["yes"] = True
        await section.locator("li button").nth(1).tap()
        await page.locator("#privateCallsMsg", has_text="Deleted").wait_for(timeout=5000)
        check([c["id"] for c in words.calls("jason")] == [NOW, OLD], "one is deleted")
        await pages["computer"].locator("alice-chat .chat-bubble", has_text=TALK[0][1]).wait_for(state="detached", timeout=8000)
        check(True, "and gone from a page that is open elsewhere")
        await pages["computer"].screenshot(path=str(out / "computer-deleted.png"))
        await page.locator("#privateCallsAllBtn").tap()
        await section.wait_for(state="hidden", timeout=5000)
        check(words.calls("jason") == [] and len(asked) == 3, "then all")

        other = await desk.new_page()
        await other.goto(f"{site}/?k={KEY}#chat")
        await other.locator("alice-chat .chat-bubble", has_text="laundry").wait_for(timeout=10000)
        seen = await other.locator("alice-chat .chat-log").inner_text()
        check(SAID in seen and not any(w in seen for w in WORDS), "status site: the marker")
        nobody = await (await browser.new_context(viewport=vlb.PHONE)).new_page()
        await esm_sh.serve(nobody)
        await nobody.goto(f"{site}/#chat")
        await nobody.wait_for_timeout(2500)
        text = await nobody.evaluate("() => document.body.innerText + (document.querySelector('alice-chat')?.shadowRoot?.textContent || '')")
        check(not any(w in text for w in (*WORDS, SAID, "laundry", "filter", "Earlier note")), "status site without the key: nothing")
        await nobody.screenshot(path=str(out / "status-site-without-key.png"))
        check(not errors, f"no page errors {errors[:3]}")
        await browser.close()
    return fails


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=Path, default=Path("/tmp/private-calls-shots"))
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        cfg, site, words = start(root)
        ports = {"status": int(site.rsplit(":", 1)[1]), "llama": vlb.free_port()}
        proc, base = vlb.start_console(root, "statussite", ports, root, extra_env={
            "ALICE_CONSOLE_PRIVATE_DIR": str(root / "words"), "ALICE_CONSOLE_VOICE": "fake"})
        try:
            fails = asyncio.run(run(base, site, cfg, words, args.out))
        finally:
            proc.terminate()
            proc.wait(10)
        logged = (root / "console.log").read_text()
        if any(w in logged for w in WORDS) or KEY + "&before" in logged:
            fails.append("the console's log has words of it, or the key")
    print("FAILED: " + "; ".join(fails) if fails else f"all checks passed, screenshots in {args.out}")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
