#!/usr/bin/env python3
"""Playwright pass for fireside mode — local temp root, fakes only.

Chromium's fake mic plays a speech-like burst every 10 s; the test answers
``/api/voice/transcribe`` with scripted diarized two-voice clips (with
per-line affect), the local model is a fake OpenAI-compatible server, Alice
is a fake ``alice-client`` (podman-exec) whose fake container also answers
the speaking daemon's context route (so Discard's rewind runs end to end).
No live Alice, STT, TTS, LLM, GPU.

Checks (desktop):
  * mode sheet → Fireside → "who's here?" sheet → Start: the bar shows the
    "Mic on · private" pill; read-aloud is ON; the opening turn is sent at once
    (nobody heard yet: names no one, ground rules if both are there) and read aloud
  * clips are posted with mode=fireside; a calm exchange → decider holds,
    nothing is sent; talk shows in one "Your talk · not saved" block
  * a missed bid (+ affect) → decider (fake model) says reflect → ONE turn with
    the framing, talk-time stats, voice summary, reason + window; compact bubble
  * "Alice, …" → sent at once (respond), no decider call
  * Start posts the speech-emotion warm-up (/fireside/warm)
  * Wrap up → closing turn (needs / agreements / next step) → Save / Discard
    sheet → Discard → a confirm naming the 2 other-channel messages the
    rewind also drops (from the daemon's preview) → Discard anyway → the
    session's rows are rewound out of the chat (fake daemon got a rewind
    for the session's first message)
  * a reload mid-session → prominent "Unfinished talk" sheet,
    Discard focused + primary, backdrop tap doesn't dismiss it
iPhone (390×844): setup sheet, listening bar, Save summary → save turn →
  "Keep in chat"; a reload mid-session → the recovery sheet → Discard →
  confirm → rewound.

    python3 apps/alice-console/scripts/verify_fireside_mode.py --out /tmp/fireside-shots

Exit 0 = all checks passed.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
import textwrap
from pathlib import Path

from fastapi import FastAPI, Request

sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify_local_backends as vlb  # noqa: E402
import verify_voice_conversation as vvc  # noqa: E402
import verify_voice_modes as vvm  # noqa: E402
from verify_voice_modes import _until, attr_is, count_ge, _shot, _layout_ok, _prompts  # noqa: E402

PERIOD_S = 10.0


def C(lines: list[tuple[str, str]], affect: list[dict] | None = None) -> dict:
    """A scripted two-voice clip: ``/transcribe``'s answer."""
    text = "\n".join(f"{w}: {t}" for w, t in lines)
    sp = {"speaker": "multiple", "display": " + ".join(dict.fromkeys(w for w, _ in lines)),
          "all_known": True}
    out = {"text": text, "bytes": 1, "ms": 5, "speech_s": 2.4, "speaker": sp}
    if affect:
        out["affect"] = affect
    return out


CALM = {"rms_db": -25, "f0": 150, "f0_range": 4, "rate": 3, "words": 8}
NOISE = {"text": "", "noise": True, "bytes": 1, "ms": 1}
SCRIPT = [
    NOISE,    # heard while the opening is read aloud (echo) — the talk starts after
    C([("Pat", "I think we should plan a game night this month."),
       ("Sam", "That sounds nice. Maybe a Friday?")], [CALM, CALM]),
    C([("Sam", "I feel really alone on weeknights since the new job."),
       ("Pat", "Well, the job pays for the rent.")],
      [{**CALM, "rms_db": -21, "a": 0.6, "v": 0.3}, {**CALM, "rms_db": -20}]),
    C([("Pat", "Okay."), ("Sam", "Alice, what do you think we should do?")], [CALM, CALM]),
    C([("Sam", "We agreed on Fridays and no phones at dinner.")], [CALM]),
]

REPLIES = {
    "open": "Welcome, Pat and Sam. One at a time, speak for yourselves, and I'll mostly listen. "
            "What would each of you like to talk about?",
    "reflect": "Sam, it sounds like weeknights feel lonely. Pat, what do you hear in that?",
    "respond": "Pat and Sam, what would one small step look like this week?",
    "closing": "Sam, you said you need more company on weeknights; Pat, you need the job "
               "to be seen too. You agreed on Fridays. Next step: try one phone-free dinner.",
    "save": "Saved a short summary of what you each need and your Friday plan.",
}

FAKE_PODMAN = textwrap.dedent('''\
    #!/usr/bin/env python3
    import json, os, re, sys, time
    d = os.environ["FAKE_CONV_DIR"]
    if "-c" in sys.argv and any("viewer-chat" in a for a in sys.argv):
        # The speaking daemon's context route (chat rewind): drop from target.
        req = json.loads(sys.stdin.read() or "{}")
        with open(os.path.join(d, "context.jsonl"), "a") as f:
            f.write(json.dumps(req) + "\\n")
        plan = {"display_drop_from": req.get("target"), "resend": True, "target_turn": 0,
                "other_channel_turns_dropped": int(os.environ.get("FAKE_OTHER_TURNS", "2"))}
        sys.stdout.write(json.dumps({"status": 200, "body": {"ok": True, "plan": plan,
                                                            "busy": False}}))
        sys.exit(0)
    if not ("-p" in sys.argv and "--json" in sys.argv):
        sys.exit(0)
    prompt = sys.stdin.read()
    with open(os.path.join(d, "prompts.jsonl"), "a") as f:
        f.write(json.dumps(prompt) + "\\n")
    m = re.match(r"\\[fireside: ([a-z]+)", prompt.split("\\n", 1)[0].split("] ", 1)[-1]) or \\
        re.search(r"\\[fireside: ([a-z]+)", prompt)
    replies = json.loads(os.environ["FAKE_FIRESIDE_REPLIES"])
    final = replies.get(m.group(1) if m else "", "Okay.")
    def out(ev):
        sys.stdout.write(json.dumps(ev) + "\\n"); sys.stdout.flush()
    out({"type": "ack"})
    out({"type": "turn_start", "turn_id": "t"})
    time.sleep(0.8)
    out({"type": "reply", "turn_id": "t", "reply_index": 0, "text": final})
    out({"type": "chunk", "text": final})
    out({"type": "turn_end"})
    out({"type": "done"})
''')


def fake_llm(calls: list[str]) -> FastAPI:
    app = FastAPI()

    @app.get("/v1/models")
    async def models():
        return {"data": [{"id": "swift-fake"}]}

    @app.post("/v1/chat/completions")
    async def completions(req: Request):
        d = await req.json()
        system, user = d["messages"][0]["content"], d["messages"][1]["content"]
        calls.append(user)
        allowed = next((ln for ln in user.splitlines() if ln.startswith("Allowed actions:")), "")
        act = "reflect" if "reflect" in allowed else "deescalate" if "deescalate" in allowed else "hold"
        if "neutral listener" not in system:
            act = "hold"
        return {"choices": [{"message": {"content": json.dumps({"action": act, "why": "fake judgment"})}}]}

    return app


INIT_JS = vvc.INIT_JS + """
window.__decide = [];
window.__tmeta = [];
const _f3 = window.fetch;
window.fetch = function (url, opts) {
  if (String(url).endsWith('/transcribe')) {
    try { const m = opts.body.get('meta'); window.__tmeta.push(JSON.parse(m).mode); } catch (e) {}
  }
  const p = _f3.apply(this, arguments);
  if (String(url).endsWith('/fireside/decide')) {
    p.then(r => r.clone().json()).then(j => window.__decide.push(j)).catch(() => {});
  }
  return p;
};
"""


async def _browser(p, wav, base, viewport, ua=None):
    vvm.INIT_JS = INIT_JS          # the shared launcher adds vvm.INIT_JS
    return await vvm._browser(p, wav, base, viewport, ua)


def _ctx_calls(conv_dir: Path) -> list[dict]:
    f = conv_dir / "context.jsonl"
    return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []


def _rewinds(conv_dir: Path) -> list[dict]:
    return [c for c in _ctx_calls(conv_dir) if c.get("action") == "rewind"]


async def _discard_confirm(chat, page, out, tag, fails):
    """Discard → preview → confirm naming the other-channel messages."""
    btn = chat.locator('.sheet-btn[data-action="fireside-discard-confirm"]')
    if not await _until(page, lambda: btn.is_visible(), 15):
        fails.append(f"{tag}: no Discard confirm")
        return
    warn = (await chat.locator(".sheet-warn").inner_text()).strip()
    if not warn.startswith("2 other messages Alice received during the talk") or "Signal" not in warn:
        fails.append(f"{tag}: confirm text wrong {warn[:160]!r}")
    if not await page.evaluate("document.querySelector('alice-chat').shadowRoot.activeElement?.dataset.action"
                               " === 'fireside-discard-confirm'"):
        fails.append(f"{tag}: confirm button not focused")
    await _layout_ok(page, chat, f"{tag} discard confirm", fails)
    await _shot(page, out, f"fireside-discard-confirm-{tag}")
    await btn.click()


async def _recover_sheet(chat, page, out, tag, fails):
    """The offer after a reload: prominent, Discard default, needs an answer."""
    disc = chat.locator('.sheet-btn[data-action="fireside-discard"]')
    if not await _until(page, lambda: disc.is_visible(), 6):
        fails.append(f"{tag}: no recovery offer after reload mid-session")
        return
    head = (await chat.locator(".sheet-head").inner_text()).strip()
    if head != "Unfinished talk (Pat & Sam)":
        fails.append(f"{tag}: recovery heading wrong {head!r}")
    if "primary" not in (await disc.get_attribute("class") or "") or "recommended" not in await disc.inner_text():
        fails.append(f"{tag}: Discard isn't the recommended default")
    if not await page.evaluate("document.querySelector('alice-chat').shadowRoot.activeElement?.dataset.action"
                               " === 'fireside-discard'"):
        fails.append(f"{tag}: Discard not focused")
    await _layout_ok(page, chat, f"{tag} recover", fails)
    await _shot(page, out, f"fireside-recover-{tag}")
    await chat.locator(".msg-sheet-backdrop").click(position={"x": 5, "y": 5})
    await page.keyboard.press("Escape")
    await page.wait_for_timeout(300)
    if not await disc.is_visible():
        fails.append(f"{tag}: recovery sheet dismissed by a backdrop tap / Escape")


async def _n_prompts(conv_dir, n):
    return len(_prompts(conv_dir)) >= n


async def _value_is(loc, want):
    return await loc.input_value() == want


async def _start(chat, page, out, tag, fails):
    await vvm._open_modes(chat)
    await chat.locator('.sheet-btn[data-action="mode-fireside"]').click()
    a = chat.locator('.sheet-input[data-field="person-a"]')
    if not await _until(page, lambda: _value_is(a, "Pat"), 5):
        fails.append(f"{tag}: names from the local settings not filled in")
    await _shot(page, out, f"fireside-setup-{tag}")
    await chat.locator('.sheet-btn[data-action="fireside-start"]').click()


async def run_desktop(base: str, out: Path, wav: Path, conv_dir: Path, llm_calls: list[str]) -> list[str]:
    from playwright.async_api import async_playwright

    fails: list[str] = []
    async with async_playwright() as p:
        browser, ctx = await _browser(p, wav, base, {"width": 1280, "height": 860})
        page = await ctx.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        warms: list[int] = []
        page.on("response", lambda r: warms.append(r.status)
                if r.url.endswith("/api/voice/fireside/warm") and r.request.method == "POST" else None)
        counter = {"n": 0}
        await vvm._scripted(page, SCRIPT, counter)
        await vvc._login(page, base)
        chat = page.locator("alice-chat")
        await chat.locator(".voice-btn.modes").wait_for(state="visible", timeout=10000)
        await vvm._open_modes(chat)
        if not await chat.locator('.sheet-btn[data-action="mode-fireside"]').is_visible():
            fails.append("no Fireside item in the modes sheet")
        await _shot(page, out, "fireside-modes-sheet-desktop")
        await chat.locator('.sheet-btn[data-action="cancel"]').last.click()
        await _start(chat, page, out, "desktop", fails)
        bar = chat.locator(".table-bar")
        if not await _until(page, lambda: bar.is_visible(), 3):
            fails.append("fireside bar not shown")
        pill = bar.locator(".tb-pill")
        if not await pill.is_visible() or "Mic on" not in await pill.inner_text():
            fails.append("no 'Mic on · private' indicator")
        if not await attr_is(bar.locator(".table-tts"), "aria-pressed", "true"):
            fails.append("read-aloud not on by default")
        if await bar.locator(".table-end").inner_text() != "Wrap up":
            fails.append("end button is not 'Wrap up'")
        # Opening turn at once.
        if not await _until(page, lambda: _n_prompts(conv_dir, 1), 8):
            fails.append("opening turn never sent")
        else:
            p0 = _prompts(conv_dir)[0]
            # Nobody heard yet: the opener names the people on the sheet but assumes neither is here.
            for want in ("[fireside: open]", "sit in while they talk", "Pat and Sam", "don't assume",
                         "ground rules", "without naming anyone", "PRIVATE TALK", "never take sides",
                         "Laughter is an important cue"):
                if want not in p0:
                    fails.append(f"opening prompt missing {want!r}")
        if not await _until(page, lambda: page.evaluate("window.__speak.length > 0"), 12):
            fails.append("opening reply was not read aloud (read-aloud default on)")
        await _until(page, lambda: attr_is(bar, "data-state", "listening"), 10)
        await _shot(page, out, "fireside-listening-desktop")

        # Clip 1: calm → decider holds; nothing sent. (Cooldown after the
        # opening is real; the test shifts the clock instead of waiting 45 s.)
        await page.evaluate("document.querySelector('alice-chat')._listen.lastAskAt = performance.now() - 120000")
        if not await _until(page, lambda: page.evaluate("window.__decide.length >= 1"), PERIOD_S + 8):
            fails.append("decider never ran after the calm exchange")
        d = await page.evaluate("window.__decide")
        if d and d[0].get("action") != "hold":
            fails.append(f"calm exchange not held: {d[0]}")
        if len(_prompts(conv_dir)) != 1:
            fails.append("something was sent after a calm exchange")
        tmeta = await page.evaluate("window.__tmeta")
        if not tmeta or set(tmeta) != {"fireside"}:
            fails.append(f"clips not posted with mode=fireside: {tmeta}")
        live = chat.locator(".table-live")
        if not await live.is_visible() or "not saved" not in await live.inner_text():
            fails.append("no 'Your talk · not saved' block")

        # Clip 2: missed bid → reflect → one turn with stats + voice + reason.
        await page.evaluate("document.querySelector('alice-chat')._listen.lastAskAt = performance.now() - 120000")
        if not await _until(page, lambda: _n_prompts(conv_dir, 2), PERIOD_S + 10):
            fails.append(f"missed bid never reached Alice; decider said {await page.evaluate('window.__decide')}")
        else:
            p1 = _prompts(conv_dir)[1]
            for want in ("[fireside: reflect", "mirror back", "Talk time so far:", "Since you last spoke:",
                         "Why now:", "Sam: I feel really alone on weeknights since the new job.",
                         "Pat: Well, the job pays for the rent."):
                if want not in p1:
                    fails.append(f"reflect prompt missing {want!r}")
            if not any("Allowed actions: hold, reflect" in c for c in llm_calls):
                fails.append("the model wasn't offered reflect")
        if not await _until(page, lambda: count_ge(chat.locator(".chat-bubble.alice", has_text="weeknights feel lonely"), 1), 10):
            fails.append("reflect reply never showed")
        cb = chat.locator(".chat-bubble.fireside")
        if await cb.count() < 2:
            fails.append(f"expected fireside bubbles, got {await cb.count()}")
        else:
            s = await cb.nth(1).locator("summary").inner_text()
            if not s.startswith("Fireside · what she heard"):
                fails.append(f"fireside bubble summary {s!r}")
            if "(Fireside mode" in await cb.nth(1).inner_text():
                fails.append("framing shown in the bubble")
        await _shot(page, out, "fireside-reflect-desktop")

        # Clip 3: "Alice, …" → respond at once, no decider call.
        n_dec = len(await page.evaluate("window.__decide"))
        if not await _until(page, lambda: _n_prompts(conv_dir, 3), PERIOD_S + 10):
            fails.append("'Alice, …' was never sent")
        else:
            p2 = _prompts(conv_dir)[2]
            if "[fireside: respond" not in p2 or "Sam: Alice, what do you think we should do?" not in p2:
                fails.append(f"respond prompt wrong: {p2[:200]!r}")
            if len(await page.evaluate("window.__decide")) != n_dec:
                fails.append("decider ran for a by-name question")
        await _until(page, lambda: count_ge(chat.locator(".chat-bubble.alice", has_text="one small step"), 1), 10)
        # Clip 4 lands, then Wrap up.
        await _until(page, lambda: vvm.counter_ge(counter, 5), PERIOD_S + 6)
        await page.wait_for_timeout(1500)
        await _layout_ok(page, chat, "fireside desktop", fails)
        await _shot(page, out, "fireside-live-desktop")
        n_before = len(_prompts(conv_dir))
        await bar.locator(".table-end").click()
        sheet = chat.locator(".msg-sheet-backdrop")
        if not await _until(page, lambda: chat.locator('.sheet-btn[data-action="fireside-discard"]').is_visible(), 3):
            fails.append("no Save / Discard sheet on wrap up")
        if not await _until(page, lambda: _n_prompts(conv_dir, n_before + 1), 8):
            fails.append("closing turn never sent")
        else:
            pc = _prompts(conv_dir)[-1]
            for want in ("[fireside: closing", "what each of them said they need", "agreements",
                         "suggested next step", "Sam: I feel really alone", "We agreed on Fridays"):
                if want not in pc:
                    fails.append(f"closing prompt missing {want!r}")
        if await bar.is_visible():
            fails.append("bar still shown after wrap up")
        await _until(page, lambda: count_ge(chat.locator(".chat-bubble.alice", has_text="You agreed on Fridays"), 1), 10)
        await _shot(page, out, "fireside-close-sheet-desktop")
        await chat.locator('.sheet-btn[data-action="fireside-discard"]').click()
        await _discard_confirm(chat, page, out, "desktop", fails)
        if not await _until(page, lambda: asyncio.sleep(0, len(_rewinds(conv_dir)) >= 1), 20):
            fails.append("Discard never reached the daemon context route")
        else:
            c0 = _rewinds(conv_dir)[0]
            tgt = c0["rows"][c0["target"]] if c0.get("rows") else {}
            if c0.get("action") != "rewind" or not str(tgt.get("text", "")).startswith("[fireside: open]"):
                fails.append(f"rewind target wrong: {c0.get('action')} {str(tgt)[:120]}")
        if not await _until(page, lambda: page.evaluate(
                "document.querySelector('alice-chat').shadowRoot.querySelectorAll('.chat-bubble.fireside').length === 0"), 10):
            fails.append("fireside rows still in the chat after Discard")
        if await page.evaluate("localStorage.getItem('alice-chat:fireside-open')"):
            fails.append("open-session marker left after Discard")
        await page.wait_for_timeout(500)
        if await sheet.is_visible():
            fails.append("sheet still open after Discard")
        await _shot(page, out, "fireside-discarded-desktop")
        if not warms or any(st != 202 for st in warms):
            fails.append(f"session start /fireside/warm wrong: {warms}")
        # Reload mid-session → the prominent recovery sheet (Keep here).
        await _start(chat, page, out, "desktop-2", fails)
        await _until(page, lambda: page.evaluate("!!localStorage.getItem('alice-chat:fireside-open')"), 8)
        await page.wait_for_timeout(2500)
        await page.reload()
        await chat.locator(".voice-btn.modes").wait_for(state="visible", timeout=10000)
        await _recover_sheet(chat, page, out, "desktop", fails)
        await chat.locator('.sheet-btn[data-action="fireside-keep"]').click()
        if await page.evaluate("localStorage.getItem('alice-chat:fireside-open')"):
            fails.append("open-session marker left after Keep (recovery)")
        if errors:
            fails.append(f"page errors: {errors[:3]}")
        await browser.close()

        # ── iPhone: Save summary, then reload-recovery ──
        browser, ctx = await _browser(p, wav, base, {"width": 390, "height": 844}, vvc.IPHONE_UA)
        page = await ctx.new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        counter = {"n": 4}
        await vvm._scripted(page, SCRIPT, counter)
        await vvc._login(page, base)
        chat = page.locator("alice-chat")
        await chat.locator(".voice-btn.modes").wait_for(state="visible", timeout=10000)
        n0 = len(_prompts(conv_dir))
        await _start(chat, page, out, "iphone", fails)
        bar = chat.locator(".table-bar")
        await _until(page, lambda: _n_prompts(conv_dir, n0 + 1), 8)
        await _until(page, lambda: count_ge(chat.locator(".chat-bubble.alice", has_text="Welcome, Pat"), 1), 10)
        await _until(page, lambda: vvm.counter_ge(counter, 5), PERIOD_S * 2 + 6)
        await page.wait_for_timeout(1000)
        await _layout_ok(page, chat, "iphone fireside", fails)
        await _shot(page, out, "fireside-listening-iphone")
        await bar.locator(".table-end").click()
        await _until(page, lambda: _n_prompts(conv_dir, n0 + 2), 8)
        await _until(page, lambda: chat.locator('.sheet-btn[data-action="fireside-save"]').is_visible(), 3)
        await _shot(page, out, "fireside-close-sheet-iphone")
        await chat.locator('.sheet-btn[data-action="fireside-save"]').click()
        if not await _until(page, lambda: chat.locator('.sheet-btn[data-action="fireside-keep"]').is_visible(), 25):
            fails.append("iphone: no 'Keep in chat' after saving")
        ps = _prompts(conv_dir)[-1]
        if "[fireside: save" not in ps or "explicitly asked to save" not in ps:
            fails.append(f"iphone: save prompt wrong {ps[:160]!r}")
        await _shot(page, out, "fireside-saved-iphone")
        await chat.locator('.sheet-btn[data-action="fireside-keep"]').click()
        if await chat.locator(".chat-bubble.fireside").count() < 2:
            fails.append("iphone: kept session's rows missing")
        if await page.evaluate("localStorage.getItem('alice-chat:fireside-open')"):
            fails.append("iphone: open-session marker left after Keep")
        # Reload mid-session → offered to discard it.
        await _start(chat, page, out, "iphone-2", fails)
        await _until(page, lambda: page.evaluate("!!localStorage.getItem('alice-chat:fireside-open')"), 8)
        await page.wait_for_timeout(2500)
        await page.reload()
        await chat.locator(".voice-btn.modes").wait_for(state="visible", timeout=10000)
        await _recover_sheet(chat, page, out, "iphone", fails)
        n_rw = len(_rewinds(conv_dir))
        await chat.locator('.sheet-btn[data-action="fireside-discard"]').click()
        await _discard_confirm(chat, page, out, "iphone", fails)
        if not await _until(page, lambda: asyncio.sleep(0, len(_rewinds(conv_dir)) > n_rw), 20):
            fails.append("iphone: recovery Discard never rewound")
        if not await _until(page, lambda: page.evaluate(
                "!localStorage.getItem('alice-chat:fireside-open')"), 10):
            fails.append("iphone: open-session marker left after recovery Discard")
        await _shot(page, out, "fireside-recover-discarded-iphone")
        if errors:
            fails.append(f"iphone page errors: {errors[:3]}")
        await browser.close()
    return fails


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/fireside-shots")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    os.environ["ALICE_CONSOLE_VOICE"] = "fake"
    os.environ["FAKE_FIRESIDE_REPLIES"] = json.dumps(REPLIES)
    llm_calls: list[str] = []
    rows: list[dict] = []
    sends: list[dict] = []
    ports = {"status": vlb.free_port(), "llama": vlb.free_port(), "llm": vlb.free_port()}
    assert vlb.serve(vvc.fake_status_site(rows, sends), ports["status"])
    assert vlb.serve(fake_llm(llm_calls), ports["llm"])
    extra = {"ALICE_CONSOLE_LLM_PROXY_URL": f"http://127.0.0.1:{ports['llm']}",
             "ALICE_CONSOLE_FIRESIDE_NAMES": "Pat,Sam"}
    fails: list[str] = []
    with tempfile.TemporaryDirectory() as td:
        wav = Path(td) / "mic.wav"
        vvc.make_wav(wav, seconds=PERIOD_S)
        bindir = Path(td) / "bin"
        bindir.mkdir()
        (bindir / "podman").write_text(FAKE_PODMAN)
        (bindir / "podman").chmod(0o755)
        conv_dir = Path(td) / "conv"
        conv_dir.mkdir()
        os.environ["FAKE_CONV_DIR"] = str(conv_dir)
        root = Path(td) / "podman-exec"
        root.mkdir()
        proc, base = vlb.start_console(root, "podman-exec", ports, bindir, extra)
        try:
            fails += asyncio.run(run_desktop(base, out, wav, conv_dir, llm_calls))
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
