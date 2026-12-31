#!/usr/bin/env python3
"""Config → Another Alice in a real browser: two owners connect their Alices, each in an app of their own.

Two consoles on loopback, each with a control socket behind it as in an install, and behind that the daemon's own end of
the line (``LinkTransport``) with real TLS between the two. No daemon, no model, made-up people. One owner has a phone, the
other a phone or a computer, in light and in dark.

  python3 apps/alice-console/scripts/verify_links_page.py --out /tmp/links-shots
Exit 0 = all checks passed.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
import threading
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent), str(HERE.parents[2] / "src")]
from _nav import open_tab  # noqa: E402
from verify_local_backends import fake_llama, fake_status_site, free_port, serve, start_console  # noqa: E402
from verify_nav_redesign import login  # noqa: E402

from alice_speaking.links import lines  # noqa: E402
from alice_speaking.transports.base import ChannelRef, OutboundMessage  # noqa: E402
from alice_speaking.transports.link import LinkTransport  # noqa: E402

SHAPES = {"phone": {"viewport": {"width": 390, "height": 664}, "is_mobile": True, "has_touch": True, "device_scale_factor": 2},
          "desktop": {"viewport": {"width": 1440, "height": 900}}}


class House:
    """One owner's side: the daemon's end, its control socket, a console and a browser."""

    def __init__(self, root: Path, owner: str, loop: asyncio.AbstractEventLoop) -> None:
        self.root, self.owner, self.loop, self.port = root, owner, loop, free_port()
        (root / "bin").mkdir(parents=True)
        (root / "control").mkdir()
        self.link = self.on(self.up())

    def on(self, what):
        return asyncio.run_coroutine_threadsafe(what, self.loop).result(30)

    async def up(self) -> LinkTransport:
        link = LinkTransport(path=self.root / "link/link.json", port=self.port, host="127.0.0.1", own_name=lambda: f"{self.owner}'s Alice")
        await link.start()

        async def control(reader, writer) -> None:
            q = json.loads(await reader.readline())
            got = {"ok": False}
            if q.get("op") == "context" and q["payload"].get("action") == "link":
                status, body = await self.link.owner_asks(q["payload"])
                got = {"status": status, "body": body}
            writer.write(json.dumps(got).encode())
            writer.close()
        self.server = await asyncio.start_unix_server(control, self.root / "control/control.sock")
        return link

    def console(self, ports: dict) -> None:
        self.proc, self.base = start_console(self.root, "statussite", ports, self.root / "bin", {
            "ALICE_CONSOLE_CONTAINER_RUNTIME": "control", "ALICE_CONSOLE_CONTROL_SOCKET": str(self.root / "control/control.sock"),
            "ALICE_CONSOLE_PARTS": "chat,tasks,activity,about,config,services,credentials", "ALICE_CONSOLE_VOICE": "off"})

    async def browse(self, p, label: str, shape: str, scheme: str, out: Path, fails: list[str]) -> None:
        self.label, self.out, self.fails, self.phone = f"{label}-{shape}-{scheme}", out, fails, shape == "phone"
        self.browser = await p.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
        ctx = await self.browser.new_context(**SHAPES[shape], color_scheme=scheme, service_workers="block")
        self.page = await ctx.new_page()
        self.page.on("pageerror", lambda e: fails.append(f"{self.label}: script error {e}"))
        await login(self.page, self.base)
        await open_tab(self.page, "config")
        await self.page.get_by_role("button", name="Another Alice").first.click()
        await self.page.locator("#linksState", has_text="Off").wait_for(timeout=10000)

    def bad(self, ok: bool, what: str) -> None:
        if not ok:
            self.fails.append(f"{self.label}: {what}")

    async def sees(self, text: str, where: str = "#linksRoot") -> None:
        try:
            await self.page.locator(where).get_by_text(text).first.wait_for(timeout=12000)
        except Exception:
            self.bad(False, f"doesn't say {text!r}, but {await self.page.locator(where).inner_text()!r}")

    async def chip(self, text: str) -> None:
        """How the partner stands, to the letter: "Not connected" isn't "Connected"."""
        try:
            await self.page.locator(".link .part-state").get_by_text(text, exact=True).wait_for(timeout=15000)
        except Exception:
            self.bad(False, f"should stand at {text!r}, but {await self.page.locator('#linksPartners').inner_text()!r}")

    async def snap(self, name: str) -> None:
        """The whole page: it scrolls inside the console, so the window is made long."""
        size = self.page.viewport_size
        tall = await self.page.evaluate("document.querySelector('#linksRoot').getBoundingClientRect().height")
        await self.page.set_viewport_size({"width": size["width"], "height": int(tall) + (420 if self.phone else 320)})
        await self.page.wait_for_timeout(250)
        await self.page.screenshot(path=str(self.out / f"{self.label}-{name}.png"), full_page=True)
        wide = await self.page.evaluate("document.documentElement.scrollWidth - innerWidth")
        self.bad(wide <= 0, f"{name}: {wide}px too wide")
        small = await self.page.evaluate("""() => [...document.querySelectorAll('#linksRoot button, #linksRoot summary, #linksRoot input, #linksRoot textarea')]
            .filter(b => b.offsetParent && b.getBoundingClientRect().height < 43.5).map(b => b.textContent || b.id)""")
        self.bad(not small, f"{name}: too small for a finger: {small}")
        await self.page.set_viewport_size(size)

    async def tap(self, name: str, where: str = "#linksRoot") -> None:
        await self.page.locator(where).get_by_role("button", name=name, exact=True).click()

    async def close(self) -> None:
        if hasattr(self, "browser"):
            await self.browser.close()
        self.proc.kill()
        self.proc.wait(10)


async def story(ann: House, ben: House) -> None:
    # ── off ──
    ann.bad(not await ann.page.locator("#linksNew").is_visible(), "there is something to connect while it is off")
    await ann.snap("1-off")
    for h in (ann, ben):
        await h.page.locator("#linksSwitch").click()
        await h.sees("Invite somebody")
    ann.bad(await ann.page.locator("#linkInviteName").input_value() == "Ann's Alice", "no name is suggested")
    await ann.page.locator("#linkInvite summary").click()
    await ann.snap("2-on")
    await ann.page.locator("#linkInvite summary").click()

    # ── slips ──
    await ann.page.fill("#linkAddress", "https://home.example.org")
    await ann.tap("Make an invitation")
    await ann.sees("That isn't an address")
    await ben.page.fill("#linkJoinCode", "alice1-abc")
    await ben.tap("Connect")
    await ben.sees("That isn't a whole invitation code")
    await ben.snap("3-slip")

    # ── the invitation ──
    await ann.page.fill("#linkAddress", f"127.0.0.1:{ann.port}")
    await ann.tap("Make an invitation")
    await ann.sees("It works once, for another 15 minutes")
    code = await ann.page.locator("#linkCodeText").inner_text()
    await ann.snap("4-invitation")
    await ann.tap("Copy")
    await ann.page.locator("#linkCopy", has_text="cop").wait_for(timeout=5000)
    await ben.page.fill("#linkJoinCode", code)
    await ben.tap("Connect")

    # ── is it them? ──
    await ben.chip("Is it them?")
    await ann.chip("Is it them?")                     # by itself, without a reload
    numbers = [await h.page.locator(".link-number").inner_text() for h in (ann, ben)]
    ann.bad(numbers[0] == numbers[1] and len(numbers[0]) == 14, f"the numbers are {numbers}")
    ann.bad("Ben's Alice" in await ann.page.locator(".link").inner_text(), "the other's name isn't there")
    ben.bad("Ann's Alice" in await ben.page.locator(".link").inner_text(), "the other's name isn't there")
    ann.bad(await ann.page.locator("#linkInviteForm").is_visible(), "a used code is still shown")
    await ann.snap("5-is-it-them")
    await ann.tap("Yes, that's them")
    await ann.chip("Waiting for them")
    await ann.snap("6-waiting")
    await ben.tap("Yes, that's them")
    for h in (ann, ben):
        await h.chip("Connected")
        await h.sees("No message yet")

    # ── used ──
    pid = ann.link.links.store.partners[0].id
    ann.on(ann.link.send(OutboundMessage(ChannelRef("link", pid, True), "Hello")))
    for h in (ann, ben):
        await h.sees("Last message:")
    await ann.snap("7-connected")
    await ben.snap("7-connected")

    # ── paused with one tap ──
    await ann.tap("Pause")
    await ann.chip("Paused")
    await ben.chip("Paused by them")
    await ben.snap("8-paused-by-them")
    await ann.tap("Go on")
    await ben.chip("Connected")

    # ── the other one is gone, and has another address ──
    ann.on(ann.link.stop())
    await ben.sees("Nobody answers at")
    await ben.tap("New address")
    await ben.page.locator(".link-move input").fill("nonsense here")
    await ben.tap("Save")
    await ben.sees("That isn't an address")
    await ben.snap("9-not-connected")
    await ben.page.locator(".link-move input").fill(f"localhost:{ann.port}")
    await ben.tap("Save")
    ann.on(ann.link.start())
    await ben.chip("Connected")

    # ── removed ──
    await ben.tap("Remove")
    await ben.sees("It ends at once")
    await ben.snap("10-remove")
    await ben.tap("Yes, remove")
    await ben.page.locator(".link").wait_for(state="detached", timeout=10000)
    await ann.chip("Ended by them")
    await ann.snap("11-ended")
    await ann.tap("Take it off the list")
    await ann.page.locator(".link").wait_for(state="detached", timeout=10000)
    await ann.page.locator("#linksSwitch").press("Space")            # with the keyboard
    await ann.page.locator("#linksState", has_text="Off").wait_for(timeout=10000)


async def run(out: Path) -> list[str]:
    from playwright.async_api import async_playwright

    lines.BACKOFF_MAX_S = 1.0
    loop = asyncio.new_event_loop()                   # the daemons' ends, away from the browser's
    threading.Thread(target=loop.run_forever, daemon=True).start()
    fails: list[str] = []
    async with async_playwright() as p:
        for shapes, scheme in ((("phone", "desktop"), "light"), (("desktop", "phone"), "dark")):
            with tempfile.TemporaryDirectory(prefix="links-page-") as tmp:
                ports = {"status": free_port(), "llama": free_port()}
                serve(fake_status_site([], []), ports["status"])
                serve(fake_llama(), ports["llama"])
                two = [await asyncio.to_thread(House, Path(tmp) / name.lower(), name, loop) for name in ("Ann", "Ben")]
                for h in two:
                    await asyncio.to_thread(h.console, ports)
                try:
                    for h, shape in zip(two, shapes):
                        await h.browse(p, h.owner.lower(), shape, scheme, out, fails)
                    await story(*two)
                except Exception as exc:  # noqa: BLE001
                    fails.append(f"{scheme}: {type(exc).__name__}: {str(exc)[:600]}")
                    for h in two:
                        if not hasattr(h, "page"):
                            continue
                        print(h.label, (await h.page.locator("body").inner_text())[-600:])
                        await h.page.screenshot(path=str(out / f"{h.label}-failed.png"))
                finally:
                    for h in two:
                        await h.close()
                        h.on(h.link.stop())
                        if fails and os.environ.get("SHOW_LOG"):
                            print((h.root / "console.log").read_text()[-3000:])
    return fails


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", type=Path, required=True)
    out = ap.parse_args().out
    out.mkdir(parents=True, exist_ok=True)
    fails = asyncio.run(run(out))
    print("\n".join(f"FAIL {f}" for f in fails) or "all checks passed")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
