#!/usr/bin/env python3
"""A new task and its notification, from ``status-review`` to the browser. All loopback, all invented: the real status
site and this tree's console on a temporary directory. The browser's notifications and app number are stand-ins, no
device is subscribed, and the console's way out is a dead proxy. Checks:
  known        what waited before is counted and not told; a new item is, with nothing but its title;
  a page left open  sees nothing by itself: a changed page tells again;
  opened       its notification goes, in the browser that opens it and (by the answer the app gets) everywhere; the number stays;
  answered     the number goes too;
  a to-do      its address opens the list at that line.
The wording under Profile & sign-in is in the pictures, the whole page.

  python3 apps/alice-console/scripts/verify_task_alerts.py --out /tmp/task-alert-shots"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[2] / "src"))
from _nav import open_tab  # noqa: E402
from verify_local_backends import fake_llama, free_port, serve, start_console  # noqa: E402
from verify_push import GRANTED, STUB_SUBSCRIBE  # noqa: E402
from verify_review_pages import seed, sign_in  # noqa: E402

VIEWS = (("phone", 390, 844), ("desktop", 1440, 900))
STUB = """(() => {
  window.goneNotes = []; window.number = null;
  const note = (tag) => ({ tag, close() { window.goneNotes.push(tag); window.notes = window.notes.filter((n) => n.tag !== tag); } });
  window.notes = [note("alice-chat"), note("alice-task:review-new-map"), note("alice-task:review-long-gone")];
  ServiceWorkerRegistration.prototype.getNotifications = async () => [...window.notes];
  Object.defineProperty(Navigator.prototype, "setAppBadge", { value: async (n) => { window.number = n; }, configurable: true });
})();"""


async def run(base: str, cfg, out: Path) -> list[str]:
    from playwright.async_api import async_playwright
    from status_site import review_items
    from status_site.cli import _asks_path, _write_asks

    fails: list[str] = []

    def check(ok: object, what: str) -> None:
        print("ok   " if ok else "FAIL ", what, flush=True)
        if not ok:
            fails.append(what)

    async with async_playwright() as p:
        browser = await p.chromium.launch(args=["--no-sandbox"])
        ctxs = {}
        for tag, w, h in VIEWS:
            ctxs[tag] = await browser.new_context(viewport={"width": w, "height": h})
            await ctxs[tag].add_init_script(STUB_SUBSCRIBE + GRANTED)
            pg = await ctxs[tag].new_page()
            await pg.goto(f"{base}/login")
            await sign_in(pg)
            await pg.wait_for_selector("alice-chat")
            await open_tab(pg, "account")
            await pg.click("#notifyToggle")
            await pg.wait_for_selector('#notifyState[data-state="on"]')
            check("one for every new task" in await pg.locator("#notifyHelp").inner_text(), f"{tag}: says what one is told")
            await pg.screenshot(path=str(out / f"{tag}-account.png"), full_page=True)
            await pg.click("#notifyToggle")
            await pg.wait_for_selector('#notifyState[data-state="off"]')
            await pg.close()
        req = ctxs["phone"].request

        async def alerts() -> dict:
            return await (await req.get(f"{base}/api/tasks/alerts")).json()

        async def until(want, what: str) -> dict:
            end = time.monotonic() + 60
            while not want(a := await alerts()) and time.monotonic() < end:
                await asyncio.sleep(0.5)
            check(want(a), f"{what}: {a if not want(a) else 'yes'}")
            return a

        def ids(a: dict) -> list[str]:
            return [x["id"] for x in a["alerts"]]

        first = await until(lambda a: a["known"], "known")
        check(first["alerts"] == [] and first["badge"] == len(review_items.open_items(cfg.status_dir)), "what waited before is counted, not told")
        n = first["badge"]
        spec = {"title": "Look at the new map", "summary": "The valley is redrawn. Private words that belong on the page only.",
                "ask": "Is this the map?", "approve_does": "It is used.", "link": "The map=/maps"}
        review_items.save(cfg.status_dir, "new-map", spec, new=True)
        a = await until(lambda a: ids(a) == ["review-new-map"], "the new item is told")
        check(a["alerts"][0]["title"] == "Look at the new map" and a["badge"] == n + 1 and "Private" not in json.dumps(a), "with its title only")

        away = await ctxs["desktop"].new_page()
        await away.goto(f"{base}/review/new-map")
        await away.wait_for_selector("#reviewPage >> text=Is this the map?")
        await until(lambda a: ids(a) == [] and a["badge"] == n + 1, "opened on the desktop: told no more, still counted")
        review_items.save(cfg.status_dir, "new-map", {"summary": "The valley is redrawn, and this sentence is corrected."}, new=False)
        await asyncio.sleep(35)
        check(ids(await alerts()) == [], "a corrected sentence tells nobody")
        review_items.save(cfg.status_dir, "new-map", {"ask": "And the river?"}, new=False)
        await until(lambda a: ids(a) == ["review-new-map"], "a new question does, though the page was left open")
        await away.wait_for_selector("#reviewPage >> text=And the river?")

        phone = await ctxs["phone"].new_page()
        errors: list[str] = []
        phone.on("pageerror", lambda e: errors.append(str(e)))
        await phone.add_init_script(STUB)
        await phone.goto(f"{base}/#chat")
        await phone.wait_for_function("() => window.goneNotes.length === 1")
        check(await phone.evaluate("window.goneNotes") == ["alice-task:review-long-gone"], "a notification of something settled is taken away, others stay")
        check(await phone.evaluate("window.number") == n + 1, "the number on the app")
        await phone.goto(f"{base}/review/new-map")
        await phone.wait_for_function("() => window.goneNotes.includes('alice-task:review-new-map')")
        check(await phone.evaluate("window.notes.map((n) => n.tag)") == ["alice-chat"], "opened: its notification goes, the chat's stays")
        await phone.screenshot(path=str(out / "phone-review.png"), full_page=True)
        review_items.close(cfg.status_dir, "new-map")
        await phone.wait_for_function(f"() => window.number === {n}", timeout=60000)
        check(True, "settled elsewhere: the number goes down by itself")

        _write_asks(_asks_path(cfg.status_dir), [{"id": "ab12cd34", "text": "**Pick a day**: for the trip", "created": "2026-01-01T10:00:00+00:00", "resolved": False}])
        a = await until(lambda a: ids(a) == ["ask-ab12cd34"], "an ask is told too")
        if a["alerts"]:
            await phone.goto(base + a["alerts"][0]["path"])
            await phone.wait_for_selector("#woyList .task-card.flash >> text=Pick a day")
            await until(lambda a: ids(a) == [], "its address opens the list at that line")
            await phone.screenshot(path=str(out / "phone-ask.png"), full_page=True)
        check(not errors, f"no script errors {errors}")
        await browser.close()
    return fails


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=Path, default=Path("/tmp/task-alert-shots"))
    out = ap.parse_args().out
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="task-alerts-") as t:
        cfg, status_port = seed(Path(t), None)
        llama = free_port()
        serve(fake_llama(), llama)
        no_way_out = {"HTTPS_PROXY": "http://127.0.0.1:9", "https_proxy": "http://127.0.0.1:9", "NO_PROXY": "127.0.0.1,localhost",
                      "no_proxy": "127.0.0.1,localhost", "ALICE_CONSOLE_VOICE": "off"}
        proc, base = start_console(Path(t), "statussite", {"status": status_port, "llama": llama}, Path(t), no_way_out)
        try:
            fails = asyncio.run(run(base.replace("127.0.0.1", "localhost"), cfg, out))
        finally:
            proc.terminate()
            proc.wait(20)
    print(f"{len(fails)} failed" if fails else "all fine")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
