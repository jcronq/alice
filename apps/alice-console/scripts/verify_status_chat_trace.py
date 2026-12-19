#!/usr/bin/env python3
"""Playwright pass: the thinking + tool-call block in statussite mode (aimax1).

Everything is LOCAL and FAKE (no live Alice, no live LLM, no live console):
a fake status-site (chat store + SSE ``section.update``) whose POST
/api/chat starts a fake status-chat turn. The fake turn runs the REAL
daemon pieces — pi's ``PiEventTranslator`` (``stream_thinking``) feeding
``DraftStreamer(trace=True)`` feeding ``status_site.chat_trace.
ChatTraceWriter`` — so the sidecar ``.chat-trace.jsonl`` is byte-for-byte
what the speaking daemon writes. The bearer token / API key in the fake
tool call must come out redacted. The fake status-site never serves the
sidecar (like the real one).

Two consoles in ``statussite`` mode share the fake status-site and the
sidecar: ``ALICE_CONSOLE_CHAT_TRACE=1`` and ``=0``. Per browser
(desktop Chromium 1280x900; iPhone 13 — WebKit when it launches, else
Chromium mobile emulation):

  on:
    1. live:    block appears below Jason's message, collapsed, spinner,
                "Thinking… · N steps"; it is not a chat bubble.
    2. reload:  reload mid-turn → the block is back (sidecar replay).
    3. expand:  thinking text, tool names, inputs, truncated result;
                secrets NOT anywhere in the page.
    4. done:    "Thinking · 5 steps · Ns", no spinner; reply once below it.
    5. persist: reload → still there + expanded; collapse → reload → collapsed.
  off:
    6. a new turn (its trace IS in the sidecar) → no block, no reasoning text.

  python3 scripts/verify_status_chat_trace.py --out /tmp/status-trace-shots [--browsers chromium,iphone]

Exit 0 = all checks passed.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import importlib
import json
import os
import sys
import tempfile
import threading
import time
import types
import uuid
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_chat_trace import (  # noqa: E402
    APIKEY, BEARER, REPLY, THINK_1, THINK_2, chat, login, page_text, send, summary,
)
from verify_local_backends import free_port, serve, start_console  # noqa: E402

REPO = Path(__file__).resolve().parents[3]
SRC = REPO / "src"
sys.path.insert(0, str(SRC))
# Load the daemon's pipeline modules without importing alice_speaking's
# package __init__ (heavy deps); same trick as verify_chat_trace.py.
_pkg = types.ModuleType("alice_pipeline")
_pkg.__path__ = [str(SRC / "alice_speaking" / "pipeline")]
sys.modules["alice_pipeline"] = _pkg
drafts = importlib.import_module("alice_pipeline.drafts")
from kernels.pi.translator import PiEventTranslator  # noqa: E402
from status_site.chat_trace import ChatTraceWriter, now_iso  # noqa: E402


class FakeStatusSite:
    def __init__(self, status_dir: Path, scale: float) -> None:
        self.status_dir = status_dir
        self.scale = scale
        self.rows: list[dict] = []
        self.rev = 0
        self.lock = threading.Lock()

    def bump(self) -> None:
        with self.lock:
            self.rev += 1

    async def turn(self, message_at: str) -> None:
        """One fake status-chat surface turn, the way the daemon runs it."""
        tid = uuid.uuid4().hex[:12]
        w = ChatTraceWriter(self.status_dir, tid, message_at)
        w.begin()
        st = drafts.DraftStreamer(push=w.push, channel=None, turn_id=tid, trace=True)
        tr = PiEventTranslator(lambda *a, **k: None, stream_partial=True, stream_thinking=True)
        s = self.scale

        async def ame(e):
            await tr.handle({"type": "message_update", "assistantMessageEvent": e}, [st])

        async def think(text):
            await ame({"type": "thinking_start", "contentIndex": 0})
            for word in text.split(" "):
                await ame({"type": "thinking_delta", "contentIndex": 0, "delta": word + " "})
                await asyncio.sleep(0.12 * s)
            await ame({"type": "thinking_end", "contentIndex": 0, "content": text})

        async def tool(cid, name, args, result, secs):
            await tr.handle({"type": "tool_execution_start", "toolName": name, "toolCallId": cid,
                             "args": args}, [st])
            await asyncio.sleep(secs * s)
            await tr.handle({"type": "tool_execution_end", "toolCallId": cid, "isError": False,
                             "result": {"content": [{"type": "text", "text": result}], "details": {}}},
                            [st])

        await tr.handle({"type": "message_start", "message": {"role": "assistant"}}, [st])
        await think(THINK_1)
        await tool("c1", "bash", {"command": f"curl -s -H 'Authorization: Bearer {BEARER}' "
                                  f"http://127.0.0.1:9/health && ANTHROPIC_API_KEY={APIKEY} check"},
                   '{"status": "ok", "uptime_s": 86400}', 1.5)
        await tool("c2", "read", {"path": "/home/alice/alice-mind/config/model.yml"},
                   "\n".join(f"line {i}: speaking.model = qwen" for i in range(400)), 1.0)
        await tr.handle({"type": "message_start", "message": {"role": "assistant"}}, [st])
        await think(THINK_2)
        # The status-chat reply is a Bash `status-chat "..."` call.
        await tool("c3", "bash", {"command": f"status-chat {json.dumps(REPLY)}"}, "posted", 2.0)
        self.rows.append({"from": "alice", "at": now_iso(), "text": REPLY})
        self.bump()
        await st.close()
        w.end()

    def app(self) -> FastAPI:
        app = FastAPI()

        @app.get("/api/chat")
        async def get_chat(limit: int = 200):
            return {"messages": self.rows[-limit:]}

        @app.post("/api/chat")
        async def post_chat(req: Request):
            d = await req.json()
            at = now_iso()
            row = {"id": uuid.uuid4().hex, "from": "jason", "at": at, "text": d.get("text", ""),
                   "files": [], "attachments": []}
            if d.get("client_id"):
                row["client_id"] = d["client_id"]
            self.rows.append(row)
            self.bump()
            asyncio.get_running_loop().create_task(self.turn(at))
            return {"ok": True}

        @app.get("/api/events")
        async def events():
            async def gen():
                yield b": alice-sse v1\n\n"
                yield b'data: {"type": "section.update", "section": "chat"}\n\n'
                seen = self.rev
                while True:
                    await asyncio.sleep(0.25)
                    if self.rev != seen:
                        seen = self.rev
                        yield b'data: {"type": "section.update", "section": "chat"}\n\n'
            return StreamingResponse(gen(), media_type="text/event-stream")

        return app


async def run_browser(kind: str, base: str, base_off: str, out: Path) -> list[str]:
    from playwright.async_api import async_playwright

    fails: list[str] = []

    def check(ok: bool, msg: str) -> None:
        if not ok:
            fails.append(f"{kind}: {msg}")

    async with async_playwright() as p:
        if kind == "webkit":
            browser = await p.webkit.launch()
            mk = lambda: browser.new_context(**p.devices["iPhone 13"])  # noqa: E731
        elif kind == "iphone":
            browser = await p.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
            dev = {k: v for k, v in p.devices["iPhone 13"].items() if k != "default_browser_type"}
            mk = lambda: browser.new_context(**dev)  # noqa: E731
        else:
            browser = await p.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
            mk = lambda: browser.new_context(viewport={"width": 1280, "height": 900})  # noqa: E731
        ctx = await mk()
        page = await ctx.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        await login(page, base)
        trace = chat(page).locator(".trace")
        q = f"is the service healthy? ({kind})"

        # 1. live
        await send(page, q)
        await trace.first.wait_for(timeout=15000)
        check(await trace.count() == 1, "exactly one trace block")
        check(await chat(page).locator(".chat-bubble .trace, .trace.chat-bubble").count() == 0,
              "trace is not a chat bubble")
        check(await trace.locator("details").get_attribute("open") is None, "collapsed by default")
        check(await trace.evaluate("e => e.classList.contains('live')"), "live spinner while running")
        s1 = await summary(page)
        check(s1.startswith("Thinking…") and "step" in s1, f"live summary {s1!r}")
        await page.wait_for_function(
            """() => { const s = document.querySelector('alice-chat').shadowRoot.querySelector('.trace summary');
                       return s && /· [2-9] steps/.test(s.textContent); }""", timeout=20000)
        await page.screenshot(path=str(out / f"{kind}-1-live-collapsed.png"), full_page=True)

        # 2. reload mid-turn: the console replays the sidecar's live turn
        await page.reload()
        await chat(page).locator("textarea").wait_for(timeout=10000)
        await trace.first.wait_for(timeout=10000)
        check(await trace.count() == 1, "block restored after mid-turn reload")
        with contextlib.suppress(Exception):  # class lands on the next animation frame
            await page.wait_for_function(
                """() => document.querySelector('alice-chat').shadowRoot
                     .querySelector('.trace.live')""", timeout=3000)
        check(await trace.evaluate("e => e.classList.contains('live')"), "restored block is live")

        # 3. expand (live)
        await trace.locator("summary").click()
        await trace.locator(".trace-step").first.wait_for(timeout=5000)
        await page.wait_for_function(
            """() => /\\[REDACTED\\]/.test(
                 document.querySelector('alice-chat').shadowRoot.querySelector('.trace-steps').textContent)""",
            timeout=15000)
        await page.screenshot(path=str(out / f"{kind}-2-live-expanded.png"), full_page=True)

        # 4. done
        await chat(page).locator(".chat-bubble.alice", has_text="All set").wait_for(timeout=30000)
        await page.wait_for_function(
            """() => { const t = document.querySelector('alice-chat').shadowRoot.querySelector('.trace');
                       return t && !t.classList.contains('live'); }""", timeout=15000)
        s2 = await summary(page)
        check(s2.startswith("Thinking ·") and "5 steps" in s2 and s2.endswith("s"), f"final summary {s2!r}")
        steps_text = await trace.locator(".trace-steps").text_content() or ""
        for needle in ("Let me look at its status", "bash", "read", "Authorization: [REDACTED]",
                       "[truncated", "I'll tell him it's healthy", "status-chat"):
            check(needle in steps_text, f"expanded block shows {needle!r}")
        body = await page_text(page)
        for secret in (BEARER, APIKEY):
            check(secret not in body, f"secret {secret[:8]}… leaked into the page")
        order = await page.evaluate(
            """(q) => { const r = document.querySelector('alice-chat').shadowRoot;
                       const kids = Array.from(r.querySelector('.chat-log, [part=log], .log').children);
                       const j = kids.findIndex(k => k.classList.contains('jason') && k.textContent.includes(q));
                       const t = kids.findIndex(k => k.classList.contains('trace'));
                       const a = kids.findIndex(k => k.classList.contains('alice') && /All set/.test(k.textContent));
                       return [j, t, a]; }""", q)
        check(-1 not in order and order[0] < order[1] < order[2], f"message < block < reply {order}")
        check(await chat(page).locator(".chat-bubble.alice", has_text="All set").count() == 1, "reply once")
        await page.screenshot(path=str(out / f"{kind}-3-done-expanded.png"), full_page=True)

        # 5. persist
        await page.reload()
        await chat(page).locator("textarea").wait_for(timeout=10000)
        await trace.first.wait_for(timeout=10000)
        check(await trace.count() == 1, "one block after reload")
        check(await trace.locator("details").get_attribute("open") is not None, "expansion kept over reload")
        with contextlib.suppress(Exception):  # label paints on the next animation frame
            await page.wait_for_function(
                """() => /5 steps/.test(document.querySelector('alice-chat').shadowRoot
                     .querySelector('.trace .trace-sum').textContent)""", timeout=5000)
        check("5 steps" in await summary(page), "persisted block after reload")
        order = await page.evaluate(
            """(q) => { const r = document.querySelector('alice-chat').shadowRoot;
                       const kids = Array.from(r.querySelector('.chat-log, [part=log], .log').children);
                       const j = kids.findIndex(k => k.classList.contains('jason') && k.textContent.includes(q));
                       const t = kids.findIndex(k => k.classList.contains('trace'));
                       return [j, t]; }""", q)
        check(order[1] == order[0] + 1, f"reloaded block sits right below its message {order}")
        await page.screenshot(path=str(out / f"{kind}-4-reloaded-expanded.png"), full_page=True)
        await trace.locator("summary").click()
        await page.wait_for_function(
            """() => !document.querySelector('alice-chat').shadowRoot.querySelector('.trace details').open""")
        await asyncio.sleep(0.3)
        await page.reload()
        await chat(page).locator("textarea").wait_for(timeout=10000)
        await trace.first.wait_for(timeout=10000)
        check(await trace.locator("details").get_attribute("open") is None, "collapse kept over reload")
        await page.screenshot(path=str(out / f"{kind}-5-reloaded-collapsed.png"), full_page=True)
        if errors:
            fails.append(f"{kind}: page errors {errors[:3]}")
        await ctx.close()

        # 6. trace off: same status-site + sidecar, console knob off
        ctx = await mk()
        page = await ctx.new_page()
        await login(page, base_off)
        await send(page, f"off-check ({kind})")
        await asyncio.sleep(3.0)  # the turn's trace is in the sidecar by now
        check(await chat(page).locator(".trace").count() == 0, "no block when the console knob is off")
        body = await page_text(page)
        for needle in (THINK_1[:30], THINK_2[:30], BEARER, "model.yml"):
            check(needle not in body, f"trace-off page shows {needle[:20]!r}")
        await page.screenshot(path=str(out / f"{kind}-6-trace-off.png"), full_page=True)
        await ctx.close()
        await browser.close()
    return fails


def run_one(kind: str, out: Path, scale: float) -> list[str]:
    """Fresh fake status-site + sidecar + two consoles for one browser."""
    fails: list[str] = []
    with tempfile.TemporaryDirectory() as td:
        status_dir = Path(td) / "status"
        status_dir.mkdir()
        site = FakeStatusSite(status_dir, scale)
        status_port = free_port()
        assert serve(site.app(), status_port), "fake status-site failed to start"
        bindir = Path(td) / "bin"
        bindir.mkdir()
        os.environ["ALICE_CONSOLE_STATUS_DIR"] = str(status_dir)
        procs = []
        try:
            bases = {}
            for flag in ("1", "0"):
                root = Path(td) / f"console-{flag}"
                root.mkdir()
                os.environ["ALICE_CONSOLE_CHAT_TRACE"] = flag
                proc, base = start_console(root, "statussite",
                                           {"status": status_port, "llama": free_port()}, bindir)
                procs.append((proc, root))
                bases[flag] = base
            fails += asyncio.run(run_browser(kind, bases["1"], bases["0"], out))
            time.sleep(4)  # let the off-check turn finish writing
        finally:
            for proc, root in procs:
                proc.terminate()
                proc.wait(timeout=10)
                log = (root / "console.log").read_text()
                for needle in ("Traceback", BEARER, APIKEY):
                    if needle in log:
                        fails.append(f"{kind}: console log contains {needle[:12]!r}")
            os.environ.pop("ALICE_CONSOLE_CHAT_TRACE", None)
            os.environ.pop("ALICE_CONSOLE_STATUS_DIR", None)
        raw = (status_dir / ".chat-trace.jsonl").read_text()
        for secret in (BEARER, APIKEY):
            if secret in raw:
                fails.append(f"{kind}: sidecar holds unredacted {secret[:8]}…")
    return fails


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/status-trace-shots")
    ap.add_argument("--browsers", default="chromium,iphone")
    ap.add_argument("--scale", type=float, default=1.0, help="stretch the fake turn")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    fails: list[str] = []
    for kind in args.browsers.split(","):
        fails += run_one(kind, out, args.scale)
    for f in fails:
        print("FAIL", f)
    print("OK" if not fails else f"{len(fails)} failure(s)", "— screenshots in", out)
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
