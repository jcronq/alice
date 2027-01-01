#!/usr/bin/env python3
"""Pages in a real browser: the documents the owner and Alice write together. Phone (390 wide, touch) and computer.

All on loopback, with made-up text: this tree's console, a throwaway mind, and a fake Alice who works through
``bin/page`` (pages_demo.FakeAlice). Nothing live, no model.

  empty    a new install's Pages says what it is for; the first page is made there and written in.
  tap      a tap on a paragraph gives its buttons, big enough and at the lower edge on a phone; comment, edit, quote in chat.
  comment  on a selected passage: marked in the text, answered by Alice, found again after changes, or said to have changed.
  changes  a word diff; seen one by one and all at once, undone; suggestions stay until they are decided.
  history  an old version, two compared, one brought back as a new one.
  offline  what is written without a connection is kept, also over a reload, and arrives once.
  two      the same part written on two devices: both texts are there.
  thread   replies to replies in two branches, twelve deep, folded; nothing is wider than the phone.
  notify   a tap on a notification opens the page at the answer and marks it: app closed, signed out, open somewhere else, or
           open on an older state, and in the iPhone app's frame; the app says which page is in front; "on it" and nothing more.
  outside  HTML and scripts in a page are text.
  old      a page from before opens the same way at its old address; one a program keeps up stays as it is.
  mounted  the part by itself in a narrow box, with pages from somewhere else.

  python3 apps/alice-console/scripts/verify_pages.py --out /tmp/pages-shots [--part tap ...]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from _nav import open_tab  # noqa: E402
from pages_demo import APP, FakeAlice, block, core, garden, old_pages, passage, select, sign_in, start  # noqa: E402

VIEWPORTS = (("phone", 390, 844, True), ("computer", 1280, 900, False))
fails: list[str] = []


def check(ok: object, what: str) -> None:
    print(("ok    " if ok else "FAIL  ") + what, flush=True)
    if not ok:
        fails.append(what)


class House:
    """One browser on the throwaway app; each part starts with a fresh mind."""

    def __init__(self, browser, base: str, mind: Path, out: Path, tag: str, size: tuple[int, int], phone: bool) -> None:
        self.browser, self.base, self.mind, self.out, self.tag, self.size, self.phone = browser, base, mind, out, tag, size, phone
        self.pages, self.errors = core.Pages(mind), []

    def fresh(self) -> None:
        for folder in ("inner/pages", "inner/surface", "inner/status"):
            shutil.rmtree(self.mind / folder, ignore_errors=True)
        (self.mind / "inner/surface").mkdir(parents=True)

    async def open(self, route: str, scheme: str = "light"):
        ctx = await self.browser.new_context(viewport={"width": self.size[0], "height": self.size[1]}, is_mobile=self.phone, has_touch=self.phone,
                                             device_scale_factor=2 if self.phone else 1, color_scheme=scheme, service_workers="block")
        page = await ctx.new_page()
        page.on("pageerror", lambda e: self.errors.append(str(e)))
        await sign_in(page, self.base, route)
        return page

    async def shot(self, page, name: str) -> None:
        await page.screenshot(path=str(self.out / f"{self.tag}-{name}.png"))

    def check(self, ok: object, what: str) -> None:
        check(ok, f"{self.tag}: {what}")

    async def until(self, what, seconds: float = 15):
        """Python-side: the app's rules for scripts don't allow wait_for_function."""
        for _ in range(int(seconds * 5)):
            got = what()
            if asyncio.iscoroutine(got):
                got = await got
            if got:
                return got
            await asyncio.sleep(0.2)
        return None

    def blocks(self, page: str = "garden-plan") -> list[str]:
        return [b["md"] for b in self.pages.load(page)["blocks"]]


def body(page, text: str):
    return page.locator(".sp-block[data-block]", has_text=text).first.locator(".sp-body")


async def wide(page) -> bool:
    return await page.evaluate("document.documentElement.scrollWidth <= innerWidth")


async def empty(h: House) -> None:
    (h.mind / "personae.yml").write_text("agent:\n  name: Juno\nuser:\n  name: Robin\n")
    page = await h.open("#pages")
    said = await page.locator(".sp-list .sp-quiet").inner_text()
    (h.mind / "personae.yml").unlink()
    h.check("write together" in said and "Ask Juno" in said and "New page" in said and " her " not in said, f"empty: says what it is for: {said!r}")
    h.check(await page.locator('.tab[data-tab="pages"] >> visible=true').count() == 1, "empty: one way in, called Pages")
    h.check((await page.locator("#pagesRest").inner_text()).strip() == "", "empty: nothing of the author's")
    await h.shot(page, "empty")
    await page.get_by_role("button", name="New page").click()
    await page.get_by_label("Title of the new page").fill("Trip to the lake")
    await page.get_by_role("button", name="Make it").click()
    await page.get_by_role("button", name="Write something").click()
    await page.get_by_label("New text").fill("We leave on Friday.\n\n- Tent\n- Lamp")
    await page.get_by_role("button", name="Done", exact=True).click()
    h.check(await h.until(lambda: h.blocks("trip-to-the-lake") == ["We leave on Friday.", "- Tent\n- Lamp"]), "empty: what is written there is a page with two blocks")
    await page.wait_for_selector(".sp-md li")
    h.check(h.pages.view("trip-to-the-lake")["changes"] == [], "empty: the owner's own words aren't marked as new")


async def tap(h: House) -> None:
    garden(h.mind)
    page = await h.open("#page/garden-plan")
    await page.wait_for_selector(".sp-block")
    await body(page, "The timer needs").click()
    bar = page.locator(".sp-dock" if h.phone else ".sp-tools")
    await bar.get_by_role("button", name="Comment", exact=True).wait_for()
    boxes = [await b.bounding_box() for b in await bar.locator("button:visible, summary:visible").all()]
    if h.phone:
        h.check(all(b["height"] >= 44 and b["width"] >= 40 for b in boxes), "tap: the buttons are big enough for a finger")
        h.check(all(b["height"] < 50 for b in boxes), "tap: each on one line")
        foot = await page.locator("#bottomBar").bounding_box()
        h.check(all(h.size[1] * 0.75 < b["y"] and b["y"] + b["height"] <= foot["y"] for b in boxes), "tap: and at the lower edge, over the tab bar")
        pill = page.locator(".sp-seen").first
        seen = await pill.evaluate("""n => { const r = n.getBoundingClientRect(), a = getComputedStyle(n, "::after");
            return [r.height, r.height - parseFloat(a.top) - parseFloat(a.bottom)]; }""")
        h.check(seen[0] <= 30 and seen[1] >= 44, f"tap: Seen is flat to look at and big to touch {seen}")
    h.check(all(0 <= b["x"] and b["x"] + b["width"] <= h.size[0] for b in boxes), "tap: none sticks out")
    await h.shot(page, "tap")

    await bar.get_by_role("button", name="Edit", exact=True).click()
    field = page.get_by_label("The text of this part")
    h.check(await field.input_value() == "The timer needs a tap within three metres of the beds.", "tap: Edit has the text")
    await field.fill("The timer needs a tap within two metres.")
    h.check(await h.until(lambda: "The timer needs a tap within two metres." in h.blocks()), "tap: saved by itself while the field is open")
    await field.press("End")
    await field.type(" Or a long hose.")
    await page.get_by_role("button", name="Done", exact=True).click()
    h.check(await h.until(lambda: "The timer needs a tap within two metres. Or a long hose." in h.blocks()), "tap: and the rest")
    h.check(h.pages.load("garden-plan")["version"] == 6, "tap: one go at typing is one version")

    await body(page, "The timer needs").click()
    await bar.get_by_role("button", name="Quote in chat").click()
    chat = page.locator("alice-chat").locator("textarea").first
    said = await chat.input_value()
    h.check("> The timer needs a tap within two metres. Or a long hose." in said and "“Garden plan”" in said, f"tap: the chat has the quote {said!r}")
    await open_tab(page, "pages")
    await page.click('[data-slug="garden-plan"]')
    await body(page, "The timer needs").click()
    await bar.locator("summary").click()
    await page.get_by_role("button", name="Delete this part").click()
    h.check(await h.until(lambda: not any("The timer" in b for b in h.blocks())), "tap: deleted")
    if not h.phone:
        await page.go_back()
        h.check(await h.until(lambda: page.locator("#pagesDocs .sp-card").count()), "tap: Back leads to the list")


async def comment(h: House) -> None:
    garden(h.mind)
    alice = FakeAlice(h.mind, slow=7)           # the page asks every four seconds
    page = await h.open("#page/garden-plan")
    await page.wait_for_selector(".sp-block")
    await select(page, "sun from ten until six")
    await page.get_by_role("button", name="Comment", exact=True).click()
    h.check(await page.locator(".sp-saying .sp-quote").inner_text() == "sun from ten until six", "comment: the box shows the passage")
    await page.locator(".sp-saying textarea").fill("Check the hours.")
    await page.locator(".sp-saying").get_by_role("button", name="Send").click()
    mark = page.locator('mark[data-comment="c3"]')
    await mark.wait_for()
    h.check(await mark.inner_text() == "sun from ten until six", "comment: the passage is marked in the text")
    state = page.locator('[data-thread="c3"] .sp-stands .sp-state')
    h.check(await state.inner_text() == "Waiting for Alice", "comment: it waits")
    alice.start()
    h.check(await h.until(lambda: says(state, "Alice is on it")), "comment: she is on it")
    h.check(await h.until(lambda: says(state, "Done")), "comment: and it is done")
    alice.over.set()
    turn = alice.turns[-1]
    h.check("`garden-plan`" in turn and "[b3] sun from ten until six" in turn and "Written on version 5" in turn, "comment: her turn names page, passage and version")
    h.check("my answer" in await page.locator('[data-thread="c3"]').inner_text(), "comment: her answer stands under it")
    h.check(await body(page, "The beds lie along").locator("ins").count() == 1, "comment: and what she changed is marked")
    await h.shot(page, "answered")

    # A change before the passage moves it, one inside changes it.
    version = h.pages.read("garden-plan")["version"]
    dry = block(h.pages, "garden-plan", "The beds lie")
    h.pages.write("garden-plan", [{"do": "set", "block": dry["id"], "md": "Three of them. " + dry["md"]}], base=version)
    await page.wait_for_selector("text=Three of them.")
    h.check(await page.locator('mark[data-comment="c2"]').inner_text() == "the soil there dries out quickly", "comment: found again after a change")
    h.pages.write("garden-plan", [{"do": "set", "block": dry["id"], "md": "Three of them, and dry."}], base=version + 1)
    lost = page.locator('[data-thread="c2"] .sp-lost')
    await lost.wait_for()
    h.check("Passage changed" in await lost.inner_text(), "comment: says so when the passage is gone")
    await page.locator(".sp-whole textarea").fill("All in all, good.")
    await page.locator(".sp-whole").get_by_role("button", name="Send").click()
    h.check(await h.until(lambda: len(h.pages.load("garden-plan")["comments"]) == 4), "comment: on the whole page")
    h.check(h.pages.load("garden-plan")["comments"][3]["anchor"] is None, "comment: about no passage")


async def says(where, text: str) -> bool:
    return await where.count() == 1 and await where.inner_text() == text


async def changes(h: House) -> None:
    garden(h.mind)
    page = await h.open("#page/garden-plan")
    await page.wait_for_selector(".sp-changed")
    beds = body(page, "Bed 1")
    h.check(await beds.locator("del").all_inner_texts() == ["and basil", "sweetcorn"] and await beds.locator("ins").all_inner_texts() == [", basil and marigolds", "courgettes"],
            "changes: word by word")
    h.check("tomatoes and basil, basil" in " ".join((await beds.evaluate("n => n.textContent")).split()), "changes: no gap before a comma")
    h.check("3 changes" in await page.locator(".sp-dock").inner_text(), "changes: counted")
    offers = lambda: page.locator(".sp-offer").count()  # noqa: E731
    long = page.locator(".sp-offer").nth(1)
    h.check("wire mesh" in await long.inner_text() and "wheelbarrow" not in await long.inner_text(), "changes: of a long suggestion only the sentence that is different")
    await long.get_by_role("button", name="Show all of it").click()
    h.check("wheelbarrow" in await long.inner_text(), "changes: the rest on request")
    await page.locator(".sp-changed", has_text="Bed 1").get_by_role("button", name="Mark this change as seen").click()
    h.check(await h.until(lambda: len(h.pages.view("garden-plan")["changes"]) == 2), "changes: one seen")
    await page.locator(".sp-dock").get_by_role("button", name="Undo").click()
    h.check(await h.until(lambda: len(h.pages.view("garden-plan")["changes"]) == 3), "changes: and undone")
    await page.locator(".sp-dock").get_by_role("button", name="All seen").click()
    h.check(await h.until(lambda: not h.pages.view("garden-plan")["changes"]), "changes: all seen")
    h.check(await offers() == 2 and len(h.pages.view("garden-plan")["offers"]) == 2, "changes: the suggestions are still open")
    await page.locator(".sp-offer").first.get_by_role("button", name="Use this").click()
    h.check(await h.until(lambda: any("narrow path of bark" in b for b in h.blocks())), "changes: one taken")
    before = h.blocks()
    await page.locator(".sp-offer").first.get_by_role("button", name="Leave mine").click()
    h.check(await h.until(lambda: not h.pages.view("garden-plan")["offers"]) and h.blocks() == before, "changes: one left, and nothing changed")


async def history(h: House) -> None:
    garden(h.mind)
    page = await h.open("#page/garden-plan", "dark")
    await page.wait_for_selector(".sp-block")
    await page.get_by_role("button", name="History").click()
    await page.wait_for_selector(".sp-version")
    rows = await page.locator(".sp-version").all_inner_texts()
    h.check(len(rows) == 5 and "You" in rows[0] and "Courgettes need less room" in rows[1] and "the page was made" in rows[4], f"history: who, when, why {rows}")
    await page.locator(".sp-version").nth(4).click()
    await page.wait_for_selector(".sp-past")
    h.check("sweetcorn" in await page.locator(".sp-main").inner_text() and "drip hose" not in await page.locator(".sp-main").inner_text(), "history: the first version")
    await page.get_by_label("compared with").select_option("3")
    h.check(await h.until(lambda: page.locator(".sp-after").count()), "history: two compared")
    await h.shot(page, "compared")
    h.check(await wide(page), "history: fits")
    await page.get_by_role("button", name="Restore this version").click()
    h.check(await h.until(lambda: h.pages.load("garden-plan")["version"] == 6) and "Water every evening with the long hose, about ten minutes for each bed." in h.blocks(),
            "history: restored as a new version")
    h.check(len(h.pages.versions("garden-plan")) == 6, "history: and the others are still there")


async def offline(h: House) -> None:
    garden(h.mind)
    page = await h.open("#page/garden-plan")
    await page.wait_for_selector(".sp-block")
    calls: list[str] = []
    page.on("request", lambda r: calls.append(r.url) if r.method == "POST" and "/api/pages/" in r.url else None)
    gate = {"shut": True}

    async def route(r) -> None:
        await (r.abort() if gate["shut"] else r.continue_())
    await page.context.route("**/api/pages/garden-plan/*", route)
    await body(page, "The timer needs").click()
    await page.get_by_role("button", name="Edit", exact=True).click()
    await page.get_by_label("The text of this part").fill("Written on the train.")
    status = page.locator(".sp-status")
    h.check(await h.until(lambda: has(status, "kept on this device")), "offline: says that it is kept on the device")
    await page.get_by_role("button", name="Done", exact=True).click()
    await page.locator(".sp-whole textarea").fill("Said on the train.")
    await page.locator(".sp-whole").get_by_role("button", name="Send").click()
    await page.wait_for_selector("text=Not sent yet")
    h.check(await page.locator(".sp-whole textarea").input_value() == "", "offline: and the field is free again")
    await h.shot(page, "offline")
    h.check("Written on the train." not in h.blocks(), "offline: the server knows nothing of it")
    await page.reload()
    await page.wait_for_selector(".sp-block")
    h.check(await body(page, "Written on the train.").count() == 1, "offline: still there after a reload")
    gate["shut"] = False
    h.check(await h.until(lambda: "Written on the train." in h.blocks()), "offline: it arrives")
    h.check(await h.until(lambda: [c["text"] for c in h.pages.load("garden-plan")["comments"]].count("Said on the train.") == 1), "offline: the comment too, once")
    h.check(await h.until(lambda: page.evaluate("localStorage.getItem('sp:out:garden-plan') === null")), "offline: nothing is left on the device")


async def has(where, text: str) -> bool:
    return text in await where.inner_text()


async def two(h: House) -> None:
    garden(h.mind)
    one, other = await h.open("#page/garden-plan"), await h.open("#page/garden-plan")
    for page in (one, other):
        await page.wait_for_selector(".sp-block")
        await body(page, "The timer needs").click()
        await page.get_by_role("button", name="Edit", exact=True).click()
    await one.get_by_label("The text of this part").fill("From the kitchen.")
    await h.until(lambda: "From the kitchen." in h.blocks())
    await other.get_by_label("The text of this part").fill("From the shed.")
    await other.get_by_role("button", name="Done", exact=True).click()
    card = other.locator(".sp-offer", has_text="another device")
    await card.wait_for()
    h.check("From the kitchen." in h.blocks() and await card.locator("ins").inner_text() == "shed", "two: both texts are there")
    await h.shot(other, "two-devices")
    await card.get_by_role("button", name="Use this").click()
    h.check(await h.until(lambda: "From the shed." in h.blocks()), "two: the owner chooses")


async def thread(h: House) -> None:
    pages = garden(h.mind)
    pages.reply("garden-plan", "c2.6", "With a digger.")
    to = "c2"
    for n in range(12):
        to = pages.comment("garden-plan", f"Round {n}: and what if it rains for a week, as it did last year?", key=f"round-{n:03d}", to=to)["message"]
        pages.reply("garden-plan", to, f"Then it waits. Word {n}.")
        to = f"c2.{len(pages.load('garden-plan')['comments'][1]['replies'])}"
    alice = FakeAlice(h.mind)
    page = await h.open("#page/garden-plan/c2")
    await page.wait_for_selector('[data-message="c2"]')
    await page.wait_for_timeout(600)
    h.check(await wide(page), "thread: twelve rounds deep and nothing is wider than the screen")
    left = [await page.locator(f'[data-message="{m}"] > .sp-said').evaluate("n => Math.round(n.getBoundingClientRect().left)") for m in ("c2", "c2.1", "c2.2", "c2.3", "c2.4", to)]
    h.check(left[0] < left[1] < left[2] < left[3] == left[4] == left[5], f"thread: three levels are indented, the deeper ones aren't {left}")
    h.check("to you: “Round 11" in await page.locator(f'[data-message="{to}"]').inner_text(), "thread: and say whom they answer")
    room = await page.locator(f'[data-message="{to}"] > .sp-said').evaluate("n => n.getBoundingClientRect().width")
    h.check(room > 240, f"thread: with room to read ({room:.0f} px)")
    await page.locator('[data-message="c2.1"] > .sp-turns .sp-fold').click()
    fold = page.locator('[data-message="c2.1"] > .sp-turns .sp-fold')
    h.check("Show 4 replies" in await fold.inner_text() and not await page.locator('[data-message="c2.2"]').count(), f"thread: a branch is folded, with its number {await fold.inner_text()!r}")
    h.check(await page.locator('[data-message="c2.6"]').count() == 1, "thread: the other branch isn't")
    await fold.click()
    h.check(await page.locator('[data-message="c2.4"] > .sp-turns .sp-fold').count() == 0, "thread: no line about a single reply")
    await page.locator('[data-message="c2.4"] > .sp-meta .sp-name').click()
    h.check(await page.locator('[data-message="c2.5"]').count() == 0 and "Show 1 reply" in await page.locator('[data-message="c2.4"]').inner_text(), "thread: a tap on the name folds")
    await page.locator('[data-message="c2.4"] > .sp-meta .sp-name').click()
    await page.locator('[data-message="c2.1"] > .sp-kids > .sp-line').click(position={"x": 8, "y": 30})
    h.check(await page.locator('[data-message="c2.2"]').count() == 0, "thread: a tap on its line, too")
    await page.locator('[data-message="c2.1"] > .sp-turns .sp-fold').click()
    reply = page.locator('[data-message="c2.3"] > .sp-turns .sp-answer')
    await reply.scroll_into_view_if_needed()
    if h.phone:
        b = await reply.bounding_box()
        h.check(b["height"] >= 44 and b["x"] > h.size[0] / 2, "thread: Reply is on the thumb's side and big enough")
    await reply.click()
    await page.locator('textarea[data-to="c2.3"]').fill("Even the climbing ones?")
    # Something else arriving meanwhile leaves the words and the place alone.
    pages.reply("garden-plan", "c1", "By the way, the hose is here.")
    await page.wait_for_selector("text=the hose is here")
    h.check(await page.locator('textarea[data-to="c2.3"]').input_value() == "Even the climbing ones?", "thread: a half-written reply survives news")
    await h.shot(page, "thread-reply")
    alice.start()
    await page.locator('[data-message="c2.3"] > .sp-replying').get_by_role("button", name="Send").click()
    rows = lambda: pages.load("garden-plan")["comments"][1]["replies"]  # noqa: E731
    h.check(await h.until(lambda: rows()[-1]["by"] == "alice" and rows()[-2]["to"] == "c2.3" and rows()[-1]["to"] == rows()[-2]["id"]), "thread: her answer goes under the message it answers")
    alice.over.set()
    turn = alice.turns[-1]
    h.check("Then put the tomatoes higher up?" in turn and "more messages in other branches" in turn and "Round 3" not in turn, "thread: her turn has this branch, and says there are others")
    h.check(await h.until(lambda: says(page.locator('[data-thread="c2"] .sp-stands .sp-state'), "Done")), "thread: the thread as a whole is done")


APP_UA = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148 AliceApp/1"
IN_VIEW = """(n) => { const r = n.querySelector(".sp-said").getBoundingClientRect(); return r.top >= 0 && r.bottom < innerHeight * 0.8; }"""


async def notify(h: House) -> None:
    sys.path.insert(0, str(HERE.parent))
    from backend.push import payload_for_answer
    from verify_local_backends import PASSWORD

    pages = garden(h.mind)
    told = lambda: payload_for_answer([a for a in pages.answers("garden-plan") if not a["suggestion"]][-1])  # noqa: E731
    pages.reply("garden-plan", "c2.6", "A drain along the fence would do it. The clay starts at forty centimetres, and a ditch with gravel takes the water to the lane.")
    note, last = told(), pages.load("garden-plan")["comments"][1]["replies"][-1]["id"]
    h.check(note["title"] == "Garden plan" and note["url"] == f"/#page/garden-plan/{last}", f"notify: the notification {note}")
    row = f'[data-message="{last}"]'

    async def marked(page, which: str = row) -> bool:
        """It is shown: the mark is there only for two seconds."""
        await page.locator(f"{which}.sp-flash").wait_for(timeout=15000)
        return bool(await h.until(lambda: page.locator(which).evaluate(IN_VIEW), 4))

    async def tap(page, url: str) -> None:
        """What sw.js tells a console that is open."""
        await page.evaluate("""url => navigator.serviceWorker.dispatchEvent(new MessageEvent("message", {data: {type: "alice-push-open", msg_id: "", url}}))""", url)

    # The app was closed: the address is opened in a new window.
    page = await h.open("#tasks")
    beats: list[dict] = []
    page.context.on("request", lambda r: beats.append(json.loads(r.post_data or "{}")) if r.url.endswith("/api/push/presence") else None)
    fresh = await page.context.new_page()
    await fresh.goto(h.base + note["url"])
    h.check(await marked(fresh), "notify: closed: the page opens at the answer and marks it")
    await h.shot(fresh, "notify-closed")
    h.check(await h.until(lambda: any(b.get("visible") and b.get("page") == "garden-plan" for b in beats)), "notify: the app says that this page is in front")
    await fresh.close()

    # A picture above it comes late, in a browser that doesn't hold the place by itself (Safari).
    fresh = await page.context.new_page()
    await fresh.add_init_script("addEventListener('DOMContentLoaded', () => { document.documentElement.style.overflowAnchor = 'none'; document.body.style.overflowAnchor = 'none'; })")
    held = asyncio.Event()

    async def late(r) -> None:
        await held.wait()
        await r.continue_()
    await fresh.route("**/files/beds.png", late)
    await fresh.goto(h.base + note["url"])
    await marked(fresh)
    place = lambda: fresh.locator(f"{row} > .sp-said").evaluate("n => Math.round(n.getBoundingClientRect().top)")  # noqa: E731
    before, high = await place(), await fresh.evaluate("document.documentElement.scrollHeight")
    held.set()
    await h.until(lambda: fresh.evaluate("h => document.documentElement.scrollHeight > h + 50", high))
    await fresh.wait_for_timeout(200)
    h.check(await fresh.evaluate("document.documentElement.scrollHeight") > high + 50 and abs(await place() - before) < 60, f"notify: a picture above that comes late doesn't push it away ({before} → {await place()})")
    await fresh.close()

    # Open somewhere else.
    beats.clear()
    await tap(page, note["url"])
    h.check(await marked(page) and page.url.endswith(note["url"]), "notify: open elsewhere: goes there")
    await h.shot(page, "notify-from-tasks")
    await page.evaluate("scrollTo(0, 0)")
    await page.wait_for_timeout(2400)

    # Open already, and the answer is newer than what it shows: it asks for it at once.
    await page.evaluate("document.querySelector('.sp-thread[data-thread=\"c2\"] [data-message=\"c2.1\"] > .sp-turns .sp-fold').click()")
    pages.reply("garden-plan", last, "Shall I ask what a digger costs for a day?")
    newer = pages.load("garden-plan")["comments"][1]["replies"][-1]["id"]
    await tap(page, told()["url"])
    h.check(await marked(page, f'[data-message="{newer}"]'), "notify: open on an older state: the new answer is fetched and marked")
    # In a branch that was folded.
    await page.wait_for_timeout(2400)
    await tap(page, "/#page/garden-plan/c2.3")
    h.check(await marked(page, '[data-message="c2.3"]'), "notify: a folded branch opens")
    # An answer that isn't there any more: its thread.
    await page.wait_for_timeout(2400)
    await tap(page, "/#page/garden-plan/c2.99")
    h.check(await marked(page, '[data-thread="c2"]'), "notify: an answer that isn't there: its thread")
    beats.clear()
    await page.evaluate("window.consoleActivateTab('pages')")
    h.check(await h.until(lambda: beats and beats[-1].get("page") == ""), f"notify: back in the list no page is in front {beats[-2:]}")

    # Signed out.
    await page.context.clear_cookies()
    await page.goto("about:blank")
    await page.goto(h.base + note["url"])
    await page.fill("#username", "jason")
    await page.fill("#password", PASSWORD)
    await page.click('.login-form button[type="submit"]')
    h.check(await marked(page), "notify: signed out: after the sign-in it is there")

    # She was on it, and nothing came.
    pages.reply("garden-plan", "c1", "I'll look at the prices.", working=True)
    pages.turn_ends("garden-plan", "c1", again=False)
    one = page.locator('[data-thread="c1"]')
    h.check(await h.until(lambda: says(one.locator(".sp-stands .sp-state"), "Not answered")), "notify: on it and nothing more: not answered")
    again = one.get_by_role("button", name="Ask again")
    await again.scroll_into_view_if_needed()
    await h.shot(page, "notify-not-answered")
    await again.click()
    h.check(await h.until(lambda: len(list((h.mind / "inner/surface").glob("*.md"))) == 1), "notify: and can be asked again")

    if h.phone:            # the frame of the iPhone app: the address the app opens is a screen of its own
        ctx = await h.browser.new_context(viewport={"width": h.size[0], "height": h.size[1]}, is_mobile=True, has_touch=True, device_scale_factor=2, user_agent=APP_UA, service_workers="block")
        await ctx.add_cookies(await page.context.cookies())
        app = await ctx.new_page()
        app.on("pageerror", lambda e: h.errors.append(str(e)))
        await app.goto(h.base + note["url"])
        h.check(await marked(app), "notify: in the iPhone app's frame, too")
        await h.shot(app, "notify-in-app")


async def outside(h: House) -> None:
    bad = ("<script>window.bad = 1</script>\n\n<img src=x onerror='window.bad=1'> and <b onclick='window.bad=1'>bold</b>\n\n"
           "[a link](javascript:window.bad=1) ![far](https://example.com/x.png) [fine](https://example.com/)\n\n<iframe src='https://example.com'></iframe>")
    h.pages.create("From outside", bad)
    h.pages.write("from-outside", [{"do": "set", "block": "b2", "md": "<svg onload='window.bad=1'></svg> <img src=x onerror='window.bad=1'>"}], base=1)
    page = await h.open("#page/from-outside")
    await page.wait_for_selector(".sp-block")
    await page.wait_for_timeout(800)
    got = await page.evaluate("""() => { const m = document.querySelector(".sp-main"); return [window.bad, m.querySelectorAll("script, img, iframe, svg, b[onclick], a[href^=javascript]").length,
        m.textContent.includes("<script>window.bad"), m.querySelectorAll('a[href="https://example.com/"][rel~=noopener]').length]; }""")
    h.check(got == [None, 0, True, 1], f"outside: HTML is text, nothing runs, only the web link is one {got}")


async def old(h: House) -> None:
    old_pages(h.mind)
    path = h.mind / "inner/status/house-style.md"
    before = path.read_text()
    page = await h.open("#page/house-style")
    await page.wait_for_selector(".sp-block")
    h.check(await page.locator(".sp-chip").count() == 2, "old: colours are shown")
    h.check(await page.locator("#docBox h1:not(.sp-hear)", has_text="House style").count() == 1, "old: its title stands there once")
    h.check(path.read_text() == before and not (h.mind / "inner/pages").exists(), "old: looking changes nothing on the disk")
    await h.shot(page, "old-page")
    await body(page, "Short sentences").click()
    await page.get_by_role("button", name="Edit", exact=True).click()
    await page.get_by_label("The text of this part").fill("Short sentences, mostly.")
    await page.get_by_role("button", name="Done", exact=True).click()
    h.check(await h.until(lambda: "Short sentences, mostly." in path.read_text()), "old: a change goes into its file")
    h.check((h.mind / "inner/pages/house-style/original.md").read_text() == before, "old: the file as it was is kept")
    path.write_text(path.read_text().replace("No jargon", "No jargon at all"))
    h.check(await h.until(lambda: page.locator("ins", has_text="at all").count()), "old: and a change of the file is on the page")
    got = await page.evaluate("fetch('/api/nav/page/house-style').then(r => r.json())")
    h.check(got["markdown"].startswith("# House style") and "mostly" in got["markdown"], "old: reading aloud gets the text")


async def mounted(h: House) -> None:
    page = await h.open("#chat")
    await page.evaluate("""() => {
      const box = Object.assign(document.createElement("div"), { id: "desk" });
      box.style.cssText = "position:fixed;inset:60px auto auto 8px;width:330px;height:600px;overflow:auto;z-index:2000;background:var(--bg)";
      document.body.append(box);
      let n = 1; const text = [{ id: "b1", kind: "paragraph", md: "A note from somewhere else.", rev: 1, v: 1, by: "alice" }];
      const view = () => ({ id: "x", title: "On a desk", tag: String(n), rev: n, version: n, created: "", updated: new Date().toISOString(), by: "alice", blocks: text, changes: [], offers: [], comments: [], undo: null });
      window.asked = [];
      window.part = AlicePage.mount(box, { page: "x", source: { view: async (_p, tag) => tag === String(n) ? { same: true } : view(), picture: () => "",
        act: async (_p, what, body) => { window.asked.push(what); if (what === "edit") { text[0].md = body.md; n++; text[0].rev = n; } return { result: {}, page: view() }; } } });
    }""")
    await page.locator("#desk .sp-body").click()
    h.check(await page.locator("#desk .sp-dock").is_visible() and not await page.locator("#desk").get_by_role("button", name="Quote in chat").count(),
            "mounted: in a narrow box it is the phone's layout, also on a computer, without what the host doesn't offer")
    await page.locator("#desk").get_by_role("button", name="Edit", exact=True).click()
    await page.locator("#desk textarea").first.fill("Changed there.")
    await page.locator("#desk").get_by_role("button", name="Done", exact=True).click()
    h.check(await h.until(lambda: page.evaluate("window.asked.includes('edit')")), "mounted: it writes through the host's own source")
    h.check(await page.locator("#desk").evaluate("n => n.scrollWidth <= n.clientWidth"), "mounted: it fits")
    await h.shot(page, "mounted")
    await page.evaluate("window.part.destroy()")
    h.check(await page.locator("#desk").evaluate("n => n.childElementCount") == 0, "mounted: and it goes without a trace")


PARTS = (empty, tap, comment, changes, history, offline, two, thread, notify, outside, old, mounted)


async def run(root: Path, out: Path, names: list[str]) -> None:
    from playwright.async_api import async_playwright

    proc, base = start(root, APP)
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
            for tag, width, height, phone in VIEWPORTS:
                h = House(browser, base, root / "mind", out, tag, (width, height), phone)
                for part in PARTS:
                    if names and part.__name__ not in names:
                        continue
                    h.fresh()
                    try:
                        await part(h)
                    except Exception as exc:  # noqa: BLE001 — the next part can still say something
                        h.check(False, f"{part.__name__}: {type(exc).__name__}: {str(exc)[:600]}")
                    for ctx in browser.contexts:
                        for page in ctx.pages:
                            if not await wide(page):
                                h.check(False, f"{part.__name__}: something is wider than the screen")
                        await ctx.close()
                h.check(not h.errors, f"no script errors {h.errors[:3]}")
            await browser.close()
    finally:
        proc.terminate()
        proc.wait(20)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--part", action="append", default=[], choices=[p.__name__ for p in PARTS])
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="pages-") as t:
        asyncio.run(run(Path(t), args.out, args.part))
    print(json.dumps({"failed": len(fails)}) if fails else "all good")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
