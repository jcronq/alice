#!/usr/bin/env python3
"""Playwright pass: the thinking + tool-call trace block in Chat.

Everything is LOCAL and FAKE (no live Alice, no live LLM, no live console):
a fresh alice-console in ``podman-exec`` mode with a fake ``podman`` on
PATH that answers like ``alice-client --json -p -``. The fake runs the
REAL daemon pieces — pi's ``PiEventTranslator`` (``stream_thinking``)
feeding ``DraftStreamer(trace=…)`` — over fake pi events: a reasoning
block, a ``bash`` tool call whose command carries a bearer token and an
API key, a ``read`` whose result is huge, a second reasoning block, then
a slow ``send_message`` reply. ``trace`` is honoured exactly like the
daemon does: only when the console passed ``-e ALICE_CLI_TRACE=1``.

Two consoles per browser (desktop Chromium 1280x900, WebKit iPhone 13):

  on  (``ALICE_CONSOLE_CHAT_TRACE=1``):
    1. live:     the block appears above the streaming reply, collapsed,
                 with a spinner and "Thinking… · N steps · Ns"; the
                 step count grows; it is not a chat bubble.
    2. reload:   reload mid-turn → the block is back (snapshot).
    3. expand:   thinking text, tool names, inputs and a truncated result
                 show; the secrets are NOT anywhere in the page.
    4. done:     summary "Thinking · 5 steps · Ns" (no spinner), the reply
                 lands once below it.
    5. persist:  reload → block still there and still expanded; collapse,
                 reload → collapsed.
  off (default):
    6. no block, no reasoning text in the page, reply still lands.

Full-page screenshots (collapsed + expanded, both viewports) go to --out.

  python3 scripts/verify_chat_trace.py --out /tmp/chat-trace-shots [--browsers chromium,webkit]

Exit 0 = all checks passed.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
import tempfile
import textwrap
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_local_backends import PASSWORD, free_port, start_console  # noqa: E402

REPLY = "All set — the config looks right and the service is healthy."
THINK_1 = "The user wants me to check the service. Let me look at its status first, then read the config."
THINK_2 = "Status is fine and the config matches. I'll tell him it's healthy."
BEARER = "abcDEF1234567890xyzSECRET"
APIKEY = "sk-ant-api03-TopSecretKeyValue1234"

FAKE_PODMAN = textwrap.dedent('''\
    #!/usr/bin/env python3
    import asyncio, importlib, json, os, sys, time, types

    argv = sys.argv[1:]
    with open(os.environ["FAKE_PODMAN_LOG"], "a") as fh:
        fh.write(json.dumps(argv) + "\\n")
    sys.stdin.read()
    trace = "ALICE_CLI_TRACE=1" in argv  # the daemon honours the opt-in only
    src = os.path.join(os.environ["ALICE_REPO"], "src")
    sys.path.insert(0, src)
    pkg = types.ModuleType("alice_pipeline")
    pkg.__path__ = [os.path.join(src, "alice_speaking", "pipeline")]
    sys.modules["alice_pipeline"] = pkg
    drafts = importlib.import_module("alice_pipeline.drafts")
    from kernels.pi.translator import PiEventTranslator
    scale = float(os.environ.get("FAKE_SCALE", "1"))
    E = os.environ

    def out(ev):
        sys.stdout.write(json.dumps(ev) + "\\n"); sys.stdout.flush()

    async def push(_ch, ev):
        out(ev)

    async def run():
        tid = "tr" + str(int(time.time() * 1000))
        st = drafts.DraftStreamer(push=push, channel=None, turn_id=tid, trace=trace)
        tr = PiEventTranslator(lambda *a, **k: None, stream_partial=True, stream_thinking=trace)
        async def ame(e):
            await tr.handle({"type": "message_update", "assistantMessageEvent": e}, [st])
        async def think(idx, text):
            await ame({"type": "thinking_start", "contentIndex": idx})
            words = text.split(" ")
            for i in range(len(words)):
                await ame({"type": "thinking_delta", "contentIndex": idx, "delta": words[i] + " "})
                time.sleep(0.12 * scale)
            await ame({"type": "thinking_end", "contentIndex": idx, "content": text})
            # The lifecycle handler's own thinking_chunk: never relayed.
            out({"type": "thinking_chunk", "text": text})
        async def tool(cid, name, args, result, secs):
            await tr.handle({"type": "tool_execution_start", "toolName": name, "toolCallId": cid, "args": args}, [st])
            time.sleep(secs * scale)
            await tr.handle({"type": "tool_execution_end", "toolCallId": cid, "isError": False,
                             "result": {"content": [{"type": "text", "text": result}], "details": {}}}, [st])
        out({"type": "ack"})
        out({"type": "turn_start", "turn_id": tid})
        await tr.handle({"type": "message_start", "message": {"role": "assistant"}}, [st])
        await think(0, E["FAKE_THINK_1"])
        await tool("c1", "bash", {"command": "curl -s -H 'Authorization: Bearer " + E["FAKE_BEARER"]
                                  + "' http://127.0.0.1:9/health && ANTHROPIC_API_KEY=" + E["FAKE_APIKEY"] + " check"},
                   '{"status": "ok", "uptime_s": 86400}', 1.5)
        await tool("c2", "read", {"path": "/home/alice/alice-mind/config/model.yml"},
                   "\\n".join("line %d: speaking.model = qwen" % i for i in range(400)), 1.0)
        await tr.handle({"type": "message_start", "message": {"role": "assistant"}}, [st])
        await think(0, E["FAKE_THINK_2"])
        partial = {"content": [{"type": "thinking"}, {"type": "toolCall", "name": "mcp__alice__send_message"}]}
        await ame({"type": "toolcall_start", "contentIndex": 1, "partial": partial})
        args = json.dumps({"recipient": "self", "message": E["FAKE_REPLY"]})
        for i in range(0, len(args), 5):
            await ame({"type": "toolcall_delta", "contentIndex": 1, "delta": args[i:i + 5]})
            time.sleep(0.08 * scale)
        await ame({"type": "toolcall_end", "contentIndex": 1})
        await tr.handle({"type": "tool_execution_start", "toolName": "mcp__alice__send_message",
                         "toolCallId": "c3", "args": {"recipient": "self", "message": E["FAKE_REPLY"]}}, [st])
        await st.finalize(E["FAKE_REPLY"])
        await tr.handle({"type": "tool_execution_end", "toolCallId": "c3", "isError": False,
                         "result": {"content": [{"type": "text", "text": "sent"}]}}, [st])
        out({"type": "chunk", "text": E["FAKE_REPLY"]})
        await st.close()
        out({"type": "turn_end"})
        out({"type": "done"})

    asyncio.run(run())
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


async def page_text(page) -> str:
    """Every text node in the component's shadow DOM + the light DOM."""
    return await page.evaluate(
        """() => { const h = document.querySelector('alice-chat');
                   return document.body.innerText + '\\n' + (h && h.shadowRoot ? h.shadowRoot.textContent : ''); }"""
    )


async def summary(page) -> str:
    return (await chat(page).locator(".trace .trace-sum").first.text_content() or "").strip()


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
        else:
            browser = await p.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
            mk = lambda: browser.new_context(viewport={"width": 1280, "height": 900})  # noqa: E731
        ctx = await mk()
        page = await ctx.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        await login(page, base)
        trace = chat(page).locator(".trace")

        # 1. live
        await send(page, "is the service healthy?")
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
                       return s && /· [3-9] steps/.test(s.textContent); }""", timeout=20000)
        await page.screenshot(path=str(out / f"{kind}-1-live-collapsed.png"), full_page=True)

        # 2. reload mid-turn: the block is restored from the snapshot
        await page.reload()
        await chat(page).locator("textarea").wait_for(timeout=10000)
        await trace.first.wait_for(timeout=10000)
        check(await trace.count() == 1, "block restored after mid-turn reload")

        # 3. expand (live)
        await trace.locator("summary").click()
        await trace.locator(".trace-step").first.wait_for(timeout=5000)
        await page.wait_for_function(
            """() => /check \\[REDACTED\\]|\\[REDACTED\\]/.test(
                 document.querySelector('alice-chat').shadowRoot.querySelector('.trace-steps').textContent)""",
            timeout=15000)

        # 4. done
        await chat(page).locator(".chat-bubble.alice:not(.draft)", has_text="All set").wait_for(timeout=30000)
        await page.wait_for_function(
            """() => { const t = document.querySelector('alice-chat').shadowRoot.querySelector('.trace');
                       return t && !t.classList.contains('live'); }""", timeout=15000)
        s2 = await summary(page)
        check(s2.startswith("Thinking ·") and "5 steps" in s2 and s2.endswith("s"), f"final summary {s2!r}")
        steps_text = await trace.locator(".trace-steps").text_content() or ""
        for needle in ("Let me look at its status", "bash", "read", "Authorization: [REDACTED]",
                       "[truncated", "I'll tell him it's healthy"):
            check(needle in steps_text, f"expanded block shows {needle!r}")
        body = await page_text(page)
        for secret in (BEARER, APIKEY):
            check(secret not in body, f"secret {secret[:8]}… leaked into the page")
        order = await page.evaluate(
            """() => { const r = document.querySelector('alice-chat').shadowRoot;
                       const kids = Array.from(r.querySelector('.chat-log, [part=log], .log').children);
                       const t = kids.findIndex(k => k.classList.contains('trace'));
                       const a = kids.findIndex(k => k.classList.contains('alice') && /All set/.test(k.textContent));
                       return [t, a]; }""")
        check(order[0] != -1 and order[0] < order[1], f"block sits above the reply {order}")
        check(await chat(page).locator(".chat-bubble.alice", has_text="All set").count() == 1, "reply once")
        await page.screenshot(path=str(out / f"{kind}-2-done-expanded.png"), full_page=True)

        # 5. persist: reload keeps it (expanded); collapse → reload → collapsed
        await page.reload()
        await chat(page).locator("textarea").wait_for(timeout=10000)
        await trace.first.wait_for(timeout=10000)
        check(await trace.locator("details").get_attribute("open") is not None, "expansion kept over reload")
        check("5 steps" in await summary(page), "persisted block after reload")
        await trace.locator(".trace-step").first.wait_for(timeout=5000)
        await page.screenshot(path=str(out / f"{kind}-3-reloaded-expanded.png"), full_page=True)
        await trace.locator("summary").click()
        await page.wait_for_function(
            """() => !document.querySelector('alice-chat').shadowRoot.querySelector('.trace details').open""")
        await asyncio.sleep(0.3)  # the toggle event (→ localStorage) is async
        await page.reload()
        await chat(page).locator("textarea").wait_for(timeout=10000)
        await trace.first.wait_for(timeout=10000)
        check(await trace.locator("details").get_attribute("open") is None, "collapse kept over reload")
        await page.screenshot(path=str(out / f"{kind}-4-reloaded-collapsed.png"), full_page=True)
        if errors:
            fails.append(f"{kind}: page errors {errors[:3]}")
        await ctx.close()

        # 6. trace off (default console)
        ctx = await mk()
        page = await ctx.new_page()
        await login(page, base_off)
        await send(page, "is the service healthy?")
        await chat(page).locator(".chat-bubble.alice:not(.draft)", has_text="All set").wait_for(timeout=40000)
        await asyncio.sleep(1.0)
        check(await chat(page).locator(".trace").count() == 0, "no block when trace is off")
        body = await page_text(page)
        for needle in (THINK_1[:30], THINK_2[:30], BEARER, "model.yml"):
            check(needle not in body, f"trace-off page shows {needle[:20]!r}")
        await page.screenshot(path=str(out / f"{kind}-5-trace-off.png"), full_page=True)
        await ctx.close()
        await browser.close()
    return fails


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/chat-trace-shots")
    ap.add_argument("--browsers", default="chromium,webkit")
    ap.add_argument("--scale", default="1", help="stretch the fake turn (1 ≈ 8 s real)")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    fails: list[str] = []
    with tempfile.TemporaryDirectory() as td:
        bindir = Path(td) / "bin"
        bindir.mkdir()
        (bindir / "podman").write_text(f"#!{sys.executable}\n" + FAKE_PODMAN.split("\n", 1)[1])
        (bindir / "podman").chmod(0o755)
        os.environ.update({
            "FAKE_REPLY": REPLY, "FAKE_THINK_1": THINK_1, "FAKE_THINK_2": THINK_2,
            "FAKE_BEARER": BEARER, "FAKE_APIKEY": APIKEY, "FAKE_SCALE": args.scale,
        })
        for kind in args.browsers.split(","):
            procs = []
            try:
                bases = {}
                for flag in ("1", "0"):
                    root = Path(td) / f"{kind}-{flag}"
                    root.mkdir()
                    os.environ["ALICE_CONSOLE_CHAT_TRACE"] = flag
                    ports = {"status": free_port(), "llama": free_port()}
                    proc, base = start_console(root, "podman-exec", ports, bindir)
                    procs.append((proc, root))
                    bases[flag] = base
                fails += asyncio.run(run_browser(kind, bases["1"], bases["0"], out))
            finally:
                for proc, root in procs:
                    proc.terminate()
                    proc.wait(timeout=10)
                    log = (root / "console.log").read_text()
                    for needle in ("Traceback", BEARER, APIKEY):
                        if needle in log:
                            fails.append(f"{kind}: console log contains {needle[:12]!r}")
            os.environ.pop("ALICE_CONSOLE_CHAT_TRACE", None)
    for f in fails:
        print("FAIL", f)
    print("OK" if not fails else f"{len(fails)} failure(s)", "— screenshots in", out)
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
