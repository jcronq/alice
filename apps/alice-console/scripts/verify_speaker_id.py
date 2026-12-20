#!/usr/bin/env python3
"""Playwright pass for speaker identification — fakes only, local temp root.

Console in podman-exec mode with a fake ``alice-client`` that records every
prompt (= Speaking's turn input) and replies. ``ALICE_CONSOLE_VOICE=fake``:
fake STT, and the fake speaker embedder (a spectral fingerprint), so two
Chromium fake mics playing differently pitched speech-like WAVs are two
different people. No live Alice / model / GPU.

  1. "Katie" mic: Config → Voice → Speakers → Enroll Katie (5 prompts,
     record/stop each, Save) → Enrolled; speakers.json is mode 600 and the
     listing carries no embedding.
  2. Katie push-to-talk → sent, chip "Katie (voice)", stored row
     speaker=katie, prompt has "(Speaker: Katie, identified by voice.)".
  3. Katie conversation mode → sends on its own (known voice never blocked).
  4. "Stranger" mic (phone viewport): push-to-talk → still sent, chip
     "unrecognized voice"; conversation mode → greyed bubble, nothing sent
     until "Tap to send", then sent tagged unrecognized.
  5. "+ Add person" Junie with the stranger mic → next push-to-talk is
     "Junie (voice)"; Delete Junie → her card is gone (Jason/Katie stay).

    python3 apps/alice-console/scripts/verify_speaker_id.py --out /tmp/speaker-shots
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import random
import stat
import struct
import sys
import tempfile
import textwrap
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify_local_backends as vlb  # noqa: E402

FAKE_TEXT = "Turn on the porch light, please."  # finished: adaptive end-of-turn mustn't merge
PERIOD_S, SPEECH_AT_S, SPEECH_S = 4.5, 0.6, 3.0
RECORD_S = 4.7  # one enrollment / PTT take always holds a whole burst

FAKE_PODMAN = textwrap.dedent('''\
    #!/usr/bin/env python3
    import json, os, sys, time
    if not ("-p" in sys.argv and "--json" in sys.argv):
        sys.exit(0)
    prompt = sys.stdin.read()
    with open(os.path.join(os.environ["FAKE_CONV_DIR"], "prompts.jsonl"), "a") as f:
        f.write(json.dumps(prompt) + "\\n")
    def out(ev):
        sys.stdout.write(json.dumps(ev) + "\\n"); sys.stdout.flush()
    out({"type": "ack"}); out({"type": "turn_start", "turn_id": "t"})
    time.sleep(0.5)
    out({"type": "reply", "turn_id": "t", "reply_index": 0, "text": "Done."})
    out({"type": "chunk", "text": "Done."}); out({"type": "turn_end"}); out({"type": "done"})
''')


def make_wav(path: Path, f0: float, harmonics: int, rate: int = 48000) -> None:
    """One speech-like burst per loop (voiced harmonics of a gliding pitch,
    syllable envelope) in faint noise."""
    rnd = random.Random(int(f0))
    n = int(rate * PERIOD_S)
    a0, a1 = int(SPEECH_AT_S * rate), int((SPEECH_AT_S + SPEECH_S) * rate)
    frames = bytearray()
    phase = 0.0
    for i in range(n):
        s = rnd.uniform(-1, 1) * 0.002
        if a0 <= i < a1:
            t = (i - a0) / rate
            phase += 2 * math.pi * (f0 * (1 + 0.04 * math.sin(2 * math.pi * 0.7 * t))) / rate
            env = 0.55 + 0.45 * math.sin(2 * math.pi * 4.0 * t) ** 2
            edge = min(1.0, t / 0.03, (SPEECH_S - t) / 0.03)
            s += 0.22 * env * edge * sum(math.sin(k * phase) / k for k in range(1, harmonics + 1))
        frames += struct.pack("<h", int(max(-1, min(1, s)) * 32767))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(frames))


async def _login(page, base):
    await page.goto(f"{base}/login")
    await page.fill("#username", "jason")
    await page.fill("#password", vlb.PASSWORD)
    await page.click('.login-form button[type="submit"]')
    await page.wait_for_selector(".tabs", timeout=10000)


async def _browser(p, wav: Path, base: str, viewport, **kw):
    browser = await p.chromium.launch(headless=True, args=[
        "--no-sandbox", "--disable-dev-shm-usage", "--autoplay-policy=no-user-gesture-required",
        "--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream",
        f"--use-file-for-fake-audio-capture={wav}",
    ])
    ctx = await browser.new_context(viewport=viewport, **kw)
    await ctx.grant_permissions(["microphone"], origin=base)
    page = await ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("dialog", lambda d: asyncio.ensure_future(d.accept()))
    await _login(page, base)
    return browser, page, errors


async def open_speakers(page):
    await page.click('.tab[data-tab="config"]')
    await page.click('.config-section-btn[data-section="voice"]')
    await page.locator(".speaker-card").first.wait_for(timeout=10000)


async def enroll_via_ui(page, name: str, out: Path, shot: str | None = None, start: bool = True) -> None:
    card = page.locator(f'.speaker-card[data-speaker="{name}"]')
    if start:
        await card.locator(".speaker-enroll").click()
    for i in range(5):
        await card.locator(".enroll-rec").click()           # Record
        await card.locator(".enroll-rec.recording").wait_for(timeout=5000)
        if i == 1 and shot:
            await page.screenshot(path=str(out / shot))
        await page.wait_for_timeout(int(RECORD_S * 1000))
        await card.locator(".enroll-rec").click()           # Stop
        try:
            await card.locator(".enroll-step", has_text=f"{i + 1} recorded").wait_for(timeout=5000)
        except Exception:
            err = await card.locator(".enroll-err").all_inner_texts()
            raise RuntimeError(f"enroll {name} clip {i + 1} not recorded: {err}")
    await card.locator(".enroll-save:not([disabled])").click()
    await card.locator(".voice-tag--current", has_text="Enrolled").wait_for(timeout=15000)


async def ptt(page, chat, n_before: int) -> None:
    mic = chat.locator(".voice-btn.mic")
    await mic.click()                         # tap: start
    await page.wait_for_timeout(int(RECORD_S * 1000))
    await mic.click()                         # tap: send
    await chat.locator(".chat-bubble.jason.voice:not(.voice-held)").nth(n_before).wait_for(timeout=15000)


def prompts(conv_dir: Path) -> list[str]:
    p = conv_dir / "prompts.jsonl"
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


async def wait_prompts(conv_dir: Path, n: int, timeout_s: float = 20) -> list[str]:
    for _ in range(int(timeout_s * 10)):
        ps = prompts(conv_dir)
        if len(ps) >= n:
            return ps
        await asyncio.sleep(0.1)
    return prompts(conv_dir)


async def chips(chat) -> list[str]:
    return await chat.locator(".chat-bubble.jason.voice:not(.voice-held) .voice-tag").all_inner_texts()


async def run(base: str, out: Path, katie_wav: Path, stranger_wav: Path, home: Path,
              conv_dir: Path) -> list[str]:
    from playwright.async_api import async_playwright

    fails: list[str] = []
    store = home / ".config/alice-console/speakers.json"
    async with async_playwright() as p:
        # ── Katie ──
        browser, page, errors = await _browser(p, katie_wav, base, {"width": 1280, "height": 900})
        await open_speakers(page)
        await page.screenshot(path=str(out / "speakers-empty.png"))
        await enroll_via_ui(page, "katie", out, shot="speakers-enrolling.png")
        await page.screenshot(path=str(out / "speakers-enrolled.png"))
        if not store.exists() or stat.S_IMODE(store.stat().st_mode) != 0o600:
            fails.append(f"speakers.json missing or not 600: {store}")
        listing = await page.evaluate("fetch('/api/voice/speakers').then(r => r.text())")
        if "embedding" in listing:
            fails.append("speaker listing leaks embeddings")

        await page.click('.tab[data-tab="chat"]')
        chat = page.locator("alice-chat")
        await chat.locator(".voice-btn.mic").wait_for(state="visible", timeout=10000)
        await ptt(page, chat, 0)
        ps = await wait_prompts(conv_dir, 1)
        if not ps or "(Speaker: Katie, identified by voice.)" not in ps[-1]:
            fails.append(f"Katie PTT prompt: {ps[-1:]!r}")
        await page.wait_for_timeout(800)
        c = await chips(chat)
        if c[:1] != ["Katie (voice)"]:
            fails.append(f"Katie PTT chip: {c}")
        rows = [json.loads(x) for x in (home / ".config/alice-console/chat-podman.jsonl").read_text().splitlines()]
        if rows[0].get("speaker") != "katie":
            fails.append(f"stored row: {rows[0]}")
        await page.screenshot(path=str(out / "chat-katie-ptt.png"))

        # "Probably Katie" (a short / unclear clip just under the bar): held,
        # Alice asks "Was that you, Katie?", one tap on "It's Katie" sends + confirms.
        flip = {"on": True}

        async def as_probable(route):
            r = await route.fetch()
            j = await r.json()
            if flip["on"] and j.get("speaker"):
                j["speaker"] = {**j["speaker"], "speaker": "probably:katie", "display": "Katie"}
                flip["on"] = False
            await route.fulfill(status=200, content_type="application/json", body=json.dumps(j))
        speaks: list[str] = []
        page.on("request", lambda rq: speaks.append(json.loads(rq.post_data or "{}").get("text", ""))
                if rq.url.endswith("/api/voice/speak") else None)
        await page.route("**/api/voice/transcribe", as_probable)
        conv = chat.locator(".voice-btn.conv")
        before = len(prompts(conv_dir))
        await conv.click()
        held = chat.locator(".voice-held", has_text="Was that you, Katie?")
        try:
            await held.wait_for(timeout=20000)
        except Exception:
            fails.append("probable voice: no 'Was that you, Katie?' hold")
        await page.wait_for_timeout(1500)
        if "Was that you, Katie?" not in speaks:
            fails.append(f"Alice didn't ask out loud: {speaks}")
        if len(prompts(conv_dir)) != before:
            fails.append("probable voice was sent without a tap")
        await page.screenshot(path=str(out / "chat-probable-held.png"))
        await conv.click()
        await page.unroute("**/api/voice/transcribe")
        if await held.count():
            await held.locator(".held-yes").click()
            ps = await wait_prompts(conv_dir, before + 1)
            if len(ps) <= before:
                fails.append("'It's Katie' didn't send the message")
            if json.loads(store.read_text())["speakers"]["katie"].get("confirmed_clips") != 1:
                fails.append("'It's Katie' didn't add the clip to Katie's voiceprint")

        # Conversation mode: a known voice goes straight through.
        conv = chat.locator(".voice-btn.conv")
        await conv.click()
        ps = await wait_prompts(conv_dir, 2, 25)
        if len(ps) < 2 or "Katie, identified by voice" not in ps[-1]:
            fails.append(f"Katie conversation not auto-sent: {len(ps)} prompts")
        if await chat.locator(".voice-held").count():
            fails.append("known voice was held in conversation mode")
        await conv.click()
        if errors:
            fails.append(f"katie page errors: {errors[:3]}")
        await browser.close()

        # ── Stranger, phone ──
        browser, page, errors = await _browser(p, stranger_wav, base, vlb.PHONE, has_touch=True,
                                               is_mobile=True, device_scale_factor=2)
        chat = page.locator("alice-chat")
        await chat.locator(".voice-btn.mic").wait_for(state="visible", timeout=10000)
        n0 = await chat.locator(".chat-bubble.jason.voice").count()
        before = len(prompts(conv_dir))
        await ptt(page, chat, n0)
        ps = await wait_prompts(conv_dir, before + 1)
        if len(ps) <= before or "unrecognized voice" not in ps[-1]:
            fails.append("stranger PTT not sent tagged unrecognized")
        await page.wait_for_timeout(800)
        c = await chips(chat)
        if c[-1:] != ["unrecognized voice"]:
            fails.append(f"stranger PTT chip: {c}")
        await page.screenshot(path=str(out / "chat-stranger-ptt-phone.png"))

        before = len(prompts(conv_dir))
        # Alice asks "Who's this?" out loud; the answer ("I'm Junie.") names the
        # voice, unconfirmed; after that, that voice's messages go to Speaking
        # tagged "Junie (unconfirmed voice)".
        n_tr = {"n": 0}

        async def intro(route):
            r = await route.fetch()
            j = await r.json()
            n_tr["n"] += 1
            if n_tr["n"] == 2 and not j.get("noise"):
                j["text"] = "I'm Junie."
            await route.fulfill(status=200, content_type="application/json", body=json.dumps(j))
        said: list[str] = []
        page.on("request", lambda rq: said.append(json.loads(rq.post_data or "{}").get("text", ""))
                if rq.url.endswith("/api/voice/speak") else None)
        await page.route("**/api/voice/transcribe", intro)
        conv = chat.locator(".voice-btn.conv")
        await conv.click()
        try:
            await chat.locator(".voice-held .held-send").wait_for(timeout=20000)
        except Exception:
            fails.append("unknown voice in conversation mode: no greyed tap-to-send bubble")
        await page.wait_for_timeout(1500)
        if len(prompts(conv_dir)) != before:
            fails.append("unknown voice in conversation mode was sent without a tap")
        for _ in range(250):
            if "Nice to meet you, Junie." in said and len(prompts(conv_dir)) > before:
                break
            await page.wait_for_timeout(100)
        if "Hi, I don't think we've met. Who's this?" not in said:
            fails.append(f"Alice didn't ask who it was: {said}")
        if "Nice to meet you, Junie." not in said:
            fails.append(f"no reply to the introduction: {said}")
        ps = prompts(conv_dir)[before:]
        if not any("says they're Junie" in pr and "Unconfirmed" in pr for pr in ps):
            fails.append(f"after the intro, no message tagged Junie (unconfirmed): {len(ps)} prompts")
        await page.wait_for_timeout(800)
        c = await chips(chat)
        if "Junie (unconfirmed voice)" not in c:
            fails.append(f"no 'Junie (unconfirmed voice)' chip: {c[-3:]}")
        await page.screenshot(path=str(out / "chat-intro-unconfirmed-phone.png"))
        await page.unroute("**/api/voice/transcribe")
        await conv.click()          # stop conversation mode before tapping the held one
        await page.wait_for_timeout(300)
        op = await chat.locator(".voice-held").evaluate("e => getComputedStyle(e).opacity")
        if float(op) > 0.7:
            fails.append(f"held bubble not greyed: opacity {op}")
        await page.screenshot(path=str(out / "chat-stranger-conv-held-phone.png"))
        before = len(prompts(conv_dir))
        await chat.locator(".voice-held .held-send").first.tap()
        ps = await wait_prompts(conv_dir, before + 1)
        if len(ps) <= before or "unrecognized voice" not in ps[-1]:
            fails.append("tap-to-send didn't send it (tagged unrecognized)")

        # Add a new person (Junie) with the stranger's voice, then delete.
        await open_speakers(page)
        await page.fill(".add-person-name", "Junie")
        await page.click(".add-person-btn")
        await enroll_via_ui(page, "junie", out, start=False)
        await page.screenshot(path=str(out / "speakers-both-phone.png"), full_page=True)
        await page.click('.tab[data-tab="chat"]')
        n0 = await chat.locator(".chat-bubble.jason.voice:not(.voice-held)").count()
        await ptt(page, chat, n0)
        await page.wait_for_timeout(800)
        c = await chips(chat)
        if c[-1:] != ["Junie (voice)"]:
            fails.append(f"after adding Junie, chip: {c}")
        ps = prompts(conv_dir)
        if "(Speaker: Junie, identified by voice.)" not in ps[-1]:
            fails.append("Junie's prompt note missing")
        if json.loads(store.read_text())["speakers"]["junie"]["display"] != "Junie":
            fails.append("Junie's display name not stored")
        await open_speakers(page)
        card = page.locator('.speaker-card[data-speaker="junie"]')
        await card.locator(".speaker-delete").click()
        await card.wait_for(state="detached", timeout=5000)
        if "junie" in json.loads(store.read_text())["speakers"]:
            fails.append("delete left Junie in speakers.json")
        if await page.locator(".speaker-card").count() != 2:
            fails.append("Jason/Katie default cards should remain after deleting Junie")

        # "Who said this?": tap an unrecognized message's chip, name them.
        await page.click('.tab[data-tab="chat"]')
        n0 = await chat.locator(".chat-bubble.jason.voice:not(.voice-held)").count()
        await ptt(page, chat, n0)
        await page.wait_for_timeout(800)
        chip = chat.locator(".chat-bubble.jason.voice:not(.voice-held) .voice-tag.who-btn").last
        if await chip.inner_text() not in ("unrecognized voice", "Junie (unconfirmed voice)"):
            fails.append(f"before relabel, chip: {await chip.inner_text()!r}")
        await chip.tap()
        await chat.locator('.sheet-btn[data-action="who-other"]').tap()
        await chat.locator(".sheet-input").fill("Grandma")
        await chat.locator('.sheet-btn[data-action="who-save"]').tap()
        await page.wait_for_timeout(600)
        chip = chat.locator(".chat-bubble.jason.voice:not(.voice-held) .voice-tag").last
        if await chip.inner_text() != "Grandma (voice) ✓":
            fails.append(f"after relabel, chip: {await chip.inner_text()!r}")
        await page.screenshot(path=str(out / "chat-relabelled-phone.png"))
        if "grandma" not in json.loads(store.read_text())["speakers"]:
            fails.append("relabel didn't add Grandma's voiceprint")
        n0 = await chat.locator(".chat-bubble.jason.voice:not(.voice-held)").count()
        await ptt(page, chat, n0)
        await page.wait_for_timeout(800)
        c = await chips(chat)
        if c[-1:] != ["Grandma (voice)"]:
            fails.append(f"after relabel, next message: {c[-1:]}")
        if errors:
            fails.append(f"stranger page errors: {errors[:3]}")
        await browser.close()
    return fails


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/speaker-shots")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    os.environ["ALICE_CONSOLE_VOICE"] = "fake"
    os.environ["ALICE_CONSOLE_VOICE_FAKE_TEXT"] = FAKE_TEXT
    ports = {"status": vlb.free_port(), "llama": vlb.free_port()}
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        katie, stranger = td / "katie.wav", td / "stranger.wav"
        make_wav(katie, 210, 8)
        make_wav(stranger, 1100, 2)
        bindir = td / "bin"
        bindir.mkdir()
        (bindir / "podman").write_text(FAKE_PODMAN)
        (bindir / "podman").chmod(0o755)
        conv_dir = td / "conv"
        conv_dir.mkdir()
        os.environ["FAKE_CONV_DIR"] = str(conv_dir)
        os.environ["ALICE_CONSOLE_VOICE_CLIPS_DIR"] = str(td / "clips")   # rows get clip ids
        root = td / "console"
        root.mkdir()
        proc, base = vlb.start_console(root, "podman-exec", ports, bindir)
        try:
            fails = asyncio.run(run(base, out, katie, stranger, root / "home", conv_dir))
        finally:
            proc.terminate()
            proc.wait(10)
        log = root / "home/.config/alice-console/speaker-scores.jsonl"
        if log.exists():
            print("score log:", *log.read_text().splitlines()[-4:], sep="\n  ")
    for f in fails:
        print("FAIL", f)
    print(f"screenshots: {out}")
    print("OK" if not fails else f"{len(fails)} failure(s)")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
