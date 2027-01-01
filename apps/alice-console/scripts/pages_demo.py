#!/usr/bin/env python3
"""Pages with a made-up garden plan: this tree's console on loopback, a throwaway mind, and a
fake Alice. Nothing live is touched, no model is asked.

  python3 apps/alice-console/scripts/pages_demo.py            runs until Ctrl-C, and prints where
  python3 apps/alice-console/scripts/pages_demo.py --shots DIR   pictures, and ends

The fake Alice (:class:`FakeAlice`) does what the daemon and she would: she takes the comment out of
``inner/surface``, and works through ``bin/page``, the command she really uses.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
sys.path[:0] = [str(HERE), str(REPO / "src")]
from core import pages as core  # noqa: E402

PLAN = """## What we want

A garden that looks after itself in July, and something to pick every week from May on.

The beds lie along the south fence. They get sun from ten until six, and the soil there dries out quickly.

## The beds

- Bed 1: tomatoes and basil
- Bed 2: beans, peas and sweetcorn
- Bed 3: strawberries

| Month | To do |
|---|---|
| March | Sow tomatoes inside |
| April | Dig over the beds |
| May | Plant out after the last frost |

Water every evening with the long hose, about ten minutes for each bed.

![The beds from above](files/beds.png)

The path between the beds is only as wide as a wheelbarrow. In wet weeks it turns to mud, and then nobody gets to the beans without boots. We tried gravel last year. It was gone by June, trodden into the soil. A few boards helped for a while, but they got slippery. Whatever we put there has to stay, and it has to be cheap.

## What to buy

1. Two rain barrels
2. Straw for the strawberries
"""


def picture(width: int = 480, height: int = 200) -> bytes:
    """Three green beds on brown, as a PNG."""
    def colour(x: int, y: int) -> bytes:
        inside = 30 < y < height - 30 and any(a < x < a + 125 for a in (25, 175, 325))
        return bytes((74, 124 + (x // 9 + y // 9) % 3 * 12, 70)) if inside else bytes((126, 98, 72))
    rows = b"".join(b"\0" + b"".join(colour(x, y) for x in range(width)) for y in range(height))
    chunk = lambda kind, data: struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))  # noqa: E731
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


def block(pages: core.Pages, page: str, start: str) -> dict:
    return next(b for b in pages.load(page)["blocks"] if b["md"].startswith(start))


def passage(pages: core.Pages, page: str, quote: str) -> dict:
    b = next(b for b in pages.load(page)["blocks"] if quote in b["md"])
    at = b["md"].index(quote)
    return {"parts": [{"block": b["id"], "quote": quote, "start": at, "before": b["md"][max(0, at - 32):at],
                       "behind": b["md"][at + len(quote):][:32]}]}


STYLE = """# House style

Short sentences. One thought in each.

| Use | Colour | Code |
|---|---|---|
| Headings | ▇ | `#C9A35B` |
| Links | ▇ | `#3E7C6A` |

- No jargon
- No shouting
"""


def old_pages(mind: Path) -> None:
    """A page somebody wrote before there were these, and one a program keeps up, both files of the status site."""
    folder = mind / "inner/status"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "house-style.md").write_text(STYLE)
    (folder / "bugs.md").write_text("# Bugs\n\nNone today.\n")
    (folder / "pages.json").write_text(json.dumps([{"slug": "index", "title": "Overview"}, {"slug": "bugs", "title": "Bugs"},
                                                   {"slug": "house-style", "title": "House style"}]))


def garden(mind: Path) -> core.Pages:
    """A page with a history: both have written, a comment is done, one is open, and Alice has changed things since."""
    pages = core.Pages(mind)
    page = pages.create("Garden plan", PLAN)["id"]
    pages.picture(page, "beds.png", picture())
    pages.opened(page)

    def asks(text: str, quote: str) -> str:
        c = pages.comment(page, text, key=f"demo-{abs(hash(text))}", anchor=passage(pages, page, quote), owner="The owner")["comment"]
        [(mind / "inner/surface" / f).unlink() for f in pages.load(page)["comments"][-1]["turns"].values()]
        pages.turn_begins(page, c)
        return c

    goal = block(pages, page, "A garden")
    pages.edit(page, goal["id"], goal["md"] + " No lawn, please.", base=goal["rev"], edit="demo-edit-1", done=True)
    c = asks("Can we do that without standing there every evening?", "Water every evening with the long hose")
    water = block(pages, page, "Water every")
    pages.write(page, [{"do": "set", "block": water["id"], "md": "Water every second morning with a drip hose on a timer, about forty minutes for each bed."}],
                base=pages.read(page)["version"], comment=c, note="A drip hose instead of the evening round")
    pages.reply(page, c, "Yes: a drip hose with a timer does it. Every second morning is enough, because the water goes down to the roots.")
    beds = block(pages, page, "- Bed 1")
    pages.write(page, [
        {"do": "set", "block": beds["id"], "md": "- Bed 1: tomatoes, basil and marigolds\n- Bed 2: beans, peas and courgettes\n- Bed 3: strawberries"},
        {"do": "add", "after": water["id"], "md": "The timer needs a tap within three metres of the beds."},
    ], base=pages.read(page)["version"], note="Courgettes need less room than sweetcorn")
    pages.write(page, [{"do": "set", "block": goal["id"], "md": goal["md"] + " No lawn, but a narrow path of bark."}],
                base=pages.read(page)["version"], note="So you can reach the beds after rain")
    path = block(pages, page, "The path between")
    boards = path["md"].replace("A few boards helped for a while, but they got slippery.", "A few boards helped, until they got slippery with moss.")
    pages.edit(page, path["id"], boards, base=path["rev"], edit="demo-edit-2", done=True)
    pages.write(page, [{"do": "set", "block": path["id"], "md": boards.replace("slippery with moss", "slippery; wire mesh on top stops that")}],
                base=pages.read(page)["version"], note="Mesh costs little and holds for years")
    dry = asks("Is it really dry there? After rain the water stands by the fence.", "the soil there dries out quickly")
    thread(pages, page, dry, mind)
    pages.create("Packing list for the lake", "- Tent and pegs\n- Lamp\n- Rain jackets")
    return pages


def thread(pages: core.Pages, page: str, comment: str, mind: Path) -> None:
    """Back and forth in two branches; the last word waits for her."""
    def says(text: str, to: str) -> str:
        m = pages.comment(page, text, key=f"demo-{abs(hash(text))}", to=to)["message"]
        for waiting in pages.load(page)["comments"][-1]["turns"].values():
            (mind / "inner/surface" / waiting).unlink(missing_ok=True)
        return m

    def answers(text: str, to: str) -> str:
        pages.reply(page, to, text)
        return pages.load(page)["comments"][-1]["replies"][-1]["id"]

    a = answers("By the fence it stands, higher up it is dry by noon. The soil under the fence is clay.", comment)
    b = says("Then put the tomatoes higher up?", a)
    c = answers("They would get the evening wind there. The beans don't mind it.", b)
    d = says("How strong is that wind?", c)
    answers("Strong enough to lay tomatoes flat twice last summer.", d)
    says("Could we drain the clay instead?", comment)
    pages.turn_begins(page, comment)


class FakeAlice(threading.Thread):
    """Answers comments like the daemon and Alice do, with the real command."""

    def __init__(self, mind: Path, slow: float = 0.0) -> None:
        super().__init__(daemon=True)
        self.mind, self.slow, self.over, self.turns = mind, slow, threading.Event(), []

    def command(self, *args: str, text: str = "") -> str:
        env = {"PATH": os.environ["PATH"], "HOME": str(self.mind), "ALICE_MIND": str(self.mind), "ALICE_SRC": str(REPO / "src")}
        done = subprocess.run([str(REPO / "bin/page"), *args], input=text, capture_output=True, text=True, env=env, timeout=60)
        if done.returncode:
            raise RuntimeError(done.stderr)
        return done.stdout

    def run(self) -> None:
        from alice_speaking import page_turn
        while not self.over.wait(0.3):
            for path in sorted((self.mind / "inner/surface").glob("*.md")):
                turn = page_turn.of(self.mind, path.read_text())
                if turn is None:
                    continue
                turn.begins()
                self.turns.append(path.read_text())
                time.sleep(self.slow)
                try:
                    self.answer(turn)
                finally:
                    if turn.ends(again=False):
                        path.unlink()

    def answer(self, turn) -> None:
        said = self.turns[-1]
        base = re.search(r"the page is at version (\d+)", said)[1]
        if turn.blocks and "?" not in said.split("\n===")[0]:
            old = re.search(rf"\[{turn.blocks[0]} [^\]]*\]\n(.*?)\n(?:\[b\d|===)", said.split("The source of that part")[1], re.S)[1].strip()
            self.command("change", turn.page, "--base", base, "--comment", turn.comment.split(".")[0], "--block", turn.blocks[0], text=f"{old} Checked with the almanac.")
        self.command("reply", turn.page, turn.comment, text="I've looked at it, and this is my answer.")


async def sign_in(page, base: str, route: str) -> None:
    from verify_nav_redesign import login

    await login(page, base)
    await page.goto(f"{base}/{route}")
    await page.reload()
    await page.wait_for_selector("#profileBtn")


def start(root: Path, parts: str | None = None) -> tuple[subprocess.Popen, str]:
    from verify_live_pages import console_status_app
    from verify_local_backends import fake_llama, free_port, serve, start_console

    (root / "bin").mkdir()
    (root / "state").mkdir()
    ports = {"status": free_port(), "llama": free_port()}
    serve(console_status_app(root / "mind/inner/status"), ports["status"])
    serve(fake_llama(), ports["llama"])
    proc, base = start_console(root, "statussite", ports, root / "bin", {
        "ALICE_CONSOLE_WORKER_STATE_DIR": str(root / "state"), "ALICE_UPDATE_NOTICE": "off",
        **({"ALICE_CONSOLE_PARTS": parts} if parts else {})})
    return proc, base


APP = "chat,tasks,activity,pages,about,config,services,credentials"


SELECT = """(words) => { const walk = document.createTreeWalker(document.querySelector(".sp-main"), NodeFilter.SHOW_TEXT);
  while (walk.nextNode()) { const n = walk.currentNode, at = n.data.indexOf(words); if (at < 0) continue;
    const r = document.createRange(); r.setStart(n, at); r.setEnd(n, at + words.length); const s = getSelection(); s.removeAllRanges(); s.addRange(r); return true; }
  return false; }"""


async def select(page, words: str) -> None:
    assert await page.evaluate(SELECT, words), words
    await page.wait_for_timeout(450)


async def shots(base: str, out: Path) -> None:
    from playwright.async_api import async_playwright

    out.mkdir(parents=True, exist_ok=True)

    async def shoot(page, name: str, full: bool = True) -> None:
        tmp = out / f".{name}.tmp.png"
        await page.screenshot(path=str(tmp), full_page=full)
        os.replace(tmp, out / f"{name}.png")

    async with async_playwright() as p:
        browser = await p.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
        for size, phone in (("phone", True), ("computer", False)):
            for scheme in ("light", "dark"):
                ctx = await browser.new_context(viewport={"width": 390, "height": 844} if phone else {"width": 1280, "height": 900}, is_mobile=phone,
                                                has_touch=phone, device_scale_factor=2 if phone else 1, color_scheme=scheme, service_workers="block")
                page = await ctx.new_page()
                page.on("pageerror", lambda e: print("script error:", e))
                await sign_in(page, base, "#page/garden-plan")
                await page.wait_for_selector(".sp-block")
                await page.wait_for_timeout(600)

                async def high(name: str) -> None:
                    # As high as the page: in a picture of the whole page, what sticks to the screen's edge would stand in the middle.
                    width = 390 if phone else 1280
                    await page.set_viewport_size({"width": width, "height": max(844, await page.evaluate("document.documentElement.scrollHeight"))})
                    await page.wait_for_timeout(300)
                    await shoot(page, f"{name}-{size}-{scheme}", full=False)
                    await page.set_viewport_size({"width": width, "height": 844 if phone else 900})

                await high("page")
                await page.locator(".sp-block", has_text="The beds lie along").locator(".sp-body").click(position={"x": 20, "y": 12})
                await page.wait_for_timeout(300)
                await shoot(page, f"actions-{size}-{scheme}", full=False)
                await select(page, "sun from ten until six")
                await page.get_by_role("button", name="Comment", exact=True).click()
                await page.locator(".sp-saying textarea").fill("Say how deep the beds should be.")
                await page.wait_for_timeout(500)
                await shoot(page, f"comment-{size}-{scheme}", full=False)
                await page.locator(".sp-saying").get_by_role("button", name="Cancel").click()
                await page.locator(".sp-count").first.click()
                await page.wait_for_timeout(2600)
                await shoot(page, f"thread-{size}-{scheme}", full=False)
                await page.locator('[data-message="c2.3"] > .sp-turns .sp-answer').click()
                await page.wait_for_timeout(700)
                await shoot(page, f"reply-{size}-{scheme}", full=False)
                await page.locator(".sp-block", has_text="The timer needs").locator(".sp-body").click()
                await page.get_by_role("button", name="Edit", exact=True).click()
                await page.wait_for_timeout(700)
                await shoot(page, f"edit-{size}-{scheme}", full=False)
                await page.get_by_role("button", name="Done", exact=True).click()
                await page.evaluate("scrollTo(0, 0)")
                await page.get_by_role("button", name="History").click()
                await page.wait_for_selector(".sp-version")
                await high("history")
                await page.locator(".sp-version").nth(1).click()
                await page.wait_for_selector(".sp-past")
                await high("old-version")
                await page.goto(f"{base}/#pages")
                await page.reload()
                await page.wait_for_selector(".sp-card")
                await page.wait_for_selector('#pagesRest [data-slug="bugs"]')
                await high("list")
                await ctx.close()
        await browser.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--shots", type=Path)
    ap.add_argument("--author", action="store_true", help="with every part of the app, as on the author's hosts")
    args = ap.parse_args()
    root = Path(tempfile.mkdtemp(prefix="pages-demo-"))
    proc, base = start(root, None if args.author else APP)
    try:
        old_pages(root / "mind")
        garden(root / "mind")
        if args.shots:
            asyncio.run(shots(base, args.shots))
            return 0
        from verify_local_backends import PASSWORD
        FakeAlice(root / "mind", slow=2).start()
        print(f"{base}/#page/garden-plan   name: jason   password (made up for this): {PASSWORD}", flush=True)
        proc.wait()
    except KeyboardInterrupt:
        pass
    finally:
        proc.terminate()
        proc.wait(10)
        shutil.rmtree(root, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
