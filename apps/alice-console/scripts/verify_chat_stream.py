#!/usr/bin/env python3
"""Playwright pass: live-streamed replies + iPhone send reliability.

Everything is LOCAL and FAKE (no live Alice, no live LLM, no live console):
a fresh alice-console in ``podman-exec`` mode with a fake ``podman`` on
PATH that answers like ``alice-client --json -p`` — it streams a reply as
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

FAKE_PODMAN = textwrap.dedent('''\
    #!/usr/bin/env python3
    import json, os, sys, time
    argv = sys.argv[1:]
    with open(os.environ["FAKE_PODMAN_LOG"], "a") as fh:
        fh.write(json.dumps(argv) + "\\n")
    prompt = argv[argv.index("-p") + 1] if "-p" in argv else ""
    final = os.environ["FAKE_FINAL"]
    tid = "t" + str(int(time.time() * 1000))
    def out(ev):
        sys.stdout.write(json.dumps(ev) + "\\n"); sys.stdout.flush()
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


def chat(page):
    return page.locator("alice-chat")


async def login(page, base: str) -> None:
    await page.goto(f"{base}/login")
    await page.fill("#username", "jason")
    await page.fill("#password", PASSWORD)
    await page.click('.login-form button[type="submit"]')
    await page.wait_for_selector(".tabs", timeout=15000)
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
        await page.wait_for_selector(".tabs", timeout=15000)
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
        await browser.close()
    return fails


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/chat-stream-shots")
    ap.add_argument("--browsers", default="chromium,webkit")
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

        os.environ["FAKE_FINAL"] = FINAL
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
            for needle in ("/secret", "Traceback"):
                if needle in console_log:
                    fails.append(f"{kind}: console log contains {needle!r}")
    for f in fails:
        print("FAIL", f)
    print("OK" if not fails else f"{len(fails)} failure(s)", "— screenshots in", out)
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
