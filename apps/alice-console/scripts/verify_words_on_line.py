#!/usr/bin/env python3
"""Playwright: her words appear when they are heard, for a page that is a line into the conversation on the server
(HerVoice and HerWords in web_components/alice_chat/src/conversation-line.js).

The real console and page; the server's end of the socket is played here, with sound of one short tone for each word at
a known, uneven time. What the page really plays is recorded, and measured against the frame in which the word is there.
As verify_words_as_spoken.py, which does the same for the page's own engine.

  offset      two pieces with a number, a link and bold; the message is stored when she has said it, as from her daemon
  first       the message is there before she says it → nothing of it can be seen before it is heard
  over        he speaks over her: the server says stop → the words stand still, and the conversation ends → as stored
  after-all   …but it was nothing: she says that piece again → no word twice, and all of it in the end
  tap         he taps → the words stand still
  fails       the server couldn't make sound of it (``by: none``) → its text is there all the same
  stuck       the sound never comes → its text is there all the same
  unsaid      a message that she doesn't say ("I've written it in the chat") → it is there soon
  dropped     the line breaks in the middle and is back → she goes on, no word twice
  calm        "reduce motion" → sentence by sentence
  draft       she writes it as a draft first → held back like a stored message
  undo        he ends it in the middle and takes that back → she goes on in the same message
  order       his message is stored a second after she has begun to answer it, and he cuts her off → from top to bottom
              it is always him, her, him
  greeting    what isn't in the chat ("Hey there.") leaves nothing there

    python3 apps/alice-console/scripts/verify_words_on_line.py --out /tmp/words-line [--cases a,b-phone]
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
import wave
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify_local_backends as vlb  # noqa: E402
import verify_turn_taking as vtt  # noqa: E402
from verify_words_as_spoken import ANSWER, ONE, SEEN, THREE, TWO, WATCH, tones  # noqa: E402

CASES = ["offset", "first", "over", "after-all", "tap", "fails", "stuck", "unsaid", "dropped", "calm", "greeting", "draft", "undo", "order"]
PIECES = [ONE.rstrip(), " " + TWO.rstrip(), " " + THREE]
RATE = 24000
FAILS: list[str] = []

# The page's voice comes out of an AudioContext here: listen to all that goes to its loudspeaker.
TAP = """() => {
  const connect = AudioNode.prototype.connect, taps = new WeakMap();
  AudioNode.prototype.connect = function (to, ...a) {
    if (to instanceof AudioDestinationNode && this instanceof GainNode && !this.__tap) {
      const ctx = this.context;
      let p = taps.get(ctx);
      if (!p) {
        taps.set(ctx, p = ctx.createScriptProcessor(256, 1, 1));
        p.__tap = true;
        let quiet = ctx.sampleRate;
        p.onaudioprocess = (e) => {
          const x = e.inputBuffer.getChannelData(0), t = performance.now();
          let i = 0; while (i < x.length && Math.abs(x[i]) < 0.05) i++;
          if (i === x.length) { quiet += x.length; return; }
          if (quiet > 0.04 * ctx.sampleRate) window.__tones.push(t - (x.length - i) / ctx.sampleRate * 1000);
          quiet = 0;
        };
        connect.call(p, ctx.destination);
      }
      connect.call(this, p);
    }
    return connect.call(this, to, ...a);
  };
}"""


def want(name: str, ok: object, what: str) -> None:
    if not ok:
        FAILS.append(f"{name}: {what}")


class Server:
    """The other end of the page's socket."""

    def __init__(self) -> None:
        self.ws, self.got, self.sent, self.n = None, [], 0, 0
        self.back = asyncio.Event()

    def open(self, ws) -> None:
        self.ws = ws
        ws.on_message(self._message)

    def _message(self, m) -> None:
        if isinstance(m, bytes):
            return
        d = json.loads(m)
        self.got.append(d)
        if d["type"] == "hello":
            self.say(type="ready", v=1, id="one", resume_s=20, still=True)
            self.say(type="state", state="listening")
            self.back.set()

    def say(self, **m) -> None:
        self.ws.send(json.dumps(m))

    def says(self, *kinds: str) -> bool:
        return any(d["type"] in kinds for d in self.got)

    async def piece(self, text: str, row: str, *, n: int = 0, by: str = "voice", sound: bool = True, upto: float = 9.0) -> None:
        """One piece as the engine sends it: its words, then its sound, half a second ahead of real time."""
        if not n:
            self.n = n = self.n + 1
        wav, at = tones(text)
        with wave.open(BytesIO(wav)) as w:
            pcm = w.readframes(w.getnframes())
        if by == "none":
            pcm, at = bytes(RATE // 50 * 2), [0] * len(at)
        self.say(type="words", id=row, n=n, text=text, at=at, by=by)
        self.say(type="state", state="speaking")
        if not sound:
            return
        began, step = time.monotonic(), RATE // 50 * 2
        for i in range(0, len(pcm), step):
            if i / 2 / RATE > upto:
                return
            self.ws.send(pcm[i:i + step])
            await asyncio.sleep(max(0.0, i / 2 / RATE - 0.5 - (time.monotonic() - began)))
        await asyncio.sleep(max(0.0, len(pcm) / 2 / RATE - (time.monotonic() - began)))      # until it was heard


async def case(p, base: str, out: Path, run: str, wav: Path, rows: list) -> None:
    name, phone = run.removesuffix("-phone"), run.endswith("-phone")
    vtt.STATE.update(draft="", think=1e6, gen=vtt.STATE["gen"] + 1)
    rows.clear()
    browser = await p.chromium.launch(headless=True, args=[
        "--no-sandbox", "--disable-dev-shm-usage", "--autoplay-policy=no-user-gesture-required",
        "--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream", f"--use-file-for-fake-audio-capture={wav}"])
    kw = dict(viewport=vlb.PHONE, user_agent=vtt.IPHONE_UA, has_touch=True, is_mobile=True) if phone else dict(
        viewport={"width": 1100, "height": 760})
    ctx = await browser.new_context(**kw, reduced_motion="reduce" if name == "calm" else "no-preference")
    await ctx.grant_permissions(["microphone"], origin=base)
    page = await ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    server = Server()
    await page.route("**/api/voice/conversation", lambda r: r.fulfill(status=200, content_type="application/json", body='{"on": true}'))
    await page.route_web_socket("**/api/voice/conversation", server.open)
    await page.add_init_script(f"({WATCH})()")
    await page.add_init_script(f"({TAP})()")
    await page.goto(f"{base}/login")
    await page.fill("#username", "jason")
    await page.fill("#password", vlb.PASSWORD)
    await page.click('.login-form button[type="submit"]')
    await page.wait_for_selector("alice-chat .chat-log", state="attached", timeout=10000)
    chat = page.locator("alice-chat")

    async def shown() -> str:
        return (await page.evaluate("(window.__shown.at(-1) || {}).s")) or ""

    async def until(f, what: str, secs: float = 20.0) -> bool:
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

    async def stands_still(what: str) -> str:
        await page.wait_for_timeout(200)
        there = await shown()
        await page.wait_for_timeout(2000)
        want(run, await shown() == there and 12 <= len(there.split()) < len(SEEN.split()), f"{what}: {there!r}, then {await shown()!r}")
        return there

    def store(text: str = ANSWER, **more) -> None:
        row = {"from": "alice", "at": (datetime.now(timezone.utc) + timedelta(milliseconds=1)).isoformat(), "kind": "reply", "text": text,
               "id": f"r-{run}", "in_reply_to": his["at"], **more}
        rows.append(row)
        vtt.DRAFTS.append({"type": "chat.message", "row": row})

    async def say_all(row: str = f"r-{run}", since: int = 0) -> None:
        for x in PIECES[since:]:
            await server.piece(x, row)

    async def whole(secs: float = 25) -> None:
        await until(lambda: words(len(SEEN.split())), "all of it", secs)
        await page.wait_for_timeout(300)
        want(run, await shown() == SEEN, f"in the end there is {await shown()!r}")
        want(run, await chat.locator(".chat-bubble.alice").count() == 1, "there is more than one message of hers")
        want(run, await chat.locator(".as-said").count() == 0, "it is still being said")

    file = {"attachments": [{"name": "lamp.pdf", "content_type": "application/pdf", "size": 4000, "url": "/api/chat/attachments/x"}]}
    for _ in range(100):                                       # the page has asked whether it is on
        if await page.evaluate("document.querySelector('alice-chat')._lineOn === true"):
            break
        await page.wait_for_timeout(50)
    await chat.locator(".voice-btn.conv").click()
    await asyncio.wait_for(server.back.wait(), 10)
    await page.wait_for_timeout(400)
    his = {"from": "jason", "at": datetime.now(timezone.utc).isoformat(), "text": "what does the lamp cost", "id": f"h-{run}",
           "client_id": f"call-{run}", "input": "voice"}
    if name == "order":                                        # the engine stores it when she has been heard for a second
        server.say(type="heard", text=his["text"], state="hearing")
        server.say(type="heard", text=his["text"], state="sent")
    else:
        rows.append(his)
        vtt.DRAFTS.append({"type": "chat.message", "row": his})
    await page.wait_for_timeout(300)
    server.say(type="state", state="thinking")

    if name == "greeting":
        await server.piece("Hey there, go ahead.", "say-1")
        await page.wait_for_timeout(500)
        want(run, await chat.locator(".chat-bubble.alice").count() == 0, f"it stands in the chat: {await shown()!r}")
    elif name in ("offset", "calm"):
        task = asyncio.create_task(say_all())
        await until(lambda: words(4), "the fourth word")
        await shot("1-begins")
        ear = await chat.locator(".said-lines").inner_text()
        want(run, "The lamp costs $5 at the big store downtown." in ear, f"a screen reader gets no sentence: {ear!r}")
        want(run, await chat.locator(".chat-bubble.alice .body[aria-hidden=true]").count() == 1, "a screen reader gets single words")
        if name == "calm":
            want(run, (await shown()).endswith("downtown."), f"not a whole sentence: {await shown()!r}")
        await until(lambda: words(14), "the second piece")
        await shot("2-middle")
        await task
        store(**file)
        await whole()
        want(run, await chat.locator(".bubble-attachments").last.is_visible(), "the file isn't there")
        await shot("3-end")
    elif name == "first":
        store(**file)
        await page.wait_for_timeout(1200)                      # its sound is being made
        want(run, await shown() == "", f"it is there before her voice: {await shown()!r}")
        task = asyncio.create_task(say_all())
        await until(lambda: words(4), "the fourth word")
        want(run, not await words(11), f"more than she has said: {await shown()!r}")
        want(run, not await chat.locator(".bubble-attachments").last.is_visible(), "the file is there already")
        await shot("1-begins")
        await task
        await whole()
        want(run, await chat.locator(".bubble-attachments").last.is_visible(), "the file isn't there")
    elif name in ("over", "tap", "after-all", "dropped"):
        store()
        await server.piece(PIECES[0], f"r-{run}")
        if name == "dropped":
            await server.piece(PIECES[1], f"r-{run}", upto=1.4)
            await until(lambda: words(12), "the second piece")
            server.back.clear()
            await server.ws.close(code=1011)
            await asyncio.wait_for(server.back.wait(), 10)
            want(run, server.got[-1].get("resume") == "one", f"it begins anew: {server.got[-1]}")
        else:
            half = asyncio.create_task(server.piece(PIECES[1], f"r-{run}", upto=2.0))
            await until(lambda: words(12), "the second piece")
            if name == "tap":
                await chat.locator(".conv-main, .conv-bar button[part=conv-main]").first.click()
            else:
                server.say(type="stop")
            await half
            server.say(type="state", state="listening")
            there = await stands_still("stopped")
            await shot("2-stopped")
            if name == "tap":
                want(run, server.says("stop"), "the server isn't told")
        if name in ("after-all", "dropped"):
            await server.piece(PIECES[1], f"r-{run}", n=2)
            await server.piece(PIECES[2], f"r-{run}")
            await whole()
        else:
            await page.wait_for_timeout(2500)                  # longer than anything that waits for a sound
            want(run, await shown() == there, f"it went on by itself: {await shown()!r}")
            await chat.locator(".conv-end").click()
            await whole(3)
    elif name == "order":
        async def column() -> list[str]:
            return await page.evaluate("""() => [...document.querySelector("alice-chat")._log.querySelectorAll(".chat-bubble")]
              .filter(b => b.offsetParent && b.innerText.trim()).map(b => b.classList.contains("alice") ? "her" : "him: " + b.querySelector(".body").innerText.trim())""")

        async def stands(order: list[str], when: str) -> None:
            await page.wait_for_timeout(250)
            want(run, await column() == order, f"{when}: {await column()}")

        first, then = "him: what does the lamp cost", "is there a cheaper one"
        half = asyncio.create_task(server.piece(PIECES[0], f"r-{run}", upto=2.5))
        await until(lambda: words(2), "her second word")
        await stands([first, "her"], "she begins")
        his["at"] = datetime.now(timezone.utc).isoformat()
        rows.append(his)
        vtt.DRAFTS.append({"type": "chat.message", "row": his})
        await stands([first, "her"], "his message is stored")
        await shot("1-stored")
        server.say(type="heard", text=then, state="hearing")
        server.say(type="stop")
        await half
        await stands([first, "her", f"him: {then} …"], "he speaks again")
        store(" ".join(ANSWER.split()[:5]) + " …")
        await stands([first, "her", f"him: {then} …"], "hers is stored as far as it was heard")
        server.say(type="heard", text=then, state="sent")
        await server.piece("Yes, the small one.", f"s-{run}", upto=1.0)
        # He goes on before his last message is stored.
        server.say(type="heard", text="and in red", state="hearing")
        await stands([first, "her", f"him: {then}", "her", "him: and in red …"], "he goes on before it is stored")
        his = {**his, "at": datetime.now(timezone.utc).isoformat(), "text": then, "id": f"h2-{run}", "client_id": f"call-2-{run}"}
        rows.append(his)
        vtt.DRAFTS.append({"type": "chat.message", "row": his})
        await stands([first, "her", f"him: {then}", "her", "him: and in red …"], "…and then it is")
        await shot("2-goes-on")
    elif name == "undo":
        await server.piece(PIECES[0], f"r-{run}")
        half = asyncio.create_task(server.piece(PIECES[1], f"r-{run}", upto=2.0))
        await until(lambda: words(12), "the second piece")
        await chat.locator(".conv-end").click()
        await half
        there = await shown()
        want(run, 12 <= len(there.split()) < 20, f"after End there is {there!r}")
        await chat.locator(".conv-undo").click()
        for _ in range(100):
            if server.got[-1] == {"type": "interrupted", "on": False}:
                break
            await page.wait_for_timeout(50)
        want(run, await shown() == there, f"words vanished: {await shown()!r}")
        await server.piece(PIECES[1], f"r-{run}", n=2)
        await server.piece(PIECES[2], f"r-{run}")
        store()
        await whole()
    elif name == "draft":
        for n in range(20, len(ANSWER) + 20, 20):
            vtt.DRAFTS.append({"type": "chat.draft", "turn_id": f"t-{run}", "reply_index": 0, "text": ANSWER[:n]})
        await page.wait_for_timeout(1000)
        want(run, await shown() == "", f"the draft is there before her voice: {await shown()!r}")
        task = asyncio.create_task(say_all())
        await until(lambda: words(4), "the fourth word")
        store(turn_id=f"t-{run}", reply_index=0)
        await page.wait_for_timeout(300)
        want(run, not await words(11), f"more than she has said: {await shown()!r}")
        await task
        await whole()
    elif name in ("fails", "stuck"):
        store()
        await server.piece(PIECES[0], f"r-{run}")
        await server.piece(PIECES[1] + PIECES[2], f"r-{run}", by="none" if name == "fails" else "voice", sound=name == "fails")
        server.say(type="state", state="listening")
        await whole(3 if name == "fails" else 15)
    elif name == "unsaid":
        store(**file)
        await page.wait_for_timeout(300)
        await server.piece("I've written the answer in the chat.", f"r-{run}")
        server.say(type="state", state="listening")
        await whole(2)
        store("And one more thing, only written down.", id=f"q-{run}")

        async def other() -> bool:
            return await shown() == "And one more thing, only written down."

        await until(other, "the other one", 7)
    await shot("9-end")

    log = await page.evaluate("window.__shown")
    want(run, all("**" not in x["s"] and "](" not in x["s"] for x in log), f"marks were to be seen: {[x['s'] for x in log if '**' in x['s'] or '](' in x['s']][:2]}")
    if name not in ("unsaid", "greeting", "order"):
        back = [(a["s"], b["s"]) for a, b in zip(log, log[1:]) if a["s"] and not b["s"].startswith(a["s"].rstrip())]
        want(run, not back, f"words vanished: {back[:2]}")
    if name in ("offset", "first"):
        steps = [x for x in log if x["s"] and SEEN.startswith(x["s"].rstrip())]
        heard = await page.evaluate("window.__tones")
        n = len(ANSWER.split())
        want(run, len(heard) == n, f"{len(heard)} tones, {n} words")
        came = [next((x["t"] for x in steps if len(x["s"].split()) > i), None) for i in range(n)]
        link = SEEN.split().index("on")
        off = [c - h for i, (c, h) in enumerate(zip(came, heard)) if c is not None and not link < i <= link + 2]
        if len(off) > 2:
            q = statistics.quantiles(off, n=20)
            print(f"  {run}: word after its tone, {len(off)} words: median {statistics.median(off):.0f} ms, 5 to 95 % "
                  f"{q[0]:.0f} to {q[-1]:.0f} ms, furthest {max(off, key=abs):.0f} ms", flush=True)
        want(run, off and max(map(abs, off)) < 150, f"words and voice are apart: {[round(x) for x in off]}")
    want(run, not errors, f"page errors {errors[:2]}")
    await browser.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/words-line")
    ap.add_argument("--cases", default=",".join(c + x for x in ("", "-phone") for c in CASES))
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    os.environ["ALICE_CONSOLE_VOICE"] = "fake"
    rows: list[dict] = []
    ports = {"status": vlb.free_port(), "llama": vlb.free_port()}
    assert vlb.serve(vtt.fake_status_site(rows, []), ports["status"])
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
                    await case(p, base, out, c, td / "mic.wav", rows)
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
