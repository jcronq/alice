#!/usr/bin/env python3
"""Playwright: the page as a line into the one conversation on the server (web_components/alice_chat/src/
conversation-line.js), in the real console with a synthetic microphone. Speech, voice and Alice are stand-ins.

  off     the switch isn't there: the page's own engine, as ever, and no conversation socket
  on      a greeting, his words while he says them, the answer, talking over her, mute, a line that breaks,
          End and Undo; nothing of the page's own engine is used
  phone   the same on a phone's screen, begun with the switch on and refused: the page's own engine takes over

It also measures, with the same stand-ins and the same WAV, how long it takes from the end of what he says to
the first sound of the answer, by each engine.

    python3 apps/alice-console/scripts/verify_conversation_line.py --out /tmp/line-shots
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
import uuid
from datetime import datetime, timezone
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify_local_backends as vlb  # noqa: E402
import verify_turn_taking as vtt  # noqa: E402

THINK_S = 0.8
SHORT = "All good here, thank you."
LONG = " ".join(f"Sentence number {n} goes on for a while so that somebody can talk over it." for n in range(1, 13))
#: When he speaks: twice something short, then something that gets a long answer, and over that.
BURSTS = [(4.0, 1.5, 1), (10.0, 1.5, 1), (16.0, 1.5, 1), (22.0, 1.5, 1)]

WATCH = """
window.__line = {sounds: [], loud: [], states: [], live: [], sockets: [], asked: []};
const L = window.__line, now = () => performance.now();
const start = AudioBufferSourceNode.prototype.start;
AudioBufferSourceNode.prototype.start = function (at = 0) {
  if (this.buffer.length > 1) L.sounds.push(this.heardAt = now() + Math.max(0, at - this.context.currentTime) * 1000);
  return start.apply(this, arguments);
};
const stop = AudioBufferSourceNode.prototype.stop;
AudioBufferSourceNode.prototype.stop = function () {       // sent ahead, and never heard
  if (this.heardAt > now()) L.sounds = L.sounds.filter(t => t !== this.heardAt);
  return stop.apply(this, arguments);
};
const play = HTMLMediaElement.prototype.play;
HTMLMediaElement.prototype.play = function () {
  if (String(this.src).startsWith('blob:')) this.addEventListener('playing', () => L.sounds.push(now()), {once: true});
  return play.apply(this, arguments);
};
const WS = window.WebSocket;
window.WebSocket = class extends WS { constructor(...a) { super(...a); L.sockets.push([new URL(this.url).pathname, this]); } };
const fetch_ = window.fetch;
window.fetch = function (u, o) { L.asked.push([((o && o.method) || 'GET'), new URL(String(u), location.href).pathname]); return fetch_.apply(this, arguments); };
(async () => {
  await customElements.whenDefined('alice-chat');
  const P = customElements.get('alice-chat').prototype, pcm = P._onPcm, paint = P._convPaint, bubble = P._showLiveBubble;
  P._onPcm = function (mic, x) {
    let s = 0;
    for (const v of x) s += v * v;
    if (Math.sqrt(s / x.length) > 0.02) L.loud.push(now());
    return pcm.apply(this, arguments);
  };
  P._convPaint = function () {
    paint.apply(this, arguments);
    const st = this._convBar.dataset.state;
    if (st !== (L.states.at(-1) || [])[0]) L.states.push([st, now()]);
  };
  P._showLiveBubble = function (text) { L.live.push(text); return bubble.apply(this, arguments); };
})();
"""


def status_site(log: Path, sends: list[dict], reply: dict) -> FastAPI:
    """As far as a conversation needs it: it writes the chat down, and Alice answers after THINK_S."""
    app = FastAPI()

    def write(**row) -> dict:
        row = {"id": uuid.uuid4().hex[:12], "at": datetime.now(timezone.utc).isoformat(), **row}
        with log.open("a") as fh:
            fh.write(json.dumps(row) + "\n")
        return row

    def rows() -> list[dict]:
        return [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []

    @app.get("/api/chat/voice-modes")
    async def modes():
        return {"voice_modes": ["conversation", "call"], "quick": False}

    @app.get("/api/chat")
    async def get_chat(limit: int = 200):
        return {"messages": rows()[-limit:]}

    @app.post("/api/chat")
    async def post_chat(req: Request):
        d = await req.json()
        sends.append(d)
        text = reply["text"] if len(sends) <= 2 else reply["later"]
        his = write(**{"from": "jason", "text": d["text"]}, **{k: d[k] for k in ("client_id", "input") if d.get(k)})

        async def answer() -> None:
            await asyncio.sleep(THINK_S)
            write(**{"from": "alice"}, kind="reply", in_reply_to=his["at"], text=text)

        asyncio.get_running_loop().create_task(answer())
        return {"ok": True, "accepted": True}

    @app.get("/api/events")
    async def events():
        async def gen():
            yield b'data: {"type":"snapshot"}\n\n'
            n = len(rows())
            while True:
                await asyncio.sleep(0.05)
                now = rows()
                for row in now[n:]:
                    yield f"data: {json.dumps({'type': 'chat.message', 'row': row})}\n\n".encode()
                n = len(now)
        return StreamingResponse(gen(), media_type="text/event-stream")

    return app


async def opened(p, base: str, wav: Path, phone: bool, on: bool):
    browser = await p.chromium.launch(headless=True, args=[
        "--no-sandbox", "--disable-dev-shm-usage", "--autoplay-policy=no-user-gesture-required",
        "--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream",
        f"--use-file-for-fake-audio-capture={wav}%noloop"])
    ctx = await browser.new_context(**(dict(viewport=vlb.PHONE, has_touch=True, is_mobile=True) if phone
                                       else dict(viewport={"width": 1280, "height": 860})))
    await ctx.grant_permissions(["microphone"], origin=base)
    page = await ctx.new_page()
    await page.add_init_script(WATCH)
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    await vtt._login(page, base)
    await page.locator("alice-chat .voice-btn.conv").wait_for(state="visible", timeout=10000)
    # The page has asked whether it is on.
    assert await until(page, f"document.querySelector('alice-chat')._lineOn === {str(on).lower()}")
    return browser, page, errors


async def until(page, js: str, secs: float = 10.0) -> bool:
    """The page allows no eval, so nothing can wait in it (wait_for_function)."""
    end = time.monotonic() + secs
    while not await page.evaluate(js):
        if time.monotonic() > end:
            return False
        await page.wait_for_timeout(50)
    return True


def pauses(seen: dict) -> list[int]:
    """For each time he spoke: ms from its end to the first sound after it."""
    ends = [a for a, b in zip(seen["loud"], [*seen["loud"][1:], float("inf")]) if b - a > 1500]
    return [round(min(s for s in seen["sounds"] if s > e) - e) for e in ends if any(s > e for s in seen["sounds"])]


async def main_(out: Path, only: str) -> list[str]:
    from playwright.async_api import async_playwright

    fails: list[str] = []

    def want(ok, what: str) -> None:
        print(("  ok   " if ok else "  FAIL ") + what, flush=True)
        if not ok:
            fails.append(what)

    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        for name in ("console", "bin", "calls", "status"):
            (td / name).mkdir()
        sends: list[dict] = []
        reply = {"text": SHORT, "later": LONG}
        ports = {"status": vlb.free_port(), "llama": vlb.free_port()}
        assert vlb.serve(status_site(td / "status/.chat.jsonl", sends, reply), ports["status"])
        (td / "calls/policy.json").write_text(json.dumps(
            {"enabled": True, "people": [{"id": "jason", "name": "Robin", "thread": None, "signal": ["+15550100001"]}]}))
        proc, base = vlb.start_console(td / "console", "statussite", ports, td / "bin", {
            "ALICE_CONSOLE_CALLS_DIR": str(td / "calls"), "ALICE_CONSOLE_STATUS_DIR": str(td / "status")})
        settings = td / "console/home/.config/alice-console/voice.json"
        wav, quiet = td / "he.wav", td / "quiet.wav"
        vtt.PERIOD_S = 40.0
        vtt.make_wav(wav, BURSTS)
        vtt.make_wav(quiet, [(9.0, 1.5, 1)])

        def switch(on: bool) -> None:
            settings.write_text(json.dumps({"conversation": {"for": ["jason"] if on else []}}))

        def said() -> list[str]:
            return [s["text"] for s in sends]

        async def talk(p, name: str, phone: bool = False) -> dict:
            """The WAV from beginning to end: two short questions, a long answer, and over it."""
            sends.clear()
            browser, page, errors = await opened(p, base, wav, phone, not name.startswith("off"))
            bar = page.locator("alice-chat .conv-bar")
            await page.locator("alice-chat .voice-btn.conv").click()
            t0 = time.monotonic()
            shots = {}
            while (t := time.monotonic() - t0) < 27.5:
                state = await bar.get_attribute("data-state")
                if t > 3 and state not in shots:
                    shots[state] = str(out / f"line-{name}-{state}.png")
                    await page.screenshot(path=shots[state], full_page=True)
                await page.wait_for_timeout(100)
            seen = await page.evaluate("""() => { const L = window.__line, el = document.querySelector('alice-chat');
              return {...L, sockets: L.sockets.map(s => s[0]), texts: [...el.shadowRoot.querySelectorAll('.chat-bubble:not(.superseded)')].map(b => b.className + '|' + (b.querySelector('.body')?.innerText || ''))}; }""")
            await page.screenshot(path=str(out / f"line-{name}-end.png"), full_page=True)
            if name.startswith("on"):
                await page.locator("alice-chat .conv-end").click()
                seen["over"] = await until(page, "[...document.querySelector('alice-chat').shadowRoot.querySelectorAll('.chat-bubble.alice .body')].some(b => b.innerText.includes('Sentence number 12'))", 3)
            want(not errors, f"{name}: no errors on the page {errors[:2]}")
            await browser.close()
            seen["said"] = said()
            seen["pauses"] = pauses(seen)
            print(f"  {name}: end of speech → first sound {seen['pauses']} ms; states {[s for s, _ in seen['states']]}", flush=True)
            return seen

        try:
            async with async_playwright() as p:
                if only in ("", "off"):
                    print("off: the page's own engine")
                    switch(False)
                    off = await talk(p, "off")
                    want("/api/voice/stream" in off["sockets"] and "/api/voice/conversation" not in off["sockets"], "off: its own sockets, and no other")
                    want(len(off["said"]) == 4, f"off: four messages {off['said']}")
                    want(["POST", "/api/voice/speakable"] in off["asked"] or ["POST", "/api/voice/speak"] in off["asked"], "off: it fetches her voice itself")
                if only in ("", "on"):
                    print("on: a line into the conversation on the server")
                    switch(True)
                    for name, phone in (("on", False), ("on-phone", True)):
                        on = await talk(p, name, phone)
                        want(on["sockets"] == ["/api/voice/conversation"], f"{name}: one socket {on['sockets']}")
                        want(not [a for a in on["asked"] if a[0] == "POST" and a[1].startswith(("/api/voice", "/api/chat"))],
                             f"{name}: it recognises, sends and fetches nothing itself")
                        want(len(on["said"]) == 4, f"{name}: four messages {on['said']}")
                        first = next(t for t in on["loud"])
                        want(on["sounds"] and on["sounds"][0] < first, f"{name}: she greets before he says anything")
                        want(any(on["live"]), f"{name}: his words while he says them {on['live'][:3]}")
                        want({"listening", "hearing", "thinking", "speaking"} <= {s for s, _ in on["states"]}, f"{name}: the states are shown")
                        want(not [t for t in on["texts"] if "voice-live" in t], f"{name}: no bubble is left over")
                        began = min(t for t in on["loud"] if t > on["loud"][-1] - 1600)
                        want(any(began - 1500 < s < began for s in on["sounds"]), f"{name}: she was speaking when he began to talk over her")
                        want(not [s for s in on["sounds"] if began + 900 < s < on["loud"][-1]], f"{name}: and stops for it")
                        want(sum(SHORT in t for t in on["texts"]) >= 2, f"{name}: her answers stand in the chat")
                        cut = [t for t in on["texts"] if "Sentence number 1 goes" in t][-2:]      # before them, of an earlier run
                        want(cut and not any("Sentence number 5" in t for t in cut), f"{name}: of the one he talked over only what was heard {[t[-60:] for t in cut]}")
                        want(on["over"], f"{name}: …and all of it when the conversation is over")
                if only in ("", "buttons"):
                    print("on: buttons, a broken line, somebody who may not")
                    switch(True)
                    sends.clear()
                    browser, page, errors = await opened(p, base, quiet, True, True)
                    chat = page.locator("alice-chat")
                    js = "document.querySelector('alice-chat')._conv.line"

                    async def state(is_: str, secs: float = 6) -> bool:
                        return await until(page, f"document.querySelector('alice-chat').shadowRoot.querySelector('.conv-bar').dataset.state === '{is_}'", secs)

                    await chat.locator(".voice-btn.conv").click()
                    assert await until(page, f"{js}?.ready"), "the line isn\'t as expected"
                    one = await page.evaluate(f"{js}.id")
                    want(await state("listening"), "listening")
                    await chat.locator(".conv-mute").click()
                    want(await state("muted"), "mute is shown")
                    await page.screenshot(path=str(out / "line-muted.png"), full_page=True)
                    await page.evaluate(f"{js}.ws.close()")
                    assert await until(page, f"!{js}.ready"), "the line isn\'t as expected"
                    assert await until(page, f"{js}.ready"), "the line isn\'t as expected"
                    want(await page.evaluate(f"{js}.id") == one, "after a broken line the same conversation goes on")
                    want(await state("muted"), "…still muted")
                    await chat.locator(".conv-mute").click()
                    want(await state("listening"), "unmuted")
                    await chat.locator(".conv-end").click()
                    toast = chat.locator(".conv-toast")
                    want(await toast.is_visible() and await chat.locator(".conv-bar").is_hidden(), "End offers Undo")
                    await page.screenshot(path=str(out / "line-undo.png"), full_page=True)
                    await chat.locator(".conv-undo").click()
                    assert await until(page, f"{js}?.ready"), "the line isn\'t as expected"
                    want(await page.evaluate(f"{js}.id") == one, "Undo: the same conversation goes on")
                    end = time.monotonic() + 15
                    while not sends and time.monotonic() < end:
                        await page.wait_for_timeout(100)
                    want(len(sends) == 1, f"…and he is heard {said()}")
                    await page.context.set_offline(True)
                    await page.evaluate(f"{js}.ws.close()")
                    # As a rule after 1.5 s. If its goodbye got stuck as well, the line finds out by 8 s of sound that doesn't leave.
                    want(await state("reconnecting", 20), "no network: it says so")
                    await page.screenshot(path=str(out / "line-reconnecting.png"), full_page=True)
                    await page.context.set_offline(False)
                    assert await until(page, f"{js}.ready"), "the line isn\'t as expected"
                    want(True, "…and it is back by itself")
                    # He talks on another device. This page is open as well, with "read aloud" on.
                    await chat.locator(".conv-end").click()
                    await page.wait_for_timeout(4500)
                    n = await page.evaluate("window.__line.sounds.length")
                    async with httpx.AsyncClient() as http:
                        await http.post(f"http://127.0.0.1:{ports['status']}/api/chat", json={"text": "how was your day", "client_id": "call-0123", "input": "voice"})
                    await page.wait_for_timeout(3500)
                    want(await chat.locator(".chat-bubble.alice").count() >= 2 and await page.evaluate("window.__line.sounds.length") == n,
                         "an answer to what he said on another line isn't read aloud here")
                    await chat.locator(".voice-btn.conv").click()
                    await page.wait_for_timeout(500)
                    # Switched off while the page is open: the server refuses, and the page's own engine takes over.
                    await chat.locator(".conv-end").click()
                    await page.wait_for_timeout(4500)
                    want(await toast.is_hidden(), "without Undo it is over")
                    switch(False)
                    await page.evaluate("document.querySelector('alice-chat')._lineOn = true")
                    await chat.locator(".voice-btn.conv").click()
                    await page.wait_for_timeout(1500)
                    paths = await page.evaluate("window.__line.sockets.map(s => s[0])")
                    want(paths[-1] == "/api/voice/stream" and await state("listening"), "switched off: the page's own engine takes over, without another tap")
                    want(not errors, f"no errors on the page {errors[:2]}")
                    await browser.close()
                if only == "time":
                    for name, on in (("off", False), ("on", True)) * 3:
                        switch(on)
                        seen = await talk(p, name)
                        print("TIME", name, seen["pauses"][:3], statistics.median(seen["pauses"][:2]), flush=True)
        finally:
            proc.terminate()
            proc.wait(10)
            (out / "console.log").write_text((td / "console/console.log").read_text())
    return fails


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=Path, default=Path("/tmp/line-shots"))
    ap.add_argument("--only", default="", choices=["", "off", "on", "buttons", "time"])
    a = ap.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    os.environ["ALICE_CONSOLE_VOICE"] = "fake"
    fails = asyncio.run(main_(a.out, a.only))
    print("OK" if not fails else f"{len(fails)} failure(s)")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
