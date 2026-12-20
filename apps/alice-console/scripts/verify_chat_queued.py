#!/usr/bin/env python3
"""Playwright pass: a message sent mid-turn shows as a queued bubble,
then switches to a normal one in place when Alice ingests it.

Everything is LOCAL and FAKE (no live Alice, no live LLM):

* ``podman-exec`` (Bazzite config): a fake ``podman`` answers like
  ``alice-client --json -p -``. The first message is a slow turn; the
  follow-up gets the daemon's ``queued`` wire event, then ``steered``
  once this script says so (a flag file). That's the real ingest
  signal the console reacts to.
* ``statussite`` (aimax1 config): a fake status-site that runs the REAL
  ``status_site.server.handle_chat`` / ``read_chat`` against a temp
  status dir; this script plays the speaking daemon by appending the
  same ``.chat-status.jsonl`` rows it writes (``turn_start`` + ``read``
  for the running turn; ``read`` for the follow-up when its turn starts).

Per mode: send → follow-up → the follow-up bubble is ``.queued`` with the
"Queued" tag (full-page screenshot) → reload, still queued → ingest →
the SAME bubble (one bubble, same client_id) is normal (screenshot); no
"Delivered — queued" Alice bubble anywhere.

  python3 apps/alice-console/scripts/verify_chat_queued.py --out /tmp/queued-shots

Exit 0 = all checks passed.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
import textwrap
import time
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[2] / "src"))
from verify_local_backends import free_port, serve, start_console  # noqa: E402
from verify_chat_stream import chat, login, send  # noqa: E402

FAKE_PODMAN = textwrap.dedent('''\
    #!/usr/bin/env python3
    import json, os, sys, time
    prompt = sys.stdin.read()
    flag = os.environ["FAKE_INGEST_FLAG"]
    def out(ev):
        sys.stdout.write(json.dumps(ev) + "\\n"); sys.stdout.flush()
    out({"type": "ack"})
    if "follow-up" in prompt:
        out({"type": "queued"})          # daemon diverted it into the running turn
        while not os.path.exists(flag):  # ... until pi drains it at the next step
            time.sleep(0.1)
        out({"type": "steered"})
        out({"type": "done"})
        sys.exit(0)
    tid = "t" + str(int(time.time() * 1000))
    out({"type": "turn_start", "turn_id": tid})
    out({"type": "tool_call_start", "tool_use_id": "x", "name": "Bash"})
    while not os.path.exists(flag):
        time.sleep(0.1)
    out({"type": "tool_call_end", "tool_use_id": "x", "is_error": False})
    text = "Done with the first thing, and I saw your follow-up."
    out({"type": "reply", "turn_id": tid, "reply_index": 0, "text": text})
    out({"type": "chunk", "text": text})
    out({"type": "done"})
''')


def real_status_site(root: Path):
    """Fake status-site process boundary, real chat code."""
    from status_site import server as ss
    from status_site.chat_status import ChatStatusWriter

    cfg = ss.Config(
        status_dir=root / "status", surface_dir=root / "surface",
        upload_dir=root / "uploads", key="fake-key",
    )
    cfg.status_dir.mkdir(parents=True)
    app = FastAPI()

    @app.get("/api/chat")
    async def get_chat(limit: int = 200):
        return {"messages": ss.read_chat(cfg, limit=limit)}

    @app.post("/api/chat")
    async def post_chat(req: Request):
        try:
            return ss.handle_chat(cfg, await req.json())
        except ss.ReplyError as e:
            return JSONResponse({"error": str(e)}, status_code=e.code)

    @app.get("/api/events")
    async def events():
        async def gen():
            yield b'data: {"type":"snapshot"}\n\n'
            while True:
                await asyncio.sleep(15)
                yield b": keepalive\n\n"
        return StreamingResponse(gen(), media_type="text/event-stream")

    def jason_at(needle: str) -> str:
        for m in ss.read_chat(cfg, limit=0):
            if m.get("from") == "jason" and needle in m.get("text", ""):
                return m["at"]
        raise AssertionError(f"no stored row for {needle!r}")

    class Speaking:
        """Writes what the speaking daemon writes, nothing else."""

        def start_turn(self, needle: str) -> ChatStatusWriter:
            w = ChatStatusWriter(cfg.status_dir, f"turn-{time.time_ns()}")
            w.turn_start()
            w.read(jason_at(needle))
            return w

        def reply(self, text: str) -> None:
            ss.append_chat(cfg, {"from": "alice", "at": ss.now_iso(), "text": text})

    return app, cfg, Speaking()


async def bubbles(page) -> list[dict]:
    return await chat(page).evaluate("""el => [...el.shadowRoot.querySelectorAll('.chat-bubble')]
        .map(b => ({cls: b.className, text: b.querySelector('.body')?.textContent.trim() || '',
                    tag: b.querySelector('.queued-tag')?.textContent || ''}))""")


async def wait_for(page, pred, timeout=15.0, what=""):
    end = time.time() + timeout
    while time.time() < end:
        bs = await bubbles(page)
        if pred(bs):
            return bs
        await page.wait_for_timeout(100)
    raise AssertionError(f"timed out: {what}; bubbles={bs}")


def follow(bs):
    return [b for b in bs if "jason" in b["cls"] and "follow-up" in b["text"]]


async def run_mode(mode: str, base: str, out: Path, ingest, start=None) -> list[str]:
    from playwright.async_api import async_playwright

    fails: list[str] = []
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=["--no-sandbox"])
        for vp_name, vp in (("desktop", {"width": 1280, "height": 900}),
                            ("phone", {"width": 390, "height": 844})):
            tag = f"{mode}-{vp_name}"
            ctx = await browser.new_context(viewport=vp)
            page = await ctx.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            await login(page, base)
            try:
                if vp_name == "desktop":
                    await send(page, "Please do the first thing")
                    if start:
                        await page.wait_for_timeout(500)
                        start("first thing")
                    await page.wait_for_timeout(800)
                    await send(page, "follow-up: also check the logs")
                bs = await wait_for(page, lambda bs: any("queued" in b["cls"] for b in follow(bs)),
                                    what="follow-up rendered queued")
                f = follow(bs)
                if len(f) != 1:
                    fails.append(f"{tag}: {len(f)} follow-up bubbles while queued (want 1)")
                if "Queued" not in f[0]["tag"]:
                    fails.append(f"{tag}: queued bubble has no 'Queued' label ({f[0]})")
                if any("Delivered" in b["text"] for b in bs):
                    fails.append(f"{tag}: a 'Delivered — queued' Alice bubble rendered")
                shot = out / f"{tag}-1-queued.png"
                await page.screenshot(path=str(shot), full_page=True)
                print("screenshot", shot)
                if vp_name == "desktop":
                    await page.reload()
                    await chat(page).locator("textarea").wait_for(timeout=10000)
                    await wait_for(page, lambda bs: any("queued" in b["cls"] for b in follow(bs)),
                                   what="still queued after a reload")
            except AssertionError as e:
                fails.append(f"{tag}: {e}")
            await ctx.close()
            if errors:
                fails.append(f"{tag}: page errors {errors[:3]}")
        # Ingest, then check both viewports again (fresh pages = reload too).
        ingest()
        for vp_name, vp in (("desktop", {"width": 1280, "height": 900}),
                            ("phone", {"width": 390, "height": 844})):
            tag = f"{mode}-{vp_name}"
            ctx = await browser.new_context(viewport=vp)
            page = await ctx.new_page()
            await login(page, base)
            try:
                bs = await wait_for(
                    page, lambda bs: follow(bs) and not any("queued" in b["cls"] for b in follow(bs))
                    and any("saw your follow-up" in b["text"] for b in bs),
                    what="follow-up normal after ingest")
                if len(follow(bs)) != 1:
                    fails.append(f"{tag}: {len(follow(bs))} follow-up bubbles after ingest (want 1)")
                if any("Delivered" in b["text"] for b in bs):
                    fails.append(f"{tag}: a 'Delivered' Alice bubble rendered after ingest")
                shot = out / f"{tag}-2-ingested.png"
                await page.screenshot(path=str(shot), full_page=True)
                print("screenshot", shot)
            except AssertionError as e:
                fails.append(f"{tag}: {e}")
            await ctx.close()
        await browser.close()
    return fails


async def in_place_check(mode: str, base: str, out: Path, ingest, start=None) -> list[str]:
    """One page kept open across ingest: the queued element is replaced in
    place by a normal one (no second bubble), live."""
    from playwright.async_api import async_playwright

    fails: list[str] = []
    tag = f"{mode}-live"
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=["--no-sandbox"])
        page = await (await browser.new_context(viewport={"width": 1280, "height": 900})).new_page()
        await login(page, base)
        await send(page, "Please do the first thing")
        if start:
            await page.wait_for_timeout(500)
            start("first thing")
        await page.wait_for_timeout(800)
        await send(page, "follow-up: also check the logs")
        try:
            await wait_for(page, lambda bs: any("queued" in b["cls"] for b in follow(bs)),
                           what="queued")
            await page.screenshot(path=str(out / f"{tag}-1-queued.png"), full_page=True)
            ingest()
            bs = await wait_for(page, lambda bs: follow(bs)
                                and not any("queued" in b["cls"] for b in follow(bs)),
                                what="switched in place")
            if len(follow(bs)) != 1:
                fails.append(f"{tag}: {len(follow(bs))} follow-up bubbles after the switch")
            await wait_for(page, lambda bs: any("saw your follow-up" in b["text"] for b in bs),
                           what="reply")
            await page.screenshot(path=str(out / f"{tag}-2-ingested.png"), full_page=True)
        except AssertionError as e:
            fails.append(f"{tag}: {e}")
        await browser.close()
    return fails


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/queued-shots")
    ap.add_argument("--modes", default="podman-exec,statussite")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    fails: list[str] = []
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        bindir = td / "bin"
        bindir.mkdir()
        (bindir / "podman").write_text(FAKE_PODMAN)
        (bindir / "podman").chmod(0o755)
        for mode in args.modes.split(","):
            for run in ("pages", "live"):
                root = td / f"{mode}-{run}"
                root.mkdir()
                flag = root / "ingest.flag"
                os.environ["FAKE_INGEST_FLAG"] = str(flag)
                ports = {"status": free_port(), "llama": free_port()}
                start = None
                if mode == "statussite":
                    app, _cfg, speaking = real_status_site(root)
                    assert serve(app, ports["status"])
                    turn = {}

                    def start(needle, speaking=speaking, turn=turn):
                        turn["w"] = speaking.start_turn(needle)

                    def ingest(speaking=speaking, turn=turn):
                        # Turn 1 answers and ends; the follow-up's turn starts (read).
                        speaking.reply("Done with the first thing, and I saw your follow-up.")
                        turn["w"].turn_end()
                        speaking.start_turn("follow-up")
                else:
                    def ingest(flag=flag):
                        flag.write_text("go")
                proc, base = start_console(root, mode, ports, bindir)
                try:
                    if run == "pages":
                        fails += asyncio.run(run_mode(mode, base, out, ingest, start))
                    else:
                        fails += asyncio.run(in_place_check(mode, base, out, ingest, start))
                finally:
                    proc.terminate()
                    proc.wait(timeout=10)
                if "Traceback" in (root / "console.log").read_text():
                    fails.append(f"{mode}-{run}: Traceback in console log")
    for f in fails:
        print("FAIL", f)
    print("OK" if not fails else f"{len(fails)} failure(s)", "— screenshots in", out)
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
