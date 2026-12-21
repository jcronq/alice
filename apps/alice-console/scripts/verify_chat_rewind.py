#!/usr/bin/env python3
"""Playwright pass for chat rewind / edit / delete — local temp root only.

Spins up a throwaway FastAPI app that serves the real ``<alice-chat>``
bundle and wires ``POST /api/chat/mutate`` through the real
``history_ops.run`` → ``context_rewind.handle_request`` → a fake
Claude-SDK-shaped session in a temp dir (no live Alice, no LLM, no
Bazzite/aimax state). Drives a phone viewport (390x844, touch) and a
desktop viewport, screenshots the menu / confirm / post-mutation
states, and checks the mutation reached the model-context store by
message COUNT and session id only (never content).

    python3 apps/alice-console/scripts/verify_chat_rewind.py --out /tmp/rewind-shots

Exit 0 = all checks passed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import socket
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "src"))

import uvicorn  # noqa: E402
from fastapi import FastAPI, Request  # noqa: E402
from fastapi.responses import HTMLResponse, JSONResponse, Response  # noqa: E402

from alice_speaking import context_rewind as cr  # noqa: E402
from web_components.alice_chat import history_ops  # noqa: E402
from web_components.alice_chat.mount import mount_alice_chat  # noqa: E402

PAGE = """<!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1">
<style>html,body{margin:0;height:100%;background:#0b0d12;color:#eee;font-family:system-ui}
alice-chat{display:block;height:100vh}</style></head><body>
<alice-chat endpoint="/api/chat" history="/api/chat" stream="/api/chat/stream"
  mutate-url="/api/chat/mutate" channel="console" instance-id="rewind-verify"></alice-chat>
<script type="module" src="/shared/alice-chat/alice-chat.js"></script></body></html>"""


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(ts))


class World:
    """Temp-root Alice: fake Claude session + editor + display log."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.state = root / "state"
        self.state.mkdir()
        self.store = cr.ClaudeSessionStore(Path("/verify/cwd"), config_dir=root / "claude")
        self.sid: str | None = None
        self.parent: str | None = None
        self.log = root / "chat.jsonl"
        self.editor = cr.ContextEditor(
            store=self.store,
            state_dir=self.state,
            session_path=self.state / "session.json",
            turn_log_path=self.state / "speaking-turns.jsonl",
            summary_path=self.state / "context-summary.md",
            state=cr.EditorState(self._get, self._set, lambda: False),
        )
        self.clock = time.time() - 3600

    def _get(self):
        return self.sid

    def _set(self, sid):
        self.sid = sid
        self.parent = self.store.leaf(sid) if sid else None

    def _append(self, entry: dict) -> None:
        if self.sid is None:
            self.sid = str(uuid.uuid4())
        p = self.store.project_dir / f"{self.sid}.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        u = str(uuid.uuid4())
        with p.open("a") as fh:
            fh.write(json.dumps({**entry, "uuid": u, "parentUuid": self.parent,
                                 "sessionId": self.sid, "isSidechain": False}) + "\n")
        self.parent = u

    def _row(self, frm: str, ts: float, text: str) -> None:
        with self.log.open("a") as fh:
            fh.write(json.dumps({"id": uuid.uuid4().hex, "from": frm, "at": _iso(ts), "text": text}) + "\n")

    def chat_turn(self, text: str, reply: str) -> None:
        self.clock += 5
        at = self.clock
        self._row("jason", at, text)
        prompt = f"---\ntype: status-chat\nmessage_at: {_iso(at)}\n---\n{text}"
        start = at + 1
        real = cr.time.time
        cr.time.time = lambda: start
        self.editor.begin_turn(turn_id=uuid.uuid4().hex[:12], kind="surface", prompt=prompt)
        cr.time.time = real
        self._append({"type": "user", "message": {"role": "user", "content": prompt}})
        self._append({"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": "t", "name": "Bash", "input": {"command": "status-chat " + json.dumps(reply)}}]}})
        self._row("alice", start + 1, reply)
        self._append({"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t", "content": "posted"}]}})
        self._append({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "ok"}]}})
        with (self.state / "speaking-turns.jsonl").open("a") as fh:
            fh.write(json.dumps({"ts": start + 2.5, "inbound": prompt, "outbound": reply}) + "\n")
        end = start + 2
        cr.time.time = lambda: end
        self.editor.end_turn()
        cr.time.time = real
        self.clock = end

    def count(self) -> int:
        return len(self.store.messages(self.sid)) if self.sid else 0


def build_app(world: World) -> FastAPI:
    app = FastAPI()
    mount_alice_chat(app)
    lock = asyncio.Lock()
    loop_box: dict = {}

    @app.on_event("startup")
    async def _grab_loop() -> None:
        loop_box["loop"] = asyncio.get_running_loop()

    @app.get("/")
    async def index():
        return HTMLResponse(PAGE)

    @app.get("/api/chat")
    async def history():
        return {"messages": history_ops.read_rows(world.log)}

    @app.get("/api/chat/stream")
    async def stream():
        return Response(status_code=204)

    @app.post("/api/chat")
    async def send(request: Request):
        body = await request.json()
        text = str(body.get("text") or "")
        world.clock = time.time() - 4
        await asyncio.to_thread(world.chat_turn, text, f"(fake reply to: {text[:40]})")
        return {"ok": True}

    def call_daemon(payload):
        fut = asyncio.run_coroutine_threadsafe(
            cr.handle_request(world.editor, lock, payload), loop_box["loop"]
        )
        return fut.result(timeout=30)

    @app.post("/api/chat/mutate")
    async def mutate(request: Request):
        body = await request.json()
        try:
            out = await asyncio.to_thread(
                history_ops.run,
                display=history_ops.LocalDisplay(world.log, world.root / "chat.bak"),
                body=body,
                call_daemon=call_daemon,
            )
        except history_ops.HistoryOpError as e:
            return JSONResponse({"detail": e.msg}, status_code=e.status)
        return out

    return app


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def long_press(page, locator, ms: int = 700) -> None:
    box = await locator.bounding_box()
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    cdp = await page.context.new_cdp_session(page)
    pt = [{"x": x, "y": y}]
    await cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": pt})
    await page.wait_for_timeout(ms)
    await cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})


async def run(out: Path) -> int:
    from playwright.async_api import async_playwright

    failures: list[str] = []

    def check(cond: bool, msg: str) -> None:
        print(("PASS " if cond else "FAIL ") + msg)
        if not cond:
            failures.append(msg)

    with tempfile.TemporaryDirectory(prefix="rewind-verify-") as tmp:
        world = World(Path(tmp))
        for q, a in [
            ("What's on the calendar today?", "Dentist at 2, then nothing."),
            ("Move the dentist to Friday?", "Done — Friday 2pm."),
            ("Actually, what about Thursday?", "Thursday 2pm works too. Want me to switch?"),
            ("Never mind, keep Friday.", "Keeping Friday."),
        ]:
            world.chat_turn(q, a)
        port = _free_port()
        server = uvicorn.Server(uvicorn.Config(build_app(world), host="127.0.0.1", port=port, log_level="warning"))
        th = threading.Thread(target=server.run, daemon=True)
        th.start()
        for _ in range(50):
            if server.started:
                break
            time.sleep(0.1)
        base = f"http://127.0.0.1:{port}/"
        out.mkdir(parents=True, exist_ok=True)

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])

            # ── phone: long-press → rewind to an Alice message ──
            ctx = await browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True,
                                            is_mobile=True, device_scale_factor=2)
            page = await ctx.new_page()
            page.on("pageerror", lambda e: print("PAGEERR", e))
            page.on("console", lambda m: print("CONSOLE", m.text) if m.type == "error" else None)
            await page.goto(base)
            chat = page.locator("alice-chat")
            bubbles = chat.locator(".chat-bubble")
            await bubbles.nth(7).wait_for()
            await page.screenshot(path=str(out / "phone-1-before.png"))
            us = await bubbles.nth(1).evaluate("e => getComputedStyle(e).userSelect || getComputedStyle(e).webkitUserSelect")
            check(us == "none", f"phone: bubbles not text-selectable on long-press (user-select={us})")
            sid0, n0 = world.sid, world.count()
            await long_press(page, bubbles.nth(3))  # Alice: "Done — Friday 2pm."
            sheet = chat.locator(".msg-sheet")
            await sheet.wait_for(state="visible", timeout=3000)
            check(await sheet.locator('[data-action="rewind"]').is_visible(), "phone: long-press opens action sheet")
            await page.screenshot(path=str(out / "phone-2-menu.png"))
            await sheet.locator('[data-action="rewind"]').tap()
            await sheet.locator('[data-action="confirm"]').wait_for(timeout=5000)
            note = await sheet.locator(".sheet-note").first.text_content()
            check("Drops 4 later messages" in (note or ""), "phone: confirm shows server dry-run counts")
            await page.screenshot(path=str(out / "phone-3-confirm.png"))
            await sheet.locator('[data-action="confirm"]').tap()
            await page.wait_for_function(
                "() => document.querySelector('alice-chat').shadowRoot.querySelectorAll('.chat-bubble').length === 4")
            await page.wait_for_timeout(300)
            await page.screenshot(path=str(out / "phone-4-after-rewind.png"))
            n1 = world.count()
            check(world.sid != sid0, f"phone: model session forked ({sid0[:8]} → {(world.sid or '')[:8]})")
            check(n1 < n0, f"phone: model context message count {n0} → {n1}")
            check(len(history_ops.read_rows(world.log)) == 4, "phone: display log has 4 rows")
            await ctx.close()

            # ── desktop: hover ⋯, right-click, edit Alice msg, delete, rewind+resend ──
            ctx = await browser.new_context(viewport={"width": 1280, "height": 820})
            page = await ctx.new_page()
            page.on("pageerror", lambda e: print("PAGEERR", e))
            await page.goto(base)
            chat = page.locator("alice-chat")
            bubbles = chat.locator(".chat-bubble")
            await bubbles.nth(3).wait_for()
            await bubbles.nth(1).hover()
            check(await bubbles.nth(1).locator(".msg-actions-btn").is_visible(), "desktop: hover shows ⋯ button")
            await page.screenshot(path=str(out / "desktop-1-hover.png"))
            await bubbles.nth(3).click(button="right")
            sheet = chat.locator(".msg-sheet")
            await sheet.wait_for(state="visible")
            await page.screenshot(path=str(out / "desktop-2-contextmenu.png"))
            await sheet.locator('[data-action="edit"]').click()
            # Edit happens in the normal composer (✎ Editing strip), not a sheet.
            await chat.locator(".edit-strip").wait_for(state="visible")
            ta = chat.locator("textarea[part=textarea]")
            await ta.fill("Done — moved to Friday 2pm. (edited)")
            await page.wait_for_timeout(300)
            await page.screenshot(path=str(out / "desktop-3-edit.png"))
            sid1, n1 = world.sid, world.count()
            await chat.locator("[part=btn-send]").click()
            await chat.locator(".chat-bubble .edited").first.wait_for()
            check(world.sid != sid1 and world.count() == n1,
                  f"desktop: alice edit forked session in place (count {n1} → {world.count()})")
            em = [args.get("command") for e in world.store.messages(world.sid)
                  for name, args in world.store.tool_calls(e) if cr.is_chat_emission(name, args)]
            check(len(em) == 2 and "(edited)" in em[1], "desktop: edit reached the model's tool call (count/marker only)")
            await page.screenshot(path=str(out / "desktop-4-after-edit.png"))

            # delete first Jason message
            await bubbles.nth(0).click(button="right")
            await sheet.locator('[data-action="delete"]').click()
            await sheet.locator('[data-action="confirm"]').click()
            await page.wait_for_function(
                "() => document.querySelector('alice-chat').shadowRoot.querySelectorAll('.chat-bubble').length === 3")
            prompts = [e for e in world.store.messages(world.sid) if world.store.is_prompt(e)]
            check(len(prompts) == 2 and prompts[0]["message"]["content"] == cr.REDACTED_USER,
                  "desktop: delete redacted the prompt in the model context")
            await page.screenshot(path=str(out / "desktop-5-after-delete.png"))

            # rewind & resend the remaining Jason message
            n2 = world.count()
            await bubbles.nth(1).click(button="right")
            await sheet.locator('[data-action="rewind"]').click()
            await sheet.locator('[data-action="confirm"]').click()
            await page.wait_for_function(
                "() => [...document.querySelector('alice-chat').shadowRoot.querySelectorAll('.chat-bubble')]"
                ".some(b => b.textContent.includes('fake reply'))", timeout=10000)
            await page.wait_for_timeout(400)
            await page.screenshot(path=str(out / "desktop-6-after-rewind-resend.png"))
            check(len(history_ops.read_rows(world.log)) == 3, "desktop: rewind+resend → 3 display rows")
            check(world.count() == n2, f"desktop: resend rebuilt the turn (count {n2} → {world.count()})")
            await ctx.close()
            await browser.close()
        server.should_exit = True
        th.join(timeout=5)
    print(f"\n{len(failures)} failure(s); screenshots in {out}")
    return 1 if failures else 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/rewind-shots")
    args = ap.parse_args()
    return asyncio.run(run(Path(args.out)))


if __name__ == "__main__":
    sys.exit(main())
