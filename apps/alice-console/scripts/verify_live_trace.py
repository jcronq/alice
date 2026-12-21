#!/usr/bin/env python3
"""Playwright pass: the live thinking / tool-call block during a LONG turn.

Regression for "Alice is thinking but I don't see any thinking
components": past 200 steps the trace stopped growing (daemon + console
kept the FIRST 200 steps and dropped the rest), and the live block sat
above the turn's first reply, screens away from where she was working.

All local and fake (no live Alice): a temp root, a fake ``podman`` that
answers like ``alice-client --json -p -`` with one long turn (260+ trace
steps, a reply mid-turn, then a running thinking + tool step), and this
tree's console in podman-exec mode with ALICE_CONSOLE_CHAT_TRACE=1.

Checks, live mid-turn and again after a reload mid-turn:
  * the live block sits BELOW the mid-turn reply (not buried above it)
  * opened, it shows the newest steps (``LATEST-THINKING``, ``LATEST-TOOL``)

  python3 scripts/verify_live_trace.py --out /tmp/live-trace-shots

Exit 0 = all checks passed; full-page screenshots land in --out.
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
import verify_local_backends as vlb  # noqa: E402

FAKE_PODMAN = textwrap.dedent('''\
    #!/usr/bin/env python3
    # Fake `podman exec ... alice-client --json -p -`: one long traced turn.
    import json, os, sys, time
    if sys.argv[-2:] == ["-p", "-"]:
        sys.stdin.read()
    with open(os.environ["FAKE_PODMAN_LOG"], "a") as f:
        f.write(json.dumps(sys.argv[1:]) + "\\n")
    if not ("-p" in sys.argv and "--json" in sys.argv):
        sys.exit(0)
    def emit(ev):
        print(json.dumps(ev), flush=True)
    T = "longturn01"
    now = time.time() - 3000
    emit({"type": "ack"})
    emit({"type": "turn_start", "turn_id": T})
    n = 0
    def step(kind, text, state="done", **kw):
        global n, now
        n += 1
        now += 10
        s = {"id": f"s{n}" if kind == "thinking" else f"tc:{n}", "kind": kind, "state": state,
             "started": round(now, 3)}
        if state != "running":
            s["ended"] = round(now + 4, 3)
        if kind == "thinking":
            s["text"] = text
        else:
            s.update(name=kw.get("name", "bash"), input=json.dumps({"command": text}))
            if state != "running":
                s["result"] = "ok"
        emit({"type": "trace", "turn_id": T, "step": s})
    for i in range(120):
        step("thinking", f"early thought {i}")
        step("tool", f"echo early {i}")
    emit({"type": "reply", "turn_id": T, "reply_index": 1,
          "text": "MID-TURN-REPLY: first render done, now doing the face swap."})
    for i in range(20):
        step("thinking", f"later thought {i}")
        step("tool", f"echo later {i}")
    step("thinking", "LATEST-THINKING: naming the file after its origin photo.", state="running")
    step("tool", "LATEST-TOOL: mv render.png reimagined-from-IMG_9925.png", state="running")
    emit({"type": "activity", "turn_id": T, "state": "thinking"})
    release = os.environ["FAKE_PODMAN_LOG"] + ".release"
    for _ in range(900):
        if os.path.exists(release):
            break
        time.sleep(0.1)
    emit({"type": "done"})
    ''')

C = "alice-chat"


async def check(base: str, out: Path) -> list[str]:
    from playwright.async_api import async_playwright

    fails: list[str] = []
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        page = await (await browser.new_context(viewport={"width": 1400, "height": 1000})).new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        await page.goto(f"{base}/login")
        await page.fill("#username", "jason")
        await page.fill("#password", vlb.PASSWORD)
        await page.click('.login-form button[type="submit"]')
        await page.wait_for_selector("#profileBtn", timeout=10000)
        ta = page.locator(C).locator("textarea")
        await ta.wait_for(timeout=10000)
        await ta.fill("re-render IMG_9925 and swap the face")
        await page.locator(C).locator('form.chat-composer button[type="submit"]').click()
        try:
            await page.locator(C).locator(".chat-bubble", has_text="MID-TURN-REPLY").first.wait_for(timeout=15000)
            await page.locator(C).locator(".trace.live").first.wait_for(timeout=10000)
        except Exception:
            fails.append("live: reply or live trace block never rendered")
        await page.wait_for_timeout(1500)

        for phase in ("live", "after-reload"):
            if phase == "after-reload":
                await page.reload()
                await page.wait_for_selector("#profileBtn", timeout=10000)
                try:
                    await page.locator(C).locator(".trace.live").first.wait_for(timeout=10000)
                except Exception:
                    fails.append("after-reload: live trace block missing")
                await page.wait_for_timeout(4000)  # snapshot + history poll settle
            info = await page.locator(C).evaluate("""el => {
                const log = el.shadowRoot.querySelector('.trace').parentElement;
                const kids = Array.from(log.children);
                const tr = kids.findIndex(c => c.classList.contains('trace') && c.classList.contains('live'));
                const rep = kids.findIndex(c => (c.textContent || '').includes('MID-TURN-REPLY')
                                                && !c.classList.contains('trace'));
                return {tr, rep, n: kids.length};
            }""")
            if not (info["tr"] >= 0 and info["rep"] >= 0 and info["tr"] > info["rep"]):
                fails.append(f"{phase}: live block not below the mid-turn reply ({info})")
            summ = page.locator(C).locator(".trace.live summary").first
            det_open = await page.locator(C).locator(".trace.live details").first.evaluate("d => d.open")
            if not det_open:
                await summ.click()
            await page.wait_for_timeout(600)
            body = await page.locator(C).locator(".trace.live .trace-steps").first.inner_text()
            for needle in ("LATEST-THINKING", "LATEST-TOOL"):
                if needle not in body:
                    fails.append(f"{phase}: newest step {needle!r} not in the live block")
            # Show the newest steps in the screenshot.
            await page.locator(C).evaluate("""el => {
                const b = el.shadowRoot.querySelector('.trace.live .trace-steps');
                if (b) b.scrollTop = b.scrollHeight;
                const log = el.shadowRoot.querySelector('.trace').parentElement;
                log.scrollTop = log.scrollHeight;
            }""")
            await page.wait_for_timeout(400)
            await page.screenshot(path=str(out / f"live-trace-{phase}.png"), full_page=True)
        if errors:
            fails.append(f"page errors: {errors[:3]}")
        await browser.close()
    return fails


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/live-trace-shots")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    ports = {"status": vlb.free_port(), "llama": vlb.free_port()}
    assert vlb.serve(vlb.fake_llama(), ports["llama"], "127.0.0.2")
    fails: list[str] = []
    with tempfile.TemporaryDirectory() as td:
        bindir = Path(td) / "bin"
        bindir.mkdir()
        (bindir / "podman").write_text(FAKE_PODMAN)
        (bindir / "podman").chmod(0o755)
        root = Path(td) / "podman-exec"
        root.mkdir()
        import os
        os.environ["ALICE_CONSOLE_CHAT_TRACE"] = "1"
        proc, base = vlb.start_console(root, "podman-exec", ports, bindir)
        try:
            fails += asyncio.run(check(base, out))
        finally:
            (root / "podman.log.release").write_text("")
            proc.terminate()
            proc.wait(10)
    for f in fails:
        print("FAIL", f)
    print(f"screenshots: {out}")
    print("OK" if not fails else f"{len(fails)} failure(s)")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
