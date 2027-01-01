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
    asks("Is it really dry there? After rain the water stands by the fence.", "the soil there dries out quickly")
    pages.create("Packing list for the lake", "- Tent and pegs\n- Lamp\n- Rain jackets")
    return pages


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
            self.command("change", turn.page, "--base", base, "--comment", turn.comment, "--block", turn.blocks[0], text=f"{old} Checked with the almanac.")
        self.command("reply", turn.page, turn.comment, text="I've looked at it, and this is my answer.")


async def sign_in(page, base: str, route: str) -> None:
    from verify_nav_redesign import login

    await login(page, base)
    await page.goto(f"{base}/{route}")
    await page.reload()


def start(root: Path, parts: str | None = None) -> tuple[subprocess.Popen, str]:
    from verify_local_backends import fake_llama, fake_status_site, free_port, serve, start_console

    (root / "bin").mkdir()
    (root / "state").mkdir()
    ports = {"status": free_port(), "llama": free_port()}
    serve(fake_status_site([], []), ports["status"])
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
                # As high as the page: in a picture of the whole page, what sticks to the screen's edge would stand in the middle.
                width = 390 if phone else 1280
                await page.set_viewport_size({"width": width, "height": await page.evaluate("document.documentElement.scrollHeight")})
                await page.wait_for_timeout(300)
                await shoot(page, f"1-page-{size}-{scheme}", full=False)
                await page.set_viewport_size({"width": width, "height": 844 if phone else 900})
                await page.locator(".sp-block", has_text="The beds lie along").locator(".sp-body").click(position={"x": 20, "y": 12})
                await page.wait_for_timeout(300)
                await shoot(page, f"2-actions-{size}-{scheme}", full=False)
                await select(page, "sun from ten until six")
                await page.get_by_role("button", name="Comment", exact=True).click()
                await page.locator(".sp-saying textarea").fill("Say how deep the beds should be.")
                await page.wait_for_timeout(500)
                await shoot(page, f"2-comment-{size}-{scheme}", full=False)
                await page.get_by_role("button", name="Cancel").click()
                await page.get_by_role("button", name="History").click()
                await page.wait_for_selector(".sp-version")
                await shoot(page, f"3-history-{size}-{scheme}")
                await page.locator(".sp-version").nth(1).click()
                await page.wait_for_selector(".sp-past")
                await page.wait_for_timeout(300)
                await shoot(page, f"3-old-version-{size}-{scheme}")
                await page.goto(f"{base}/#pages")
                await page.reload()
                await page.wait_for_selector(".sp-card")
                await shoot(page, f"4-list-{size}-{scheme}", full=False)
                await ctx.close()
        await browser.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--shots", type=Path)
    args = ap.parse_args()
    root = Path(tempfile.mkdtemp(prefix="pages-demo-"))
    proc, base = start(root, APP)
    try:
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
