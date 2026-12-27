#!/usr/bin/env python3
"""Playwright pass: slash commands in the console chat (LOCAL only).

The real console in front of the real status-site server (temp dirs), with the
real surface handling and command handler behind it. Only the model is missing:
a message that isn't a command is answered "pong". No live Alice.

Desktop and iPhone 13, the phone with its keyboard up (simulated). Checks: "/"
lists every command above the text box; tapping one fills it in, keeps the
keyboard and sends nothing; /help is answered in the chat; nothing is left
waiting. Katie gets no list, and her "/status" is an ordinary message.

  python3 apps/alice-console/scripts/verify_commands.py --out /tmp/command-shots
"""
from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[2] / "src"))
import verify_local_backends as vlb  # noqa: E402
from verify_chat_stream import PASSWORD  # noqa: E402
from verify_household import _virtual_authenticator  # noqa: E402

from alice_speaking import slash_commands  # noqa: E402
from alice_speaking.internal.surfaces import SurfaceEvent, SurfaceWatcher  # noqa: E402
from alice_speaking.turn_runner import TurnRunner  # noqa: E402
from status_site import server as ss  # noqa: E402

KEY = "fake-key"
KEYBOARD = 336
VERBS = ["/" + c.verb for c in slash_commands.SLICE1_VERBS]
# The keyboard, as iOS reports it: the visual viewport shrinks.
FAKE_VV = """(() => {
  const vv = new EventTarget();
  Object.assign(vv, {width: innerWidth, height: innerHeight, offsetTop: 0, offsetLeft: 0,
                     pageTop: 0, pageLeft: 0, scale: 1});
  Object.defineProperty(window, "visualViewport", {value: vv, configurable: true});
  window.__keyboard = (h) => { vv.height = innerHeight - h; vv.dispatchEvent(new Event("resize")); };
})();"""


class Daemon(threading.Thread):
    """Picks surfaces up as Speaking does; a turn just says "pong"."""

    def __init__(self, mind: Path, status: Path) -> None:
        super().__init__(daemon=True)
        self.watcher = self._surface_watcher = SurfaceWatcher(mind)
        self.cfg = SimpleNamespace(mind_dir=mind, event_log_path=None, speaking={})
        self.events = SimpleNamespace(emit=lambda *a, **kw: None)
        self._current_turn_kind = self.signal_transport = None
        self.turn_runner = TurnRunner.__new__(TurnRunner)
        self.turn_runner._chat_status_dir = status
        self.turn_runner.chat_status = self.turn_runner.chat_trace = None
        self.status = status
        self.prompts: list[str] = []

    async def _run_turn(self, prompt: str, **kw) -> str:
        self.prompts.append(prompt)
        log = ".chat-katie.jsonl" if "chat_thread: katie" in prompt else ".chat.jsonl"
        with open(self.status / log, "a") as f:
            f.write(json.dumps({"from": "alice", "at": ss.now_iso(), "text": "pong", "kind": "reply"}) + "\n")
        for p in self.watcher.surface_dir.glob("*.md"):
            p.unlink()
        return ""

    def run(self) -> None:
        while True:
            for p in sorted(self.watcher.surface_dir.glob("*.md")):
                asyncio.run(self.watcher.handle(self, SurfaceEvent(path=p)))
            time.sleep(0.2)


async def run(base: str, out: Path, daemon: Daemon, tokens: list[str]) -> list[str]:
    from playwright.async_api import async_playwright

    fails: list[str] = []
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        iphone = {k: v for k, v in p.devices["iPhone 13"].items() if k != "default_browser_type"}
        for i, (tag, opts) in enumerate((("desktop", {"viewport": {"width": 1440, "height": 900}}),
                                         ("iphone13", iphone))):
            phone = tag != "desktop"

            async def session():
                ctx = await browser.new_context(**opts)
                if phone:
                    await ctx.add_init_script(FAKE_VV)
                page = await ctx.new_page()
                page.on("pageerror", lambda e: fails.append(f"{tag}: page error {e}"))
                return ctx, page

            async def shot(page, name):
                path = out / f"{tag}-{name}.png"
                await page.screenshot(path=str(path))
                print("screenshot", path)

            ctx, page = await session()
            await page.goto(f"{base}/login")
            await page.fill("#username", "jason")
            await page.fill("#password", PASSWORD)
            await page.click('.login-form button[type="submit"]')
            box = page.locator("alice-chat textarea")
            await box.wait_for(timeout=15000)
            await page.wait_for_timeout(1000)
            await box.click()
            if phone:
                await page.evaluate(f"__keyboard({KEYBOARD})")
            await page.keyboard.type("/")
            items = page.locator("alice-chat .cmd-item")
            await items.first.wait_for(timeout=5000)
            await page.wait_for_timeout(500)
            names = await page.locator("alice-chat .cmd-name").all_inner_texts()
            if names != VERBS:
                fails.append(f"{tag}: listed {names}")
            lst = await page.locator("alice-chat .cmd-list").bounding_box()
            text = await box.bounding_box()
            limit = page.viewport_size["height"] - (KEYBOARD if phone else 0)
            if lst["y"] < 0 or lst["y"] + lst["height"] > text["y"] or text["y"] + text["height"] > limit:
                fails.append(f"{tag}: list {lst}, text box {text}, room to {limit}")
            await shot(page, "1-slash")
            await page.keyboard.type("re")
            await page.wait_for_timeout(200)
            await shot(page, "2-narrowed")
            before = len(daemon.prompts)
            item = items.filter(has_text="/remember")
            await (item.tap() if phone else item.click())
            await page.keyboard.type("the barn key is under the mat")
            if await box.input_value() != "/remember the barn key is under the mat":
                fails.append(f"{tag}: after the tap: {await box.input_value()!r}")
            await shot(page, "3-filled")
            for command, answer in ((None, "/remember: wrote"), ("/help", "Commands:"), ("/status", "current: idle")):
                if command:
                    await box.fill(command)
                bubbles = page.locator("alice-chat .chat-bubble", has_text=answer)
                had = await bubbles.count()  # the phone sees the desktop's answers too
                await page.keyboard.press("Enter")
                await bubbles.nth(had).wait_for(timeout=10000)
            if len(daemon.prompts) != before:
                fails.append(f"{tag}: a command got a turn")
            if list(daemon.watcher.surface_dir.glob("*.md")):
                fails.append(f"{tag}: a surface is left over")
            await page.wait_for_timeout(1200)
            await shot(page, "4-answers")
            await box.fill("//status")
            await page.keyboard.press("Enter")
            await page.locator("alice-chat .chat-bubble", has_text="pong").last.wait_for(timeout=10000)
            if "\n/status\n" not in daemon.prompts[-1]:
                fails.append(f"{tag}: // reached her as {daemon.prompts[-1][:300]!r}")
            await ctx.close()

            ctx, page = await session()
            await _virtual_authenticator(ctx, page)
            await page.goto(f"{base}/setup#{tokens[i]}")
            await page.click("#setupBtn")
            box = page.locator("alice-chat textarea")
            await box.wait_for(timeout=15000)
            await page.wait_for_timeout(1000)
            await box.click()
            await page.keyboard.type("/status")
            await page.wait_for_timeout(700)
            if await page.locator("alice-chat .cmd-item").count():
                fails.append(f"{tag}: Katie sees the list")
            await page.keyboard.press("Enter")
            await page.locator("alice-chat .chat-bubble", has_text="pong").last.wait_for(timeout=10000)
            await shot(page, "5-katie")
            await ctx.close()
        await browser.close()
    return fails


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/command-shots")
    out = Path(ap.parse_args().out)
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        mind, status = root / "mind-alice", root / "mind-alice/inner/status"
        (mind / "inner/surface").mkdir(parents=True)
        ports = {"status": vlb.free_port(), "llama": vlb.free_port()}
        cfg = ss.Config(status_dir=status, surface_dir=mind / "inner/surface", upload_dir=root / "uploads",
                        key=KEY, port=ports["status"], host="127.0.0.1", upload_dir_alias=str(root / "uploads"),
                        max_upload=1 << 20)
        threading.Thread(target=ss.make_server(cfg).serve_forever, daemon=True).start()
        slash_commands.publish(status)
        daemon = Daemon(mind, status)
        daemon.start()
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
            fails = asyncio.run(run(base.replace("127.0.0.1", "localhost"), out, daemon, tokens))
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
