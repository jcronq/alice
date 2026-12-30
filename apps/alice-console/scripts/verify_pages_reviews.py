#!/usr/bin/env python3
"""Review pages in the console's Pages menu (computer) and Pages sheet (phone).

All loopback, invented data: this tree's console in front of the REAL status
site on a temporary STATUS_DIR. Per viewport, and with the device set to light
and to dark, without a reload in between:
  none   the menu and the top bar are as they were before review pages.
  few    a new page shows up by itself, first and marked as waiting; the top bar
         keeps its four pages; a tap opens /review/<slug>; after his answer it is
         among the answered ones, and opens with the answer shown.
  many   a few of each kind, and the rest on request with the menu still open;
         everything can be scrolled to, nothing is wider than the screen.
  gone   without the status site there is no script error.

  python3 apps/alice-console/scripts/verify_pages_reviews.py --out /tmp/pages-reviews
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[2] / "src"))
from verify_local_backends import fake_llama, free_port, serve, start_console  # noqa: E402
from verify_nav_redesign import login  # noqa: E402

KEY = "fake-key"
VIEWPORTS = (("computer", 1440, 900, False), ("phone", 390, 844, True))
PAGES = ["Bug list", "Resources", "Picture style", "Maps", "Engine notes", "Reading list"]
TITLES = ["Hear the shopkeeper's new voice", "Look at the new valley map",
          "Pick the sound that plays when a rare thing is found, out of the six that were made for it this week",
          "Read the first evening", "Choose a colour for the door"]
fails: list[str] = []


def check(ok: object, what: str) -> None:
    print(("ok    " if ok else "FAIL  ") + what, flush=True)
    if not ok:
        fails.append(what)


def start_site(tmp: Path):
    from status_site.server import Config, make_server
    os.environ["ALICE_MIND"] = str(tmp / "nomind")   # never this machine's own data
    cfg = Config(status_dir=tmp / "status", surface_dir=tmp / "surface", upload_dir=tmp / "uploads",
                 key=KEY, port=0, host="127.0.0.1")
    cfg.status_dir.mkdir()
    slugs = [t.lower().replace(" ", "-") for t in PAGES]
    (cfg.status_dir / "pages.json").write_text(json.dumps(
        [{"slug": "index", "title": "Overview"}, *({"slug": s, "title": t} for s, t in zip(slugs, PAGES))]))
    for s, t in zip(slugs, PAGES):
        (cfg.status_dir / f"{s}.md").write_text(f"# {t}\n\nText.\n")
    srv = make_server(cfg)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return cfg, srv


def add(cfg, slug: str, title: str, days_ago: float, state: str = "open") -> None:
    from status_site import review_items
    at = [days_ago]
    real, review_items._now = review_items._now, lambda: time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(time.time() - at[0] * 86400))
    try:
        review_items.save(cfg.status_dir, slug, {
            "title": title, "summary": "Something was made for you, and this page has everything there is to see of it.",
            "ask": "Is it right?", "approve_does": "It stays.", "link": "https://example.com/look"}, new=True)
        at[0] = max(0, days_ago - 0.5)
        if state == "closed":
            review_items.close(cfg.status_dir, slug)
        elif state != "open":
            review_items.answer(cfg.status_dir, slug, state, "" if state == "approve" else "Softer, please.", None, lambda i: None)
    finally:
        review_items._now = real


async def run(base: str, cfg, srv, out: Path) -> None:
    from playwright.async_api import async_playwright
    async with async_playwright() as p:
        browser = await p.chromium.launch(args=["--no-sandbox"])
        pages = []
        for scheme in ("dark", "light"):
            for tag, w, h, phone in VIEWPORTS:
                name = f"{tag}-{scheme}"
                shutil.rmtree(cfg.status_dir / "review-items", ignore_errors=True)
                ctx = await browser.new_context(viewport={"width": w, "height": h}, is_mobile=phone, has_touch=phone,
                                                color_scheme=scheme, device_scale_factor=2 if phone else 1)
                page = await ctx.new_page()
                errors: list[str] = []
                page.on("pageerror", lambda e, errors=errors: errors.append(str(e)))
                await login(page, base)
                await page.evaluate("window.notReloaded = true")
                opener, box = ("#pagesSheetBtn", "#pagesSheetList") if phone else ("#pagesMoreBtn", "#pagesMoreMenu")
                scroller = "#pagesSheet .sheet" if phone else box
                entries = page.locator(f"{box} > *")
                texts = lambda: entries.all_inner_texts()  # noqa: E731, B023
                top = lambda: page.locator("#pageTabs .page-tab").all_inner_texts()  # noqa: E731, B023

                async def closed() -> None:
                    if await page.locator(box).is_visible():
                        await page.keyboard.press("Escape")

                async def shot(what: str) -> None:
                    await page.screenshot(path=str(out / f"{name}-{what}.png"))

                await page.wait_for_selector(f"{box} .page-tab", state="attached")
                await page.click(opener)
                check(await texts() == (PAGES if phone else PAGES[4:]), f"{name}: none: the menu as before")
                await shot("none")

                add(cfg, "voice", TITLES[0], 0)
                add(cfg, "door", TITLES[4], 3, "approve")
                add(cfg, "evening", TITLES[3], 400, "modify")
                add(cfg, "map", TITLES[1], 9, "closed")
                await page.wait_for_selector(f'{box} [data-review="voice"]', timeout=12000)
                got = [t.replace("\n", " ") for t in await texts()]
                check(got[1].lower() == f"{TITLES[0]} waiting".lower() and got[-3].startswith(f"{TITLES[4]} Answered · ")
                      and got[-2].startswith(f"{TITLES[1]} Closed · ") and got[-1].startswith(f"{TITLES[3]} Changes asked · ") and got[-1].split()[-1].isdigit(),
                      f"{name}: few: waiting first, answered last, newest first, with dates: {got}")
                check(phone or await top() == PAGES[:4], f"{name}: few: the top bar keeps its pages")
                check(await page.locator(box).is_visible(), f"{name}: few: the open menu stayed open")
                await shot("few")

                await page.click(f'{box} [data-review="voice"]')
                await page.wait_for_selector('[data-testid="review-approve"]')
                check(page.url == f"{base}/review/voice" and not await page.locator(box).is_visible(), f"{name}: a tap opens the page")
                check(await page.locator('.tab[data-tab="tasks"].active').count(), f"{name}: Tasks is lit, as from Tasks")
                await page.click('[data-testid="review-approve"]')
                await page.wait_for_selector('[data-testid="review-settled"]')
                await page.wait_for_selector(f'{box} [data-review="voice"]:not(:has(.status))', state="attached", timeout=12000)
                await page.click(opener)
                check("waiting for your answer" not in " ".join(await texts()).lower(), f"{name}: after the answer nothing waits")
                check(page.url == f"{base}/review/voice" and await page.locator("#reviewPage").is_visible(), f"{name}: opening the menu leaves the page behind it")
                check(await page.locator(f'{box} [data-review="voice"].active').count() == 1, f"{name}: the open page is marked")
                await shot("answered")
                await page.click(f'{box} [data-review="evening"]')
                await page.wait_for_selector("text=You wrote: Softer, please.")
                check(True, f"{name}: an answered page opens with the answer")
                await page.screenshot(path=str(out / f"{name}-answered-page.png"), full_page=True)
                await page.evaluate("window.consoleActivateTab('chat')")

                for n in range(12):
                    add(cfg, f"wait-{n}", f"{TITLES[n % 5]} ({n + 1})", n + 1)
                for n in range(40):
                    add(cfg, f"done-{n}", f"{TITLES[n % 5]} ({n + 1})", n + 10, ("approve", "modify", "closed")[n % 3])
                await page.wait_for_selector(f'{box} [data-review="wait-0"]', state="attached", timeout=12000)
                await page.click(opener)
                count = lambda: page.locator(f"{box} .review-entry").count()  # noqa: E731, B023
                check(await count() == 10, f"{name}: many: five of each kind")
                check((await page.locator(f"{box} .menu-more").all_inner_texts()) == ["Show all 12", "Show older (39)"], f"{name}: many: says how many more")
                await shot("many")
                await page.click(f'{box} [data-more="waiting"]')
                check(await count() == 17 and await page.locator(box).is_visible(), f"{name}: many: all that wait, menu still open")
                check(await page.evaluate("document.activeElement.dataset.review") == "wait-5", f"{name}: many: the focus is on the first new one")
                await page.click(f'{box} [data-more="done"]')
                await page.wait_for_selector(f'{box} [data-review="done-20"]')
                await page.click(f'{box} [data-more="done"]')
                await page.wait_for_selector(f'{box} [data-review="done-39"]')
                check(await count() == 56 and not await page.locator(f"{box} .menu-more").count(), f"{name}: many: every one of them")
                await page.wait_for_timeout(5600)   # one poll
                check(await count() == 56, f"{name}: many: a poll leaves them there")
                last = page.locator(f'{box} [data-review="done-39"]')
                await last.scroll_into_view_if_needed()
                fits = await page.evaluate("""s => { const e = document.querySelector(s), r = e.getBoundingClientRect();
                    return r.top >= 0 && r.bottom <= innerHeight + 1 && e.scrollWidth <= e.clientWidth && document.documentElement.scrollWidth <= innerWidth; }""", scroller)
                check(fits, f"{name}: many: fits the screen and scrolls inside")
                if phone:
                    small = await page.locator(f"{box} > *:not(.menu-label)").evaluate_all("l => l.filter(e => e.getBoundingClientRect().height < 44).length")
                    check(small == 0, f"{name}: many: everything is big enough to tap")
                await shot("many-end")
                await closed()
                await page.click(opener)
                check(await count() == 10, f"{name}: many: folded again the next time")
                await closed()
                check(await page.evaluate("window.notReloaded"), f"{name}: all without a reload")
                check(not errors, f"{name}: no script errors {errors}")
                pages.append((name, page, errors))
        srv.shutdown()
        srv.server_close()
        await asyncio.sleep(12)
        for name, page, errors in pages:
            check(not errors and await page.locator("#profileBtn").is_visible(), f"{name}: status site gone: no script errors {errors}")
        await browser.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="pages-reviews-") as t:
        tmp = Path(t)
        cfg, srv = start_site(tmp)
        llama = free_port()
        serve(fake_llama(), llama)
        proc, base = start_console(tmp, "statussite", {"status": srv.server_address[1], "llama": llama}, tmp, {"ALICE_CONSOLE_VOICE": "off"})
        try:
            asyncio.run(run(base, cfg, srv, args.out))
        finally:
            proc.terminate()
            proc.wait(20)
    print(f"{len(fails)} failed" if fails else "all good")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
