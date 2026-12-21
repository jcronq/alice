#!/usr/bin/env python3
"""Playwright pass: live-streamed replies + iPhone send reliability.

Everything is LOCAL and FAKE (no live Alice, no live LLM, no live console):
a fresh alice-console in ``podman-exec`` mode with a fake ``podman`` on
PATH that answers like ``alice-client --json -p -`` — it streams a reply as
growing ``draft`` events (~100 ms apart), then ``reply`` + ``chunk`` +
``done``, exactly the wire the speaking daemon emits.

Per browser (desktop Chromium, WebKit with the iPhone 13 profile):
  1. stream:   the draft bubble grows progressively (≥3 distinct, each a
               prefix of the next), then finalizes in place — one final
               bubble, no draft left, no duplicate after the poll and a
               reload.
  2. drop:     POST /api/chat reaches the server but the response is
               dropped (iOS "Load failed"): no failure shown, the message
               and its reply appear exactly once, one backend send.
  3. no-land:  POST aborted before reaching the server: "Not sent" +
               Retry; Retry delivers exactly once.
  4. long:     a turn far past the old 180 s limit (browser clock runs
               30x, so ~13 s real = ~6 min on the page; pass
               ``--long-scale`` to stretch it). The fake runs the REAL
               daemon pieces — pi's ``PiEventTranslator`` feeding
               ``DraftStreamer`` — over fake pi events: reasoning deltas
               (secret text), then slow ``send_message`` argument deltas.
               Checks: "thinking…" + elapsed time ≥ 3 min shown, no
               reasoning text in the page, the reply bubble grows, a
               dropped stream (offline blip) and a page reload mid-turn
               lose nothing, and the late reply lands exactly once.
  5. lost:     alice-client dies mid-reply (no ``done``): the streamed text
               stays (stored as a partial row) and "connection to Alice
               lost" is shown — never a wipe.
  6. async:    (Dec 18 "she looks dead" fix) the REAL ``PiKernel`` drives a
               fake ``pi`` binary through a long manga-ui tool call that
               reports MCP progress; the REAL ``TurnLifecycleHandler``
               turns it into the wire. Checks: the working bar shows
               "waiting on ComfyUI · position N"; a follow-up sent mid-turn
               renders as Jason's own bubble marked "Queued" at once, and
               turns normal once steered in; a second turn whose tool hangs is stopped by the
               inactivity watchdog, fake pi is killed, and the stall notice
               lands as Alice's reply.

  python3 scripts/verify_chat_stream.py --out /tmp/chat-stream-shots [--browsers chromium,webkit]

Exit 0 = all checks passed.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
import textwrap
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_local_backends import PASSWORD, free_port, start_console  # noqa: E402

FINAL = (
    "Here is a **streamed** reply: the quick brown fox jumps over the lazy dog, "
    "then naps in the sun while the cursor keeps blinking along."
)

LONG_FINAL = (
    "Long-turn reply, written slowly by a local model: first a paragraph about "
    "the plan, then the details, then a closing line so the bubble keeps growing "
    "well past the old three-minute cut-off."
)
SECRET = "SECRET-REASONING-do-not-leak"

FAKE_PODMAN = textwrap.dedent('''\
    #!/usr/bin/env python3
    import asyncio, json, os, sys, time

    def long_turn(tid, out):
        """Drive the REAL daemon pieces (pi translator -> DraftStreamer)
        with fake pi events, printing the CLI wire they produce."""
        import importlib.util
        src = os.path.join(os.environ["ALICE_REPO"], "src")
        sys.path.insert(0, src)
        # pipeline/ as a bare package: the alice_speaking package __init__
        # pulls in the whole daemon (SDKs) — not needed to run the
        # streamer (drafts.py's relative ``.trace_redact`` import resolves).
        import types
        pkg = types.ModuleType("alice_pipeline")
        pkg.__path__ = [os.path.join(src, "alice_speaking", "pipeline")]
        sys.modules["alice_pipeline"] = pkg
        drafts = importlib.import_module("alice_pipeline.drafts")
        DraftStreamer = drafts.DraftStreamer
        from kernels.pi.translator import PiEventTranslator
        scale = float(os.environ.get("FAKE_LONG_SCALE", "1"))
        secret, final = os.environ["FAKE_SECRET"], os.environ["FAKE_LONG_FINAL"]

        async def push(_ch, ev):
            out(ev)

        async def run():
            st = DraftStreamer(push=push, channel=None, turn_id=tid)
            tr = PiEventTranslator(lambda *a, **k: None, stream_partial=True)
            async def pi(ame):
                await tr.handle({"type": "message_update", "assistantMessageEvent": ame}, [st])
            out({"type": "ack"})
            out({"type": "turn_start", "turn_id": tid})
            await tr.handle({"type": "message_start", "message": {"role": "assistant"}}, [st])
            await pi({"type": "thinking_start", "contentIndex": 0})
            for i in range(8):  # ~4 s of reasoning
                await pi({"type": "thinking_delta", "contentIndex": 0, "delta": secret + str(i)})
                time.sleep(0.5 * scale)
            await pi({"type": "thinking_end", "contentIndex": 0, "content": secret})
            # The daemon's lifecycle handler also puts thinking text on the
            # CLI wire; the console must never relay it.
            out({"type": "thinking_start"})
            out({"type": "thinking_chunk", "text": secret})
            partial = {"content": [{"type": "thinking"}, {"type": "toolCall", "name": "mcp__alice__send_message"}]}
            await pi({"type": "toolcall_start", "contentIndex": 1, "partial": partial})
            args = json.dumps({"recipient": "self", "message": final})
            pieces = [args[i:i + 6] for i in range(0, len(args), 6)]
            for piece in pieces:  # ~9 s of slow argument deltas
                await pi({"type": "toolcall_delta", "contentIndex": 1, "delta": piece})
                time.sleep(9.0 * scale / len(pieces))
            await pi({"type": "toolcall_end", "contentIndex": 1})
            await st.on_tool_use("mcp__alice__send_message", {"recipient": "self", "message": final}, "c1")
            await st.finalize(final)  # what the daemon's _send_message does
            out({"type": "chunk", "text": final})
            await st.close()
            out({"type": "turn_end"})
            out({"type": "done"})

        asyncio.run(run())

    def pi_turn(tid, out, mode, reply):
        """REAL PiKernel + TurnLifecycleHandler over a fake pi binary."""
        import importlib.util
        src = os.path.join(os.environ["ALICE_REPO"], "src")
        sys.path.insert(0, src)
        from core.events import CapturingEmitter
        from core.kernel import KernelSpec
        from kernels.pi import kernel as pk
        from alice_speaking.pipeline.handlers import TurnLifecycleHandler
        from alice_speaking.turn_runner import TURN_STALLED_NOTICE
        pk.ensure_pi_models_json = lambda emit=None: None
        pk.PiKernel._discover_mcp_tools = lambda self: []
        os.environ["ALICE_PI_BIN"] = os.environ["FAKE_PI_BIN"]
        os.environ["FAKE_PI_MODE"] = mode
        os.environ.setdefault("ALICE_PI_SESSION_DIR", os.path.join(os.environ["FAKE_PI_DIR"], "sessions"))

        class T:
            class caps:
                lifecycle_events = True
            async def push_lifecycle_event(self, _ch, ev):
                out(ev)

        async def run():
            out({"type": "ack"})
            out({"type": "turn_start", "turn_id": tid})
            h = TurnLifecycleHandler(transport_for=lambda _n: T(), get_channel=lambda: object())
            res = await pk.PiKernel(CapturingEmitter()).run(
                "turn content stays on stdin",
                KernelSpec(model="fake/m", stall_seconds=2, tool_stall_seconds=3, max_seconds=60,
                           closeout_on_timeout=False),
                handlers=[h])
            text = reply
            if res.error == "stalled":  # what TurnRunner._notify_turn_aborted sends
                text = TURN_STALLED_NOTICE.format(detail="no progress for over 2 seconds")
            out({"type": "reply", "turn_id": tid, "reply_index": 0, "text": text})
            out({"type": "chunk", "text": text})
            out({"type": "turn_end"})
            out({"type": "done"})

        asyncio.run(run())

    argv = sys.argv[1:]
    if not os.environ.get("FAKE_REEXEC"):
        with open(os.environ["FAKE_PODMAN_LOG"], "a") as fh:
            fh.write(json.dumps(argv) + "\\n")
    # `-p -`: prompt on stdin, EOF-terminated (a re-exec gets it via env).
    prompt = os.environ["FAKE_PROMPT"] if os.environ.get("FAKE_REEXEC") else sys.stdin.read()
    final = os.environ["FAKE_FINAL"]
    tid = "t" + str(int(time.time() * 1000))
    def out(ev):
        sys.stdout.write(json.dumps(ev) + "\\n"); sys.stdout.flush()
    if "long turn" in prompt:
        py = os.environ.get("FAKE_DAEMON_PY")
        if py and os.path.realpath(sys.executable) != os.path.realpath(py):
            # The daemon pieces need the daemon's deps (core.kernel imports
            # the Claude SDK); re-run this fake under an interpreter that has them.
            os.environ["FAKE_REEXEC"] = "1"
            os.environ["FAKE_PROMPT"] = prompt
            os.execv(py, [py, __file__, *argv])
        long_turn(tid, out); sys.exit(0)
    if "queue an edit" in prompt or "stall please" in prompt:
        py = os.environ.get("FAKE_DAEMON_PY")
        if py and os.path.realpath(sys.executable) != os.path.realpath(py):
            os.environ["FAKE_REEXEC"] = "1"
            os.environ["FAKE_PROMPT"] = prompt
            os.execv(py, [py, __file__, *argv])
        if "queue an edit" in prompt:
            pi_turn(tid, out, "progress", "It's queued on ComfyUI — I'll show you the edit when it's done.")
        else:
            pi_turn(tid, out, "hang", "")
        sys.exit(0)
    if "are you there" in prompt:
        # Daemon diverts a same-conversation follow-up into the running
        # turn: "queued" now, "steered" + "done" once pi delivers it.
        out({"type": "ack"})
        out({"type": "queued"})
        time.sleep(1.0)
        out({"type": "steered"})
        out({"type": "done"})
        sys.exit(0)
    if "lose connection" in prompt:
        out({"type": "ack"})
        out({"type": "turn_start", "turn_id": tid})
        for cut in (12, 30, 55):
            out({"type": "draft", "turn_id": tid, "reply_index": 0, "text": final[:cut], "source": "send_message"})
            time.sleep(0.2)
        sys.stderr.write("Error: OCI runtime error: container exited\\n")
        sys.exit(137)  # podman exec dies: no "done"
    out({"type": "ack"})
    out({"type": "turn_start", "turn_id": tid})
    out({"type": "tool_call_start", "tool_use_id": "x", "name": "Read", "input": {"file_path": "/secret"}})
    time.sleep(0.3)
    out({"type": "tool_call_end", "tool_use_id": "x", "is_error": False})
    steps = 24
    for i in range(1, steps + 1):
        cut = max(1, len(final) * i // steps)
        out({"type": "draft", "turn_id": tid, "reply_index": 0, "text": final[:cut], "source": "send_message"})
        time.sleep(0.12)
    out({"type": "reply", "turn_id": tid, "reply_index": 0, "text": final})
    out({"type": "chunk", "text": final})
    out({"type": "turn_end"})
    out({"type": "done"})
''')


FAKE_PI = textwrap.dedent('''\
    import json, os, sys, time
    sys.stdin.buffer.read()
    d = os.environ["FAKE_PI_DIR"]
    mode = os.environ.get("FAKE_PI_MODE", "progress")
    with open(os.path.join(d, mode + ".pid"), "w") as fh:
        fh.write(str(os.getpid()))
    with open(os.path.join(d, mode + ".cmdline"), "wb") as fh:
        fh.write(open("/proc/self/cmdline", "rb").read())
    def emit(ev):
        print(json.dumps(ev), flush=True)
    emit({"type": "session", "version": 3, "id": "s-" + mode, "cwd": "/tmp"})
    emit({"type": "agent_start"})
    name = "mcp__manga__manga_instruction_edit"
    emit({"type": "tool_execution_start", "toolCallId": "tc", "toolName": name, "args": {}})
    if mode == "hang":
        time.sleep(300)
    for pos in (7, 6, 5, 4, 3):
        emit({"type": "tool_execution_update", "toolCallId": "tc", "toolName": name, "args": {},
              "partialResult": {"content": [], "details": {"alice_progress": {
                  "message": "waiting on ComfyUI \u00b7 position %d" % pos}}}})
        time.sleep(1.2)
    emit({"type": "tool_execution_end", "toolCallId": "tc", "toolName": name,
          "result": {"content": []}, "isError": False})
    emit({"type": "agent_end", "messages": []})
''')


def chat(page):
    return page.locator("alice-chat")


async def login(page, base: str) -> None:
    await page.goto(f"{base}/login")
    await page.fill("#username", "jason")
    await page.fill("#password", PASSWORD)
    await page.click('.login-form button[type="submit"]')
    await page.wait_for_selector("#profileBtn", timeout=15000)
    await chat(page).locator("textarea").wait_for(timeout=10000)


async def send(page, text: str) -> None:
    await chat(page).locator("textarea").fill(text)
    await chat(page).locator('form.chat-composer button[type="submit"]').click()


async def final_count(page) -> int:
    return await chat(page).locator(".chat-bubble.alice:not(.draft)", has_text="streamed").count()


async def run_browser(kind: str, base: str, out: Path, sends) -> list[str]:
    from playwright.async_api import async_playwright

    fails: list[str] = []
    tag = kind
    async with async_playwright() as p:
        if kind == "webkit":
            browser = await p.webkit.launch()
            ctx = await browser.new_context(**p.devices["iPhone 13"])
        else:
            browser = await p.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
            ctx = await browser.new_context(viewport={"width": 1280, "height": 900})
        page = await ctx.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        await login(page, base)

        # ── 1. progressive stream ─────────────────────────────────────
        n0 = sends()
        await send(page, f"stream please ({tag})")
        samples: list[str] = []
        draft = chat(page).locator(".chat-bubble.draft .body")
        try:
            await draft.first.wait_for(timeout=10000)
        except Exception:
            fails.append(f"{tag}: no draft bubble appeared")
        for _ in range(80):
            if await draft.count():
                try:
                    t = (await draft.first.inner_text(timeout=500)).replace("▍", "").strip()
                except Exception:
                    t = ""
                if t and (not samples or samples[-1] != t):
                    samples.append(t)
                    if len(samples) == 5:
                        await page.screenshot(path=str(out / f"{tag}-1-streaming.png"))
            elif samples:
                break
            await page.wait_for_timeout(60)
        if len(samples) < 3:
            fails.append(f"{tag}: draft did not grow progressively ({len(samples)} samples)")
        if any(not b.startswith(a[: max(0, len(a) - 1)]) for a, b in zip(samples, samples[1:])):
            fails.append(f"{tag}: draft samples not monotonic: {samples[:4]}")
        if samples and any(len(b) < len(a) for a, b in zip(samples, samples[1:])):
            fails.append(f"{tag}: draft shrank")
        print(f"{tag}: {len(samples)} distinct draft samples, lengths {[len(x) for x in samples]}")
        try:
            await chat(page).locator(".chat-bubble.alice:not(.draft)", has_text="streamed").first.wait_for(timeout=10000)
        except Exception:
            fails.append(f"{tag}: final bubble never rendered")
        await page.wait_for_timeout(3500)  # SSE + 3 s poll reconcile
        if (n := await final_count(page)) != 1:
            fails.append(f"{tag}: {n} final bubbles (want 1)")
        if (n := await chat(page).locator(".chat-bubble.draft").count()) != 0:
            fails.append(f"{tag}: {n} draft bubbles left after finalize")
        final_txt = await chat(page).locator(".chat-bubble.alice:not(.draft) .body", has_text="streamed").first.inner_text()
        if "quick brown fox" not in final_txt or "▍" in final_txt:
            fails.append(f"{tag}: final text wrong: {final_txt[:80]!r}")
        if sends() - n0 != 1:
            fails.append(f"{tag}: backend got {sends() - n0} sends for one message")
        await page.screenshot(path=str(out / f"{tag}-2-final.png"))
        await page.reload()
        await page.wait_for_selector("#profileBtn", timeout=15000)
        await page.wait_for_timeout(2500)
        if (n := await final_count(page)) != 1:
            fails.append(f"{tag}: after reload {n} final bubbles (want 1)")

        # ── 2. response dropped after the server accepted it ──────────
        n0 = sends()
        msg = f"dropped response ({tag})"

        async def land_then_drop(route):
            await route.fetch()  # the server receives + stores it …
            await route.abort("failed")  # … the browser sees "Load failed"

        await page.route("**/api/chat", lambda r: land_then_drop(r) if r.request.method == "POST" else r.continue_())
        await send(page, msg)
        await page.wait_for_timeout(1500)
        await page.unroute("**/api/chat")
        try:
            await chat(page).locator(".chat-bubble.alice:not(.draft)", has_text="streamed").nth(1).wait_for(timeout=15000)
        except Exception:
            fails.append(f"{tag}: reply to dropped-response send never rendered")
        await page.wait_for_timeout(3500)
        body = await chat(page).locator(".chat-log").inner_text()
        if "send failed" in body or "Not sent" in body:
            fails.append(f"{tag}: false send failure shown after dropped response")
        if (n := await chat(page).locator(".chat-bubble.jason", has_text=msg).count()) != 1:
            fails.append(f"{tag}: dropped-response user bubble x{n} (want 1)")
        if (n := await final_count(page)) != 2:
            fails.append(f"{tag}: {n} final replies after drop test (want 2)")
        if sends() - n0 != 1:
            fails.append(f"{tag}: dropped-response test made {sends() - n0} backend sends (want 1)")
        await page.screenshot(path=str(out / f"{tag}-3-dropped-response.png"))

        # ── 3. request never landed → Not sent + Retry ────────────────
        n0 = sends()
        msg = f"never landed ({tag})"
        await page.route("**/api/chat", lambda r: r.abort("failed") if r.request.method == "POST" else r.continue_())
        await send(page, msg)
        failed = chat(page).locator(".chat-bubble.jason.failed", has_text=msg)
        try:
            await failed.locator(".send-failed button").wait_for(timeout=15000)
        except Exception:
            fails.append(f"{tag}: no 'Not sent · Retry' for a send that never landed")
        await page.screenshot(path=str(out / f"{tag}-4-not-sent.png"))
        await page.unroute("**/api/chat")
        if await failed.count():
            await failed.locator(".send-failed button").click()
            try:
                await chat(page).locator(".chat-bubble.alice:not(.draft)", has_text="streamed").nth(2).wait_for(timeout=15000)
            except Exception:
                fails.append(f"{tag}: retry reply never rendered")
            await page.wait_for_timeout(3500)
            if (n := await chat(page).locator(".chat-bubble.jason", has_text=msg).count()) != 1:
                fails.append(f"{tag}: retried user bubble x{n} (want 1)")
            if await chat(page).locator(".chat-bubble.failed").count():
                fails.append(f"{tag}: failed marker left after successful retry")
            if sends() - n0 != 1:
                fails.append(f"{tag}: retry made {sends() - n0} backend sends (want 1)")
        await page.screenshot(path=str(out / f"{tag}-5-retried.png"), full_page=True)
        if errors:
            fails.append(f"{tag}: page errors {errors[:3]}")
        await page.close()

        fails += await long_turn_checks(kind, browser, p, base, out, sends)
        fails += await async_turn_checks(kind, browser, p, base, out)
        await browser.close()
    return fails


async def scroll_log_to_end(page) -> None:
    await chat(page).evaluate(
        "el => { const l = el.shadowRoot.querySelector('.chat-log'); l.scrollTop = l.scrollHeight; }")
    await page.wait_for_timeout(300)


# Page clock at 30x: the old component gave up after 180 s of *page* time.
FAST_CLOCK = """
(() => {
  const realNow = Date.now.bind(Date), t0 = realNow();
  Date.now = () => t0 + (realNow() - t0) * 30;
})();
"""


async def long_turn_checks(kind, browser, p, base, out: Path, sends) -> list[str]:
    fails: list[str] = []
    tag = kind + "-long"
    if kind == "webkit":
        ctx = await browser.new_context(**p.devices["iPhone 13"])
    else:
        ctx = await browser.new_context(viewport={"width": 1280, "height": 900})
    await ctx.add_init_script(FAST_CLOCK)
    page = await ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    await login(page, base)
    c = chat(page)
    label = c.locator(".working-label")
    draft = c.locator(".chat-bubble.draft .body")
    final_sel = c.locator(".chat-bubble.alice:not(.draft)", has_text="Long-turn reply")

    # ── 4. long turn ──────────────────────────────────────────────────
    n0 = sends()
    await send(page, f"long turn please ({tag})")
    saw_thinking = False
    for _ in range(60):
        t = await label.inner_text() if await label.is_visible() else ""
        if "thinking" in t:
            saw_thinking = True
            await page.screenshot(path=str(out / f"{tag}-1-thinking.png"))
            break
        await page.wait_for_timeout(100)
    if not saw_thinking:
        fails.append(f"{tag}: never showed 'thinking…' during reasoning")

    samples: list[str] = []
    blipped = reloaded = False
    max_minutes = 0
    for _ in range(400):  # ≤ ~40 s real
        if await final_sel.count():
            break
        if await label.is_visible():
            lt = await label.inner_text()
            import re as _re
            m = _re.search(r"(\d+)m ", lt)
            if m:
                max_minutes = max(max_minutes, int(m.group(1)))
        if await draft.count():
            try:
                t = (await draft.first.inner_text(timeout=500)).replace("▍", "").strip()
            except Exception:
                t = ""
            if t and (not samples or samples[-1] != t):
                if samples and len(t) < len(samples[-1]):
                    fails.append(f"{tag}: draft shrank {len(samples[-1])}→{len(t)}")
                samples.append(t)
            if len(samples) == 4 and not blipped:
                # Drop the live stream for ~2.5 s (Wi-Fi blip): nothing may vanish.
                blipped = True
                before = samples[-1]
                await ctx.set_offline(True)
                await page.wait_for_timeout(2500)
                still = (await draft.first.inner_text()).replace("▍", "").strip() if await draft.count() else ""
                if not still.startswith(before[:-1]):
                    fails.append(f"{tag}: draft lost during dropped stream ({still[:30]!r})")
                await page.screenshot(path=str(out / f"{tag}-2-offline.png"))
                await ctx.set_offline(False)
            elif len(samples) >= 7 and blipped and not reloaded:
                reloaded = True
                await page.reload()
                await c.locator("textarea").wait_for(timeout=10000)
                try:
                    await draft.first.wait_for(timeout=8000)
                except Exception:
                    if not await final_sel.count():
                        fails.append(f"{tag}: draft not restored after reload mid-turn")
                if not await label.is_visible() and not await final_sel.count():
                    fails.append(f"{tag}: working bar gone after reload mid-turn")
                await scroll_log_to_end(page)
                await page.screenshot(path=str(out / f"{tag}-3-after-reload.png"))
        await page.wait_for_timeout(100)
    print(f"{tag}: {len(samples)} draft samples, max elapsed shown {max_minutes}m, blip={blipped} reload={reloaded}")
    if len(samples) < 6:
        fails.append(f"{tag}: reply did not stream progressively ({len(samples)} samples)")
    if not (blipped and reloaded):
        fails.append(f"{tag}: blip/reload steps did not run (blip={blipped} reload={reloaded})")
    if max_minutes < 3:
        fails.append(f"{tag}: elapsed never passed the old 3-minute limit on the page clock ({max_minutes}m)")
    try:
        await final_sel.first.wait_for(timeout=30000)
    except Exception:
        fails.append(f"{tag}: late reply never landed")
    await page.wait_for_timeout(3500)
    if (n := await final_sel.count()) != 1:
        fails.append(f"{tag}: {n} final long-turn bubbles (want 1)")
    if (n := await c.locator(".chat-bubble.draft").count()) != 0:
        fails.append(f"{tag}: {n} draft bubbles left after the reply landed")
    if await label.is_visible():
        fails.append(f"{tag}: working bar still up after the turn ended")
    body = await c.locator(".chat-log").inner_text()
    for bad in ("timed out", "connection to Alice lost", "alice error"):
        if bad in body:
            fails.append(f"{tag}: unexpected {bad!r} in chat")
    html = await page.content() + await c.evaluate("el => el.shadowRoot.innerHTML")
    if SECRET in html:
        fails.append(f"{tag}: reasoning text reached the browser")
    if sends() - n0 != 1:
        fails.append(f"{tag}: {sends() - n0} backend sends for one message")
    await page.screenshot(path=str(out / f"{tag}-4-landed.png"))

    # ── 5. connection to Alice lost mid-reply ─────────────────────────
    await send(page, f"lose connection ({tag})")
    lost_sel = c.locator(".chat-bubble.alice.error", has_text="connection to Alice lost")
    try:
        await lost_sel.first.wait_for(timeout=15000)
    except Exception:
        fails.append(f"{tag}: no 'connection to Alice lost' notice")
    partial = c.locator(".chat-bubble.alice.partial")
    if not await partial.count():
        fails.append(f"{tag}: partial reply not kept after lost connection")
    else:
        pt = await partial.last.inner_text()
        if "Here is a" not in pt:
            fails.append(f"{tag}: partial text wrong {pt[:40]!r}")
    if await c.locator(".chat-bubble.draft").count():
        fails.append(f"{tag}: draft left after lost connection (want stored partial)")
    if await label.is_visible():
        fails.append(f"{tag}: working bar stuck after lost connection")
    await scroll_log_to_end(page)
    await page.screenshot(path=str(out / f"{tag}-5-lost.png"))
    await page.reload()
    await c.locator("textarea").wait_for(timeout=10000)
    await page.wait_for_timeout(2000)
    if not await c.locator(".chat-bubble.alice.partial").count():
        fails.append(f"{tag}: partial reply gone after reload")
    if errors:
        fails.append(f"{tag}: page errors {errors[:3]}")
    await ctx.close()
    return fails


async def async_turn_checks(kind, browser, p, base, out: Path) -> list[str]:
    import os
    import re as _re

    fails: list[str] = []
    tag = kind + "-async"
    pidir = Path(os.environ["FAKE_PI_DIR"])
    if kind == "webkit":
        ctx = await browser.new_context(**p.devices["iPhone 13"])
    else:
        ctx = await browser.new_context(viewport={"width": 1280, "height": 900})
    page = await ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    await login(page, base)
    c = chat(page)
    label = c.locator(".working-label")

    # ── 6a. long tool with progress + a follow-up mid-turn ───────────
    await send(page, f"queue an edit ({tag})")
    positions: set[str] = set()
    sent_follow_up = False
    for _ in range(150):
        if await label.is_visible():
            lt = await label.inner_text()
            m = _re.search(r"waiting on ComfyUI · position (\d)", lt)
            if m:
                positions.add(m.group(1))
                if not sent_follow_up:
                    await page.screenshot(path=str(out / f"{tag}-1-waiting.png"))
                    sent_follow_up = True
                    await send(page, f"are you there ({tag})")
        if await c.locator(".chat-bubble.alice:not(.draft)", has_text="queued on ComfyUI").count():
            break
        await page.wait_for_timeout(100)
    print(f"{tag}: working bar showed positions {sorted(positions)}")
    if len(positions) < 2:
        fails.append(f"{tag}: working bar never showed changing ComfyUI queue positions ({positions})")
    # Jason's own bubble goes "Queued" (no separate Alice notice bubble).
    queued = c.locator(".chat-bubble.jason.queued", has_text="are you there")
    try:
        await queued.first.wait_for(timeout=5000)
    except Exception:
        fails.append(f"{tag}: follow-up sent mid-turn didn't render as a queued bubble")
    await scroll_log_to_end(page)
    await page.screenshot(path=str(out / f"{tag}-2-queued.png"))
    try:
        await c.locator(".chat-bubble.alice:not(.draft)", has_text="queued on ComfyUI").first.wait_for(timeout=20000)
    except Exception:
        fails.append(f"{tag}: the 'it's queued' reply never landed")
    await page.wait_for_timeout(2000)
    if await queued.count():
        fails.append(f"{tag}: follow-up still shows queued after it was steered in")
    if (n := await c.locator(".chat-bubble.jason", has_text="are you there").count()) != 1:
        fails.append(f"{tag}: {n} follow-up bubbles (want 1)")
    if await c.locator(".chat-bubble.alice", has_text="Delivered").count():
        fails.append(f"{tag}: a 'Delivered' notice bubble rendered")

    # ── 6b. hanging tool → watchdog stop + notice ─────────────────────
    await send(page, f"stall please ({tag})")
    notice = c.locator(".chat-bubble.alice:not(.draft)", has_text="stopped that turn")
    try:
        await notice.first.wait_for(timeout=30000)
    except Exception:
        fails.append(f"{tag}: no stall notice after a hanging tool")
    await page.wait_for_timeout(1500)
    if await label.is_visible():
        fails.append(f"{tag}: working bar still up after the watchdog stopped the turn")
    pid_file = pidir / "hang.pid"
    if pid_file.exists():
        pid = int(pid_file.read_text())
        alive = Path(f"/proc/{pid}").exists() and Path(f"/proc/{pid}/stat").read_text().split()[2] != "Z"
        if alive:
            fails.append(f"{tag}: fake pi {pid} still alive after the stall")
        cmd = (pidir / "hang.cmdline").read_bytes()
        if b"turn content" in cmd:
            fails.append(f"{tag}: turn content in pi argv")
        pid_file.unlink()
    else:
        fails.append(f"{tag}: fake pi never ran for the stall turn")
    await scroll_log_to_end(page)
    await page.screenshot(path=str(out / f"{tag}-3-stalled.png"))
    if errors:
        fails.append(f"{tag}: page errors {errors[:3]}")
    await ctx.close()
    return fails


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/chat-stream-shots")
    ap.add_argument("--browsers", default="chromium,webkit")
    ap.add_argument("--long-scale", default="1", help="stretch the long fake turn (1 ≈ 13 s real)")
    ap.add_argument("--daemon-python", default="",
                    help="python with the daemon's deps for the long-turn fake (default: python3 on PATH)")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    fails: list[str] = []
    with tempfile.TemporaryDirectory() as td:
        bindir = Path(td) / "bin"
        bindir.mkdir()
        (bindir / "podman").write_text(FAKE_PODMAN)
        (bindir / "podman").chmod(0o755)
        import os

        pidir = Path(td) / "fake-pi"
        pidir.mkdir()
        (pidir / "pi").write_text(f"#!{sys.executable}\n" + FAKE_PI)
        (pidir / "pi").chmod(0o755)
        os.environ["FAKE_PI_BIN"] = str(pidir / "pi")
        os.environ["FAKE_PI_DIR"] = str(pidir)

        os.environ["FAKE_FINAL"] = FINAL
        os.environ["FAKE_LONG_FINAL"] = LONG_FINAL
        os.environ["FAKE_SECRET"] = SECRET
        os.environ["FAKE_LONG_SCALE"] = args.long_scale
        if args.daemon_python:
            os.environ["FAKE_DAEMON_PY"] = args.daemon_python
        for kind in args.browsers.split(","):
            root = Path(td) / kind
            root.mkdir()
            ports = {"status": free_port(), "llama": free_port()}
            proc, base = start_console(root, "podman-exec", ports, bindir)
            log = root / "podman.log"
            sends = lambda log=log: len(log.read_text().splitlines()) if log.exists() else 0  # noqa: E731
            try:
                fails += asyncio.run(run_browser(kind, base, out, sends))
            finally:
                proc.terminate()
                proc.wait(timeout=10)
            console_log = (root / "console.log").read_text()
            for needle in ("/secret", "Traceback", SECRET):
                if needle in console_log:
                    fails.append(f"{kind}: console log contains {needle!r}")
    for f in fails:
        print("FAIL", f)
    print("OK" if not fails else f"{len(fails)} failure(s)", "— screenshots in", out)
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
