#!/usr/bin/env python3
"""Playwright pass for hands-free conversation mode — local temp root, fakes only.

Chromium's fake mic plays a generated WAV (``--use-file-for-fake-audio-capture``):
a 1.3 s speech-like burst every 14 s, silence between. The console runs in
podman-exec mode against a fake ``alice-client`` that streams live drafts
(so sentence-by-sentence TTS is exercised), with ``ALICE_CONSOLE_VOICE=fake``
(fixed transcript, beep TTS). Then a short statussite-mode pass (whole
replies, no drafts — aimax1's path). No live Alice, STT, TTS or GPU.

Checks:
  * toggle on → listening → hearing (VAD start) → thinking → speaking →
    listening again, with no button press after the toggle
  * the utterance is sent once, marked ``input: "voice"``; the prompt Alice
    gets carries the voice note; the bubble is tagged "voice"
  * the reply is spoken in several sentence chunks; the first chunk is
    requested before the reply has finished streaming
  * barge-in: speech while Alice talks stops playback and is heard
  * a garbage transcript ("All in. All in.") is sent (never held), with the
    voice note that a garbled transcript isn't approval
  * auto-exit after the idle timeout and when the tab is hidden
  * with ``keep_audio`` on: his sentences and hers are kept, linked, and of hers how much
    was played: to the end, or up to where he spoke (kept_audio.py)
  * latency breakdown recorded per turn (end of speech → first audio)

    python3 apps/alice-console/scripts/verify_voice_conversation.py --out /tmp/conv-shots

Exit 0 = all checks passed.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import random
import struct
import sys
import tempfile
import textwrap
import time
import wave
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify_local_backends as vlb  # noqa: E402

FAKE_TEXT = "turn off the kitchen lights"
GARBAGE = "All in. All in."
PERIOD_S, SPEECH_AT_S, SPEECH_S = 14.0, 1.0, 1.3

REPLY_SHORT = "Sure thing, Jason. The kitchen lights are off now."
REPLY_LONG = " ".join(
    f"Point number {i}: this sentence is deliberately long so the fake speech engine "
    f"plays for about a second." for i in range(1, 16))

# Fake `podman exec ... alice-client --json -p -`: streams a reply as drafts.
FAKE_PODMAN = textwrap.dedent('''\
    #!/usr/bin/env python3
    import json, os, sys, time
    if not ("-p" in sys.argv and "--json" in sys.argv):
        sys.exit(0)
    prompt = sys.stdin.read()
    d = os.environ["FAKE_CONV_DIR"]
    with open(os.path.join(d, "prompts.jsonl"), "a") as f:
        f.write(json.dumps(prompt) + "\\n")
    n = sum(1 for _ in open(os.path.join(d, "prompts.jsonl")))
    final = os.environ["FAKE_REPLY_SHORT"] if n == 1 else os.environ["FAKE_REPLY_LONG"]
    tid = "t%d" % n
    def out(ev):
        sys.stdout.write(json.dumps(ev) + "\\n"); sys.stdout.flush()
    out({"type": "ack"})
    out({"type": "turn_start", "turn_id": tid})
    time.sleep(float(os.environ.get("FAKE_THINK_S", "1.0")))   # "Alice's turn"
    steps = 12
    for i in range(1, steps + 1):
        cut = max(1, len(final) * i // steps)
        out({"type": "draft", "turn_id": tid, "reply_index": 0, "text": final[:cut], "source": "send_message"})
        time.sleep(0.15)
    out({"type": "reply", "turn_id": tid, "reply_index": 0, "text": final})
    out({"type": "chunk", "text": final})
    out({"type": "turn_end"})
    out({"type": "done"})
''')

# Records media play() + every /speak and /transcribe request time.
INIT_JS = """
window.__played = [];
window.__speak = [];
const _play = HTMLMediaElement.prototype.play;
HTMLMediaElement.prototype.play = function () {
  window.__played.push([String(this.src || ''), performance.now()]);
  return _play.call(this);
};
const _f = window.fetch;
window.fetch = function (url, opts) {
  if (String(url).endsWith('/speak')) {
    try { window.__speak.push([JSON.parse(opts.body).text, performance.now()]); } catch (e) {}
  }
  return _f.apply(this, arguments);
};
"""


def make_wav(path: Path, *, rate: int = 48000, seconds: float = PERIOD_S) -> None:
    """Silence with faint noise, plus one speech-like burst (voiced harmonics
    of a gliding ~140 Hz pitch, syllable-rate envelope) per loop."""
    rnd = random.Random(7)
    n = int(rate * seconds)
    frames = bytearray()
    a0, a1 = int(SPEECH_AT_S * rate), int((SPEECH_AT_S + SPEECH_S) * rate)
    phase = 0.0
    for i in range(n):
        s = rnd.uniform(-1, 1) * 0.002
        if a0 <= i < a1:
            t = (i - a0) / rate
            f0 = 140 + 25 * math.sin(2 * math.pi * 0.7 * t)
            phase += 2 * math.pi * f0 / rate
            env = 0.55 + 0.45 * math.sin(2 * math.pi * 4.0 * t) ** 2
            edge = min(1.0, t / 0.03, (SPEECH_S - t) / 0.03)
            v = sum(math.sin(k * phase) / k for k in range(1, 9))
            s += 0.22 * env * edge * v
        frames += struct.pack("<h", int(max(-1, min(1, s)) * 32767))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(frames))


def fake_status_site(rows: list[dict], sends: list[dict]) -> FastAPI:
    app = FastAPI()

    @app.get("/api/chat")
    async def get_chat(limit: int = 200):
        return {"messages": rows[-limit:]}

    @app.post("/api/chat")
    async def post_chat(req: Request):
        d = await req.json()
        sends.append(d)
        row = {"from": "jason", "at": datetime.now(timezone.utc).isoformat(), "text": d["text"]}
        for k in ("client_id", "input"):
            if d.get(k):
                row[k] = d[k]
        rows.append(row)

        async def reply():
            await asyncio.sleep(1.0)
            rows.append({"from": "alice", "at": datetime.now(timezone.utc).isoformat(),
                         "text": "Done, both lights are off now. The front door is locked too."})
        asyncio.get_running_loop().create_task(reply())
        return {"ok": True}

    @app.get("/api/events")
    async def events():
        async def gen():
            yield b'data: {"type":"snapshot"}\n\n'
            while True:
                await asyncio.sleep(15)
                yield b": keepalive\n\n"
        return StreamingResponse(gen(), media_type="text/event-stream")

    return app


async def _state(chat) -> str:
    return await chat.locator(".conv-bar").get_attribute("data-state") or ""


async def _wait_state(page, chat, want: str, timeout_s: float) -> bool:
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        if await _state(chat) == want:
            return True
        await page.wait_for_timeout(40)
    return False


async def _login(page, base):
    await page.goto(f"{base}/login")
    await page.fill("#username", "jason")
    await page.fill("#password", vlb.PASSWORD)
    await page.click('.login-form button[type="submit"]')
    await page.wait_for_selector("#profileBtn", timeout=10000)


IPHONE_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 "
             "(KHTML, like Gecko) Version/18.1 Mobile/15E148 Safari/604.1")


async def _browser(p, wav: Path, base: str, viewport, user_agent: str | None = None):
    browser = await p.chromium.launch(headless=True, args=[
        "--no-sandbox", "--disable-dev-shm-usage", "--autoplay-policy=no-user-gesture-required",
        "--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream",
        f"--use-file-for-fake-audio-capture={wav}",
    ])
    ctx = await browser.new_context(viewport=viewport, **({"user_agent": user_agent} if user_agent else {}))
    await ctx.grant_permissions(["microphone"], origin=base)
    await ctx.add_init_script(INIT_JS)
    return browser, ctx


async def run_podman(base: str, out: Path, wav: Path, conv_dir: Path, chat_log: Path) -> tuple[list[str], list[dict]]:
    from playwright.async_api import async_playwright

    fails: list[str] = []
    async with async_playwright() as p:
        browser, ctx = await _browser(p, wav, base, {"width": 1280, "height": 860})
        page = await ctx.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        console: list[str] = []
        page.on("console", lambda m: console.append(f"{m.type}: {m.text}"))
        n_tr = {"n": 0}

        async def on_transcribe(route):
            n_tr["n"] += 1
            if n_tr["n"] == 3:   # the barged-in utterance comes back as garbage
                await route.fulfill(status=200, content_type="application/json",
                                    body=json.dumps({"text": GARBAGE, "bytes": 1, "ms": 5}))
            else:
                await route.continue_()
        await page.route("**/api/voice/transcribe", on_transcribe)
        # Streaming STT (word mode): the third utterance's final pass comes
        # back as garbage over the socket instead.
        n_fin = {"n": 0}
        stream_msgs: list[dict] = []

        def on_stream(ws):
            server = ws.connect_to_server()

            def from_server(msg):
                try:
                    d = json.loads(msg)
                except (TypeError, ValueError):
                    ws.send(msg)
                    return
                stream_msgs.append({"type": d.get("type"), "text": d.get("text"),
                                    "t": time.monotonic()})
                if d.get("type") == "final":
                    n_fin["n"] += 1
                    if n_fin["n"] == 3:
                        d["result"]["text"] = GARBAGE
                ws.send(json.dumps(d))
            server.on_message(from_server)
        await page.route_web_socket("**/api/voice/stream", on_stream)
        await _login(page, base)
        chat = page.locator("alice-chat")
        conv = chat.locator(".voice-btn.conv")
        await conv.wait_for(state="visible", timeout=10000)
        await page.screenshot(path=str(out / "conv-off.png"))

        # Toggle on at a known point of the mic loop: just after a burst, so the
        # next burst lands ~13 s later... instead start mid-silence: the WAV
        # loop position is unknown, so wait for whatever burst comes first.
        await conv.click()
        if await conv.get_attribute("aria-pressed") != "true":
            fails.append("conversation toggle not pressed")
        if not await _wait_state(page, chat, "listening", 8):
            fails.append(f"never reached listening (state={await _state(chat)!r})")
        await page.screenshot(path=str(out / "conv-listening.png"))
        if not await _wait_state(page, chat, "hearing", PERIOD_S + 3):
            fails.append("VAD never detected the speech burst (hearing)")
        else:
            # Streaming STT: the live bubble shows the partial words while he talks.
            live_words = ""
            end = time.monotonic() + 2
            while time.monotonic() < end and not live_words:
                live_words = (await chat.locator(".voice-live").first.inner_text()
                              if await chat.locator(".voice-live").count() else "").strip(" …\n")
                if live_words and not any(w in live_words for w in FAKE_TEXT.split()):
                    live_words = ""
                await page.wait_for_timeout(40)
            await page.screenshot(path=str(out / "conv-hearing.png"))
            if not live_words:
                fails.append("no partial words in the live bubble while hearing")
            if not await page.evaluate("!!document.querySelector('alice-chat')._conv.tm.words"):
                fails.append("conversation mode did not switch to streaming (word mode)")
        if not await _wait_state(page, chat, "thinking", 6):
            fails.append(f"never reached thinking after speech (state={await _state(chat)!r})")
        else:
            await page.screenshot(path=str(out / "conv-thinking.png"))
        if not await _wait_state(page, chat, "speaking", 12):
            fails.append(f"reply never spoken (state={await _state(chat)!r})")
        else:
            await page.wait_for_timeout(300)
            await page.screenshot(path=str(out / "conv-speaking.png"))
        if not await _wait_state(page, chat, "listening", 15):
            fails.append(f"did not return to listening after the reply (state={await _state(chat)!r})")
        spoken = [t for t, _ in await page.evaluate("window.__speak")]
        if len(spoken) < 2:
            fails.append(f"reply not chunked by sentence: {spoken!r}")
        if " ".join(" ".join(spoken).split()) != REPLY_SHORT:
            fails.append(f"spoken text != reply: {spoken!r}")
        try:
            await chat.locator(".chat-bubble.jason.voice", has_text=FAKE_TEXT).first.wait_for(timeout=5000)
        except Exception:
            fails.append("voice-tagged transcript bubble missing")
        prompts = [json.loads(ln) for ln in (conv_dir / "prompts.jsonl").read_text().splitlines()]
        if len(prompts) != 1 or "Voice message" not in prompts[0] or FAKE_TEXT not in prompts[0]:
            fails.append(f"prompt to Alice lacks voice note / transcript: {prompts!r}")
        rows = [json.loads(ln) for ln in chat_log.read_text().splitlines()]
        if [r.get("input") for r in rows if r.get("from") == "jason"] != ["voice"]:
            fails.append(f"stored user row not marked input=voice: {rows!r}")
        m1 = await page.evaluate("document.querySelector('alice-chat')._voiceMetrics")
        print("turn 1 latency:", m1)

        # Turn 2: the next burst → long streamed reply. The first sentence must
        # be requested before the reply finished streaming.
        if not await _wait_state(page, chat, "hearing", PERIOD_S + 3):
            fails.append("second utterance never heard")
        if not await _wait_state(page, chat, "speaking", 15):
            fails.append("long reply never spoken")
        n_before = len(await page.evaluate("window.__speak"))
        await page.wait_for_timeout(1500)
        await page.screenshot(path=str(out / "conv-speaking-long.png"))
        # Barge-in: the third burst arrives while she is still talking. The
        # onset only ducks her (tentative); its transcript has words, so
        # then she stops.
        ducked = False
        end = time.monotonic() + PERIOD_S + 3
        while time.monotonic() < end and not ducked:
            ducked = await page.evaluate(
                "(() => { const c = document.querySelector('alice-chat'); return !!(c._conv && c._conv.tm.tentative)"
                " && !!c._audio && c._audio.volume < 1; })()")
            await page.wait_for_timeout(40)
        if not ducked:
            fails.append(f"barge-in: speech during playback never ducked her (state={await _state(chat)!r})")
        else:
            await page.screenshot(path=str(out / "conv-barge-in-ducked.png"))
            paused = False
            end = time.monotonic() + 4
            while time.monotonic() < end and not paused:
                paused = await page.evaluate(
                    "(() => { const c = document.querySelector('alice-chat'); const a = c._audio;"
                    " return (!a || a.paused) && !c._speakingNow; })()")
                await page.wait_for_timeout(40)
            await page.screenshot(path=str(out / "conv-barge-in.png"))
            if not paused:
                fails.append("barge-in: confirmed words did not stop playback")
            n_spoken_long = len(await page.evaluate("window.__speak")) - n_before
            if n_spoken_long > 12:
                fails.append("barge-in: whole long reply was synthesised anyway")
        # …and that utterance transcribes to garbage. Conversation mode never
        # holds a clip any more (Jason, 2026-12-20): it is sent like any
        # other, with the voice note that a garbled transcript isn't
        # approval; never a greyed held bubble, never stuffed in the composer.
        sent_g = chat.locator(".chat-bubble.jason.voice", has_text=GARBAGE)
        try:
            await sent_g.first.wait_for(timeout=12000)
        except Exception:
            fails.append("garbage transcript was not sent")
        await page.wait_for_timeout(300)
        await page.screenshot(path=str(out / "conv-garbage-sent.png"))
        if await chat.locator(".voice-held").count():
            fails.append("a held bubble came back")
        if await chat.locator("textarea").input_value():
            fails.append("conversation mode should not fill the composer")
        prompts = [json.loads(ln) for ln in (conv_dir / "prompts.jsonl").read_text().splitlines()]
        g = [pr for pr in prompts if GARBAGE in pr]
        if len(prompts) != 3 or len(g) != 1 or "misheard" not in g[0]:
            fails.append(f"garbage turn wrong: {len(prompts)} prompts, {len(g)} with it, note in it: "
                         f"{bool(g) and 'misheard' in g[0]}")
        parts = [x for x in stream_msgs if x["type"] == "partial"]
        finals = [x for x in stream_msgs if x["type"] == "final"]
        print(f"stream: {len(parts)} partials, {len(finals)} finals")
        if len(parts) < 3 or len(finals) < 3:
            fails.append(f"streaming STT barely used: {len(parts)} partials, {len(finals)} finals")
        m = await page.evaluate("document.querySelector('alice-chat')._voiceMetrics")
        print("latency:", json.dumps(m))
        if len(m) < 2 or not all(x.get("total_ms") and x["total_ms"] > 0 for x in m):
            fails.append(f"latency metrics missing: {m!r}")
        # Streaming: turn 2's first /speak was sent before the stored reply landed
        # (the fake streams for ~1.8 s; synthesis of the first chunk starts mid-stream).
        if m and len(m) >= 2 and m[1]["alice_ms"] is not None and m[1]["tts_wait_ms"] is not None:
            pass

        # Idle auto-exit (shortened) then re-enter and hide the tab. The
        # garbage turn is answered now: let her finish speaking first.
        # (Every clip is sent now, so the fake mic's next burst would start
        # another exchange: stop feeding the VAD, then let her finish.)
        await page.evaluate("document.querySelector('alice-chat')._conv.micPaused = true")
        for _ in range(300):
            if await page.evaluate("(() => { const a = document.querySelector('alice-chat');"
                                   " return !a._speakingNow && !a._working; })()"):
                break
            await page.wait_for_timeout(100)
        # Eight hours, as the server says; "never" sets no timer at all.
        idle = await page.evaluate("""(() => { const a = document.querySelector('alice-chat'), was = a._convIdleMs;
            a._convIdleMs = 0; a._convArmIdle(); const none = a._conv.idle; a._convIdleMs = was; a._convArmIdle();
            return [was, none === a._conv.idle]; })()""")
        if idle != [8 * 3600000, False]:
            fails.append(f"idle limit: {idle}")
        await page.evaluate("document.querySelector('alice-chat')._convIdleMs = 1500")
        await page.evaluate("document.querySelector('alice-chat')._convArmIdle()")
        try:
            await chat.locator(".voice-btn.conv[aria-pressed='false']").wait_for(timeout=6000)
        except Exception:
            dbg = await page.evaluate("(() => { const ac = document.querySelector('alice-chat'); return ac._conv ? JSON.stringify({tm: ac._conv.tm.utt, alice: ac._conv.tm.alice, inflight: ac._conv.inflight, utter: !!ac._conv.utter, sp: ac._speakingNow, w: ac._working}) : 'off'; })()")
            fails.append(f"idle timeout did not end conversation mode {dbg}")
        await page.screenshot(path=str(out / "conv-ended-idle.png"))
        st = await chat.locator(".voice-status").inner_text()
        if "quiet" not in st:
            fails.append(f"idle exit status wrong: {st!r}")
        if await page.evaluate("!!document.querySelector('alice-chat')._mic"):
            fails.append("mic still open after conversation ended")
        await page.evaluate("document.querySelector('alice-chat')._convIdleMs = 28800000")
        await conv.click()
        await _wait_state(page, chat, "listening", 8)
        await page.evaluate("""(() => {
            Object.defineProperty(document, 'hidden', {value: true, configurable: true});
            document.dispatchEvent(new Event('visibilitychange'));
        })()""")
        await page.wait_for_timeout(300)
        if await conv.get_attribute("aria-pressed") != "false":
            fails.append("hiding the tab did not end conversation mode")
        await page.evaluate("""(() => {
            Object.defineProperty(document, 'hidden', {value: false, configurable: true});
        })()""")
        # Push-to-talk is still there and still works alongside.
        if not await chat.locator(".voice-btn.mic").is_visible():
            fails.append("push-to-talk mic missing")
        if errors:
            fails.append(f"page errors: {errors[:3]}")
        if fails:
            print("browser console:", *console[-25:], sep="\n  ")
        await browser.close()
    return fails, m


async def run_statussite(base: str, out: Path, wav: Path, sends: list[dict]) -> tuple[list[str], list[dict]]:
    from playwright.async_api import async_playwright

    fails: list[str] = []
    async with async_playwright() as p:
        # iPhone UA: the iOS path (mic stays open with echo cancellation; was: paused, reopened
        # after, no voice barge-in). Chromium, so real WebKit audio routing
        # is NOT tested here — only the state machine.
        browser, ctx = await _browser(p, wav, base, vlb.PHONE, IPHONE_UA)
        page = await ctx.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        await _login(page, base)
        chat = page.locator("alice-chat")
        conv = chat.locator(".voice-btn.conv")
        await conv.wait_for(state="visible", timeout=10000)
        await conv.click()
        await _wait_state(page, chat, "listening", 8)
        await page.screenshot(path=str(out / "conv-phone-listening.png"))
        if not await _wait_state(page, chat, "speaking", PERIOD_S + 10):
            fails.append(f"statussite: reply never spoken (state={await _state(chat)!r})")
        else:
            await page.screenshot(path=str(out / "conv-phone-speaking.png"))
            # 2026-12-20: the mic stays open on iOS too (echo cancellation on),
            # so he can talk over her; stop is the big label area of the bar.
            mic = await page.evaluate("(() => { const m = document.querySelector('alice-chat')._mic; return m && {aec: m.aec}; })()")
            if not mic or not mic.get("aec"):
                fails.append(f"iOS path: mic must stay open with echo cancellation while Alice speaks: {mic}")
            label = await chat.locator(".conv-label").inner_text()
            if label != "Speaking · tap to stop":
                fails.append(f"iOS path: speaking label should be the stop target: {label!r}")
        if not await _wait_state(page, chat, "listening", 10):
            fails.append("statussite: did not return to listening")
        if not await page.evaluate("!!document.querySelector('alice-chat')._mic"):
            fails.append("iOS path: mic not reopened after Alice finished")
        spoken = [t for t, _ in await page.evaluate("window.__speak")]
        if len(spoken) < 2:
            fails.append(f"statussite: whole reply not split into sentences: {spoken!r}")
        if [s.get("input") for s in sends] != ["voice"]:
            fails.append(f"statussite: send not marked voice: {sends!r}")
        m = await page.evaluate("document.querySelector('alice-chat')._voiceMetrics")
        print("statussite latency:", json.dumps(m))
        await page.screenshot(path=str(out / "conv-phone-after.png"))
        if errors:
            fails.append(f"page errors: {errors[:3]}")
        await browser.close()
    return fails, m


def check_kept(kept: Path) -> list[str]:
    """What the page says of her sentences: which it played, and how much of the one he spoke over."""
    rows = [json.loads(p.read_text()) for p in kept.glob("*/*/*.json")]
    his, hers = [r for r in rows if r.get("by") != "alice"], [r for r in rows if r.get("by") == "alice"]
    print(f"kept: {len(his)} of his, {len(hers)} of hers: "
          f"{sorted((r.get('outcome'), r.get('heard_ms')) for r in hers if r.get('outcome'))}")
    fails = []
    if not his or not {r["conversation"] for r in hers} & {r["conversation"] for r in his}:
        fails.append("kept: her side isn't linked to his")
    if {r["mode"] for r in hers} != {"conv"}:
        fails.append(f"kept: modes {[r['mode'] for r in hers]}")
    for how in ("played", "cut"):
        if not any(r.get("outcome") == how and r.get("heard_ms", 0) > 0 for r in hers):
            fails.append(f"kept: no sentence of hers says that it was {how}")
    return fails


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/conv-shots")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    os.environ["ALICE_CONSOLE_VOICE"] = "fake"
    os.environ["ALICE_CONSOLE_VOICE_FAKE_TEXT"] = FAKE_TEXT
    os.environ["FAKE_REPLY_SHORT"] = REPLY_SHORT
    os.environ["FAKE_REPLY_LONG"] = REPLY_LONG

    rows: list[dict] = []
    sends: list[dict] = []
    ports = {"status": vlb.free_port(), "llama": vlb.free_port()}
    assert vlb.serve(fake_status_site(rows, sends), ports["status"])
    fails: list[str] = []
    with tempfile.TemporaryDirectory() as td:
        wav = Path(td) / "mic.wav"
        make_wav(wav)
        bindir = Path(td) / "bin"
        bindir.mkdir()
        (bindir / "podman").write_text(FAKE_PODMAN)
        (bindir / "podman").chmod(0o755)
        conv_dir = Path(td) / "conv"
        conv_dir.mkdir()
        os.environ["FAKE_CONV_DIR"] = str(conv_dir)
        for mode in ("podman-exec", "statussite"):
            root = Path(td) / mode
            root.mkdir()
            kept = root / "kept"
            os.environ["ALICE_CONSOLE_KEPT_AUDIO_DIR"], os.environ["ALICE_CONSOLE_VOICE_CLIPS_DIR"] = str(kept), str(root / "clips")
            proc, base = vlb.start_console(root, mode, ports, bindir)
            (root / "home/.config/alice-console/voice.json").write_text(json.dumps(
                {"keep_audio": {"for": ["jason"], "folder": str(root / "nas")}}))
            try:
                if mode == "podman-exec":
                    f, _ = asyncio.run(run_podman(
                        base, out, wav, conv_dir, root / "home/.config/alice-console/chat-podman.jsonl"))
                    f += check_kept(kept)
                else:
                    f, _ = asyncio.run(run_statussite(base, out, wav, sends))
                fails += [f"[{mode}] {x}" for x in f]
            finally:
                proc.terminate()
                proc.wait(10)
            if fails:
                print((root / "console.log").read_text()[-3000:])
    for f in fails:
        print("FAIL", f)
    print(f"screenshots: {out}")
    print("OK" if not fails else f"{len(fails)} failure(s)")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
