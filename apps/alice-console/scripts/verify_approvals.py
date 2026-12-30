#!/usr/bin/env python3
"""What needs a yes, in the browser: the bar on every view, the page with both buttons, and what happens after. All loopback, all
invented: this tree's console on a temporary folder, requests written by Alice's own module (src/core/approvals.py), and that module says
what became of the answer. Pictures of the whole page, phone and desktop, for a light and a dark system.

  python3 apps/alice-console/scripts/verify_approvals.py --out /tmp/approval-shots"""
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
from verify_review_pages import seed, sign_in  # noqa: E402

PHONE = {"viewport": {"width": 390, "height": 844}, "device_scale_factor": 2, "is_mobile": True, "has_touch": True}
LONG = "Hi Kim,\n\n" + "\n\n".join(f"This is paragraph {i} of a longer letter, so that the page has to scroll on a phone." for i in range(1, 16)) + "\n\nSee you soon."
SW = """async (code) => {
  const got = {}, shown = [], posts = [];
  const self = { addEventListener: (n, f) => { got[n] = f; }, location: { origin: "https://c.example" }, navigator: {}, skipWaiting() {},
    registration: { showNotification: async (t, o) => { shown.push([t, o]); } },
    clients: { matchAll: async () => [], openWindow: async (u) => { posts.push(["open", u]); } } };
  let answer = { ok: true, status: 200 };
  const fetch = async (u, o) => { posts.push([u, JSON.parse(o.body)]); return answer; };
  new Function("self", "fetch", code)(self, fetch);
  const run = async (n, e) => { let p; got[n]({ ...e, waitUntil: (x) => { p = x; } }); await p; };
  await run("push", { data: { json: () => ({ title: "Send it?", body: "b", url: "/approve/20261228-0011223344556677", digest: "d1", tag: "alice-task:yes-1" }) } });
  const note = { close() {}, tag: "alice-task:yes-1", data: shown[0][1].data };
  await run("notificationclick", { action: "decline", notification: note });
  await run("notificationclick", { action: "look", notification: note });
  await run("notificationclick", { action: "", notification: note });
  answer = { ok: false, status: 401 };
  await run("notificationclick", { action: "decline", notification: note });
  await run("push", { data: { json: () => ({ title: "Alice", body: "hello", url: "/#chat" }) } });
  return { actions: shown[0][1].actions.map((a) => a.action), posts, failed: shown[1][0], plain: "actions" in shown[2][1] };
}"""


async def run(base: str, box, tmp: Path, out: Path) -> list[str]:
    from PIL import Image
    from playwright.async_api import async_playwright

    fails: list[str] = []

    def check(ok: object, what: str) -> None:
        print("ok   " if ok else "FAIL ", what, flush=True)
        if not ok:
            fails.append(what)

    async def wait_for(want, what: str) -> None:
        end = time.monotonic() + 20
        while not want() and time.monotonic() < end:
            await asyncio.sleep(0.2)
        check(want(), what)

    Image.new("RGB", (1200, 800), "#335577").save(tmp / "Garden plan.png")
    (tmp / "Letter.txt").write_text("The letter as a file.\n")
    (tmp / "List.csv").write_text("a,b\n")

    def ask(**kw):
        return box.ask(**{"kind": "demo", "title": "Send a picture to Kim?", "does": "Kim gets “Garden plan.png” on Signal, once, with the words below.",
                          "text": "Here is the plan you asked for.", "files": [tmp / "Garden plan.png"], "payload": {"to": "kim"}, **kw})

    async with async_playwright() as p:
        browser = await p.chromium.launch(args=["--no-sandbox"])
        errors: list[str] = []
        for scheme in ("dark", "light"):
            ctx = await browser.new_context(**PHONE, color_scheme=scheme)
            pg = await ctx.new_page()
            pg.on("pageerror", lambda e: errors.append(str(e)))

            async def shot(name: str) -> None:
                await pg.wait_for_timeout(300)
                wide = await pg.evaluate("document.documentElement.scrollWidth > innerWidth")
                check(not wide, f"{scheme} {name}: no sideways scroll")
                await pg.screenshot(path=str(out / f"phone-{scheme}-{name}.png"), full_page=True)

            r = ask()
            # Signed out, from a notification: sign in, and he is there.
            await pg.goto(f"{base}/approve/{r.id}")
            await sign_in(pg)
            await pg.wait_for_selector("#yesView >> text=If you approve")
            check(await pg.locator("#yesBar").is_hidden(), f"{scheme}: no bar about the page he is on")
            await pg.wait_for_function("() => document.querySelector('#yesView img')?.naturalWidth > 0")
            await shot("1-request")
            await wait_for(lambda: box.told(r.id), f"{scheme}: opened, so Signal needn't")
            await open_tab(pg, "chat")
            await pg.wait_for_selector("#yesBar:visible")
            await shot("2-chat-with-bar")
            await pg.tap("#yesBar")
            await pg.wait_for_selector("#yesView >> text=If you approve")
            check(pg.url.endswith(f"/approve/{r.id}"), f"{scheme}: one tap opens it")
            await pg.tap("[data-answer=approve]")
            await pg.wait_for_selector("[data-testid=yes-settled] >> text=You approved this.")
            check(await pg.locator("[data-answer]").count() == 0, f"{scheme}: the buttons are gone")
            await shot("3-approved")
            yes = box.take(r.id, kind="demo")
            check(yes is not None and yes.payload == {"to": "kim"} and box.take(r.id, kind="demo") is None, f"{scheme}: a yes, once")

            a, b = ask(title="Send the letter to Kim?", does="Kim gets the letter by mail.", text=LONG, files=[tmp / "Letter.txt", tmp / "List.csv"],
                       why="It goes to somebody outside the house."), ask(title="Order the filter?", does="I order one filter for 12 dollars.", text="", files=[])
            await open_tab(pg, "tasks")
            await pg.wait_for_selector("#yesList .task-card >> nth=1")
            check(await pg.locator("#yesBarHead").inner_text() == "2 things need your yes", f"{scheme}: two, counted")
            check(int(await pg.locator("#tasksBadgeMobile").inner_text()) >= 2, f"{scheme}: and in the number on Tasks")
            await shot("4-tasks")
            await pg.tap(f'#yesList a[href="/approve/{a.id}"]')
            await pg.wait_for_selector("#yesView >> text=Word for word")
            free = """() => { const b = document.querySelector('[data-answer=approve]').getBoundingClientRect(), bar = document.querySelector('#bottomBar').getBoundingClientRect();
                const top = document.elementFromPoint(b.x + b.width / 2, b.y + b.height / 2); return b.bottom <= bar.top + 1 && top.dataset.answer === 'approve'; }"""
            check(await pg.locator("text=2 files are further down.").is_visible(), f"{scheme}: he is told of the files below")
            check(await pg.evaluate(free), f"{scheme}: the buttons are in reach though the text is long")
            await pg.screenshot(path=str(out / f"phone-{scheme}-5-long-top.png"))
            await shot("6-long-whole")
            # Changed after it was shown.
            path = box.folder / a.id / "request.json"
            before = path.read_text()
            path.write_text(before.replace("by mail", "by post"))
            await pg.tap("[data-answer=approve]")
            await pg.wait_for_selector("#yesErr:visible >> text=changed after it was shown")
            await pg.wait_for_selector("#yesView >> text=by post")
            check(box.state(a.id) == "open" and await pg.locator("#yesErr").is_visible(), f"{scheme}: not approved, and he sees the new words and why")
            await shot("7-changed")
            await pg.tap("[data-answer=decline]")
            await pg.wait_for_selector("text=You declined this. Nothing happens.")
            check(box.state(a.id) == "declined", f"{scheme}: declined")
            await shot("8-declined")
            # Settled elsewhere while it is open here.
            await pg.goto(f"{base}/approve/{b.id}")
            await pg.wait_for_selector("[data-answer=approve]")
            box.heard(b.id, b.digest, "approve", "owner")
            await pg.wait_for_selector("text=You answered this on Signal.")
            c = ask(title="Old one?", files=[])
            await pg.goto(f"{base}/approve/{c.id}")
            await pg.wait_for_selector("[data-answer=approve]")
            box.withdraw(c.id)
            await pg.wait_for_selector("text=This isn't needed any more.")
            await shot("9-withdrawn")
            await ctx.close()

        # In the iPhone app: no bar, its own title.
        ctx = await browser.new_context(**PHONE, user_agent="Mozilla/5.0 (iPhone; CPU iPhone OS 18_5 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148 AliceApp/1")
        pg = await ctx.new_page()
        await pg.goto(f"{base}/login")
        await sign_in(pg)
        await pg.wait_for_selector("alice-chat")
        await pg.wait_for_load_state("load")
        r = ask()
        await pg.goto(f"{base}/approve/{r.id}")
        await pg.wait_for_selector("[data-answer=approve]")
        check(await pg.locator("#yesBar").is_hidden() and await pg.locator("#mobileTitle").text_content() == "Needs your yes", "in the app: its own bar and title")
        await pg.screenshot(path=str(out / "in-app-request.png"), full_page=True)
        menu = await (await ctx.request.get(f"{base}/api/nav/app")).json()
        check([y["id"] for y in menu["yes"]] == [r.id], "the app's first screen gets it")

        ctx = await browser.new_context(viewport={"width": 1440, "height": 900})
        pg = await ctx.new_page()
        await pg.goto(f"{base}/login")
        await sign_in(pg)
        await pg.wait_for_selector("#yesBar:visible")
        await pg.screenshot(path=str(out / "desktop-chat.png"))
        await pg.click("#yesBar")
        await pg.wait_for_selector("[data-answer=approve]")
        await pg.go_back()
        await pg.wait_for_selector("alice-chat:visible")
        await pg.go_forward()
        await pg.wait_for_selector("[data-answer=approve]:visible")
        await pg.screenshot(path=str(out / "desktop-request.png"), full_page=True)

        sw = await pg.evaluate(SW, (HERE.parent / "frontend/sw.js").read_text())
        url = "/api/approvals/20261228-0011223344556677/answer"
        check(sw["actions"] == ["decline", "look"], "the notification's buttons in a browser: decline, or look")
        check(sw["posts"][0] == [url, {"action": "decline", "digest": "d1"}] and [x[0] for x in sw["posts"][1:3]] == ["open", "open"], f"what they do {json.dumps(sw['posts'])}")
        check(sw["failed"] == "That didn't go through" and not sw["plain"], "a lost answer is said, other notifications have no buttons")
        check(not errors, f"no script errors {errors}")
        await browser.close()
    return fails


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=Path, default=Path("/tmp/approval-shots"))
    out = ap.parse_args().out
    out.mkdir(parents=True, exist_ok=True)
    from core import approvals

    with tempfile.TemporaryDirectory(prefix="approvals-") as t:
        tmp = Path(t)
        _cfg, status_port = seed(tmp, None)
        llama = free_port()
        serve(fake_llama(), llama)
        extra = {"HTTPS_PROXY": "http://127.0.0.1:9", "https_proxy": "http://127.0.0.1:9", "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost",
                 "ALICE_CONSOLE_VOICE": "off", "ALICE_CONSOLE_APPROVALS_DIR": str(tmp / "approvals"), "ALICE_CONSOLE_APPROVALS_PUB": str(tmp / "ro/approvals.pub")}
        proc, base = start_console(tmp, "statussite", {"status": status_port, "llama": llama}, tmp, extra)
        box = approvals.Box(tmp / "approvals", key=tmp / "ro/approvals.pub", writable=lambda p: False)
        try:
            fails = asyncio.run(run(base.replace("127.0.0.1", "localhost"), box, tmp, out))
        finally:
            proc.terminate()
            proc.wait(20)
    print(f"{len(fails)} failed" if fails else "all fine")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
