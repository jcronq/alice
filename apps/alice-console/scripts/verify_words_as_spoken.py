#!/usr/bin/env python3
"""Playwright: in a conversation her words appear when they are said (web_components/alice_chat/src/as-said.js).

The real console and page, a fake Alice, and sound that is really played. Every word of the fake voice is a
short tone at an uneven, known time, and the page's own sound is recorded beside it: so the offset is measured
between what comes out of the audio element and the word on the screen, not taken from the clock the page goes by.

  offset      a streamed answer with a number, a link, bold and an attachment → each word with its tone
  whole       the same not streamed, with the times the console itself makes (its fake voice has none: by length)
  stop        he taps stop → the words stand still; the conversation ends → all of it, as stored
  fails       the second sentence can't be made into sound → its text is there all the same
  stuck       …or its sound never comes
  calm        "reduce motion" → sentence by sentence
  typed       no conversation → at once
  in-app      the phone app speaks, the page behind its button isn't ahead of it

    python3 apps/alice-console/scripts/verify_words_as_spoken.py --out /tmp/words-shots [--cases a,b]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify_local_backends as vlb  # noqa: E402
import verify_turn_taking as vtt  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend import voice  # noqa: E402

ONE = "The lamp costs $5 at **the big store** downtown. "
TWO = "You find it [on this page](https://example.org/lamp) with all the colours. "
THREE = "Shall I order one for the hall, or do you want to look first?"
ANSWER = ONE + TWO + THREE
SEEN = "The lamp costs $5 at the big store downtown. You find it on this page with all the colours. " + THREE
CASES = ["offset", "whole", "stop", "fails", "stuck", "calm", "typed", "in-app", "offset-iphone"]
RATE = 24000
FAILS: list[str] = []


def tones(shown: str) -> tuple[bytes, list[int]]:
    """A tone for each word of it, in uneven steps."""
    at, now = [], 0.12
    for i, w in enumerate(shown.split()):
        at.append(round(now * 1000))
        now += 0.2 + 0.035 * min(len(w), 8) + (0.3 if w[-1] in ".,?" else 0) + 0.06 * (i % 3)
    x = np.zeros(int((now + 0.2) * RATE))
    for ms in at:
        a, n = ms * RATE // 1000, int(0.09 * RATE)
        x[a:a + n] = 0.5 * np.sin(2 * np.pi * 600 * np.arange(n) / RATE)
    return voice.wav_bytes(x, RATE), at


# What the audio element plays → when each tone begins; and when what the page shows changes.
WATCH = """() => {
  window.__tones = []; window.__shown = [];
  const play = HTMLMediaElement.prototype.play, known = new WeakSet();
  const ctx = new AudioContext({latencyHint: "interactive"});
  HTMLMediaElement.prototype.play = function () {
    if (!known.has(this) && !this.muted) {
      known.add(this);
      const a = this;
      a.addEventListener("playing", () => {
        const from = ctx.createMediaStreamSource(a.captureStream()), p = ctx.createScriptProcessor(256, 1, 1);
        let quiet = 0;
        p.onaudioprocess = (e) => {
          const x = e.inputBuffer.getChannelData(0), t = performance.now();
          let i = 0; while (i < x.length && Math.abs(x[i]) < 0.05) i++;
          if (i === x.length) { quiet += x.length; return; }
          if (quiet > 0.04 * ctx.sampleRate) window.__tones.push(t - (x.length - i) / ctx.sampleRate * 1000);
          quiet = 0;
        };
        from.connect(p); p.connect(ctx.destination);
      });
    }
    return play.call(this);
  };
  const look = () => {
    const c = document.querySelector("alice-chat"), log = c && c.shadowRoot && c.shadowRoot.querySelector(".chat-log");
    if (log) {
      const all = [...log.querySelectorAll(".chat-bubble.alice")], el = all[all.length - 1];
      const s = el && el.getClientRects().length ? el.querySelector(".body").innerText.replace(/\\s+/g, " ").trim() : "";
      const l = window.__shown;
      if (!l.length || l[l.length - 1].s !== s) l.push({t: performance.now(), s, busy: c._speakingNow});
    }
    requestAnimationFrame(look);
  };
  requestAnimationFrame(look);
}"""


def want(name: str, ok: object, what: str) -> None:
    if not ok:
        FAILS.append(f"{name}: {what}")


async def case(p, base: str, out: Path, run: str, wav: Path, rows: list, sends: list) -> None:
    name, iphone = run.removesuffix("-iphone"), run.endswith("-iphone")
    vtt.STATE.update(draft="", think=0.3, reply=ANSWER, gen=vtt.STATE["gen"] + 1)
    rows.clear()
    browser = await p.chromium.launch(headless=True, args=[
        "--no-sandbox", "--disable-dev-shm-usage", "--autoplay-policy=no-user-gesture-required",
        "--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream", f"--use-file-for-fake-audio-capture={wav}"])
    kw = dict(viewport=vlb.PHONE, user_agent=vtt.IPHONE_UA, has_touch=True, is_mobile=True) if iphone else dict(
        viewport={"width": 1100, "height": 760})
    if name == "in-app":
        kw["user_agent"] = vtt.IPHONE_UA + " AliceApp/1"
    ctx = await browser.new_context(**kw, reduced_motion="reduce" if name == "calm" else "no-preference")
    await ctx.grant_permissions(["microphone"], origin=base)
    page = await ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    asked: list[dict] = []
    headers: list[tuple[str, str]] = []

    async def speak(route):
        d = json.loads(route.request.post_data)
        asked.append(d)
        if len(asked) == 2 and name == "fails":
            return await route.fulfill(status=500, body="{}")
        if len(asked) == 2 and name == "stuck":
            return None                                    # nothing ever comes
        if name == "whole":
            r = await route.fetch()
            headers.append((r.headers.get("x-voice-words", ""), r.headers.get("x-voice-words-by", "")))
            return await route.fulfill(response=r)
        sound, at = tones(d.get("shown") or d["text"])
        await route.fulfill(status=200, content_type="audio/wav", body=sound,
                            headers={"X-Voice-Words": ",".join(map(str, at)), "X-Voice-Words-By": "voice"})

    await page.route("**/api/voice/speak", speak)
    await page.route_web_socket("**/api/voice/stream", lambda ws: ws.close())
    await page.add_init_script(f"({WATCH})()")
    await page.goto(f"{base}/login")
    await page.fill("#username", "jason")
    await page.fill("#password", vlb.PASSWORD)
    await page.click('.login-form button[type="submit"]')
    await page.wait_for_selector("alice-chat .chat-log", state="attached", timeout=10000)
    chat = page.locator("alice-chat")
    conv = chat.locator(".voice-btn.conv")

    async def shown() -> str:
        return (await page.evaluate("(window.__shown.at(-1) || {}).s")) or ""

    async def until(f, what: str, secs: float = 25.0) -> bool:
        end = time.monotonic() + secs
        while time.monotonic() < end:
            if await f():
                return True
            await page.wait_for_timeout(20)
        want(run, False, f"never: {what} (there is: {await shown()!r})")
        return False

    async def words(n: int) -> bool:
        return len((await shown()).split()) >= n

    async def shot(what: str) -> None:
        await page.screenshot(path=str(out / f"{run}-{what}.png"))

    async def stream(final: bool = True) -> None:
        """Her answer as she writes it: all of it is there long before it is said."""
        for n in range(20, len(ANSWER) + 20, 20):
            vtt.DRAFTS.append({"type": "chat.draft", "turn_id": f"t-{run}", "reply_index": 0, "text": ANSWER[:n]})
            await asyncio.sleep(0.03)
        await asyncio.sleep(0.3)
        if final:
            row = {"from": "alice", "at": datetime.now(timezone.utc).isoformat(), "kind": "reply", "text": ANSWER, "id": f"r-{run}",
                   "turn_id": f"t-{run}", "reply_index": 0,
                   "attachments": [{"name": "lamp.pdf", "content_type": "application/pdf", "size": 4000, "url": "/api/chat/attachments/x"}]}
            rows.append(row)
            vtt.DRAFTS.append({"type": "chat.message", "row": row})

    if name in ("typed", "in-app"):
        vtt.STATE["think"] = 1e6
        if name == "in-app":
            await page.evaluate("consoleApp.saying({full: 'something else', said: ''})")
        await stream()
        if name == "typed":
            await until(lambda: words(len(SEEN.split())), "all of it", 3)
            want(run, not asked, "it was read aloud")
        else:
            await page.wait_for_timeout(300)
            await page.evaluate("x => consoleApp.saying(x)", {"full": ANSWER, "said": ANSWER[:31]})
            await page.wait_for_timeout(200)
            want(run, await shown() == "The lamp costs $5 at the big", f"ahead of the app: {await shown()!r}")
            want(run, not await chat.locator(".bubble-attachments").last.is_visible(), "the file is there already")
            await shot("middle")
            await page.evaluate("consoleApp.saying(null)")
            await until(lambda: words(len(SEEN.split())), "all of it", 2)
            want(run, await chat.locator(".bubble-attachments").last.is_visible(), "the file isn't there")
        await shot("end")
        await browser.close()
        return want(run, not errors, f"page errors {errors[:2]}")

    streamed = name not in ("whole", "calm")
    if streamed:
        vtt.STATE["think"] = 1e6
    before = len(sends)
    await conv.click()
    if not await until(lambda: asyncio.sleep(0, len(sends) > before), "his message", 15):
        await browser.close()
        return
    writing = asyncio.create_task(stream()) if streamed else None
    await until(lambda: words(1), "her first word")
    if name == "calm":
        want(run, (await shown()).endswith("downtown."), f"not a whole sentence: {await shown()!r}")
        await until(lambda: words(12), "the second sentence")
    await until(lambda: words(4), "the fourth word")
    await shot("1-begins")
    ear = chat.locator(".said-lines")
    want(run, "The lamp costs $5 at the big store downtown." in (await ear.inner_text()), "a screen reader gets no sentence")
    want(run, await chat.locator(".chat-bubble.alice .body[aria-hidden=true]").count() == 1, "a screen reader gets single words")
    if name == "stop":
        await until(lambda: words(13), "the second sentence")
        await chat.locator(".conv-main, .conv-bar button[part=conv-main]").first.click()
        await page.wait_for_timeout(150)
        there = await shown()
        await shot("2-stopped")
        await page.wait_for_timeout(2500)
        want(run, await shown() == there and 12 <= len(there.split()) < len(SEEN.split()), f"stopped at {there!r}, then {await shown()!r}")
        await chat.locator(".conv-end").click()
        await until(lambda: words(len(SEEN.split())), "all of it when the conversation is over", 2)
        await shot("3-over")
    else:
        await until(lambda: words(12), "the second sentence")
        await shot("2-middle")
        await until(lambda: words(len(SEEN.split())), "all of it")
        await page.wait_for_timeout(1500)
        await shot("3-end")
    if writing:
        await writing
    want(run, await shown() == SEEN, f"in the end there is {await shown()!r}")
    if streamed:
        want(run, await chat.locator(".bubble-attachments").last.is_visible(), "the file isn't there")
    log = await page.evaluate("window.__shown")
    steps = [x for x in log if x["s"] and SEEN.startswith(x["s"].rstrip())]
    want(run, all("**" not in x["s"] and "](" not in x["s"] for x in log), "marks were to be seen")
    if name == "whole":
        want(run, headers and all(by == "length" and w for w, by in headers), f"what the console says of its words: {headers}")
        want(run, len(steps) > 12, f"it came in {len(steps)} steps")
    if name == "offset":
        heard = await page.evaluate("window.__tones")
        # A link comes as one, with its first word. All others: the frame in which the word is there, against its tone.
        n = len(ANSWER.split())
        want(run, len(heard) == n, f"{len(heard)} tones, {n} words")
        came = [next((x["t"] for x in steps if len(x["s"].split()) > i), None) for i in range(n)]
        link = SEEN.split().index("on")
        off = [c - h for i, (c, h) in enumerate(zip(came, heard)) if c is not None and not link < i <= link + 2]
        q = statistics.quantiles(off, n=20)
        print(f"  {run}: word after its tone, {len(off)} words: median {statistics.median(off):.0f} ms, 5 to 95 % "
              f"{q[0]:.0f} to {q[-1]:.0f} ms, furthest {max(off, key=abs):.0f} ms", flush=True)
        want(run, max(map(abs, off)) < 150, f"words and voice are apart: {[round(x) for x in off]}")
    want(run, not errors, f"page errors {errors[:2]}")
    await browser.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/words-shots")
    ap.add_argument("--cases", default=",".join(CASES))
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    os.environ["ALICE_CONSOLE_VOICE"] = "fake"
    rows: list[dict] = []
    sends: list[dict] = []
    ports = {"status": vlb.free_port(), "llama": vlb.free_port()}
    assert vlb.serve(vtt.fake_status_site(rows, sends), ports["status"])
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        (td / "console").mkdir()
        (td / "bin").mkdir()
        vtt.make_wav(td / "mic.wav", [(1.0, 1.4, 1)])
        proc, base = vlb.start_console(td / "console", "statussite", ports, td / "bin")

        async def run() -> None:
            from playwright.async_api import async_playwright

            async with async_playwright() as p:
                for c in filter(None, args.cases.split(",")):
                    await case(p, base, out, c, td / "mic.wav", rows, sends)
                    print(f"  {c}: {'ok' if not any(f.startswith(c + ':') for f in FAILS) else 'FAILED'}", flush=True)
        try:
            asyncio.run(run())
        finally:
            proc.terminate()
            proc.wait(10)
    for f in FAILS:
        print("FAIL", f)
    print("OK" if not FAILS else f"{len(FAILS)} failure(s)", f"screenshots: {out}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
