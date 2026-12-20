#!/usr/bin/env python3
"""Playwright pass for table mode + transcript mode — local temp root, fakes only.

Chromium's fake mic plays a generated WAV (a 1.3 s speech-like burst every
8 s). ``/api/voice/transcribe`` is answered by the test (scripted text +
speaker verdicts, incl. a diarized two-voice clip), Alice is a fake
``alice-client`` (podman-exec) or a fake status-site, and the local model is
a fake OpenAI-compatible server (``ALICE_CONSOLE_LLM_PROXY_URL``). No live
Alice, STT, TTS, LLM or GPU.

Checks:
  table mode (D&D 5e, desktop):
    * the mode sheet → Table → game → the table bar; no send per utterance
    * small talk → classifier says no (prefilter), nothing sent
    * a rules question → classifier (fake model) says yes → ONE turn with the
      game framing + the transcript window; the bubble is a collapsible table block
    * "Alice, …" (inside a diarized two-voice clip) → sent at once, no classifier
    * replies are text only by default (no /speak); with read-aloud on, spoken
    * later talk shows in one live "table talk" block, not bubbles
  transcript mode (desktop):
    * lines stream in; a cleanup pass (fake model) writes clean prose, margin
      notes and the rolling summary; raw lines all kept
    * reload → Transcripts → open → resume → Stop & save → final summary + title;
      markdown download has summary + notes + cleaned + raw
  statussite (aimax1 path): a table turn reaches status-site with the framing
  iPhone viewport (390×844, iOS UA): mode sheet, table bar + block, transcript view

    python3 apps/alice-console/scripts/verify_voice_modes.py --out /tmp/modes-shots

Exit 0 = all checks passed.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

from fastapi import FastAPI, Request

sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify_local_backends as vlb  # noqa: E402
import verify_voice_conversation as vvc  # noqa: E402

PERIOD_S = 10.0
RULES_ANSWER = ("Yes. Shield is a reaction you take when you're hit, so you cast it after you "
                "know the attack hits, before damage (PHB p. 275).")
NAME_ANSWER = "Cover and Shield stack: half cover is +2 AC on top of Shield's +5."


def J(text, speaker="jason", display=None, **extra):
    sp = {"speaker": speaker, "display": display or speaker.capitalize(), "score": 0.8, **extra}
    return {"text": text, "bytes": 1, "ms": 5, "speech_s": 1.2, "speaker": sp}


TABLE_SCRIPT = [
    J("okay so I'm moving my rogue behind the pillar"),
    J("can I cast shield after I know the attack hits?", "katie"),
    J("Jason: nice one\nKatie: Alice, does cover stack with shield?", "multiple", "Jason + Katie",
      all_known=True),
    J("rolling for damage now"),
]
TX_SCRIPT = [
    J("uh so the plan is we ship the table mode on friday"),
    J("I will test it on my phone tonight", "katie"),
    J("Jason: sounds good\nKatie: what about the transcript export", "multiple", "Jason + Katie"),
    J("we keep the raw text no matter what"),
    J("this line was heard after the reload"),
]


def fake_llm(calls: list[str]) -> FastAPI:
    app = FastAPI()

    @app.get("/v1/models")
    async def models():
        return {"data": [{"id": "big-model"}, {"id": "swift-fake"}]}

    @app.post("/v1/chat/completions")
    async def completions(req: Request):
        d = await req.json()
        system, user = d["messages"][0]["content"], d["messages"][1]["content"]
        if "tabletop game" in system:
            calls.append("classify")
            last = user.strip().splitlines()[-1].lower()
            content = json.dumps({"rules": "shield" in last or "lethal" in last, "why": "fake"})
        elif "wrap-up" in system:
            calls.append("final")
            content = json.dumps({"title": "Shipping the table mode",
                                  "summary": "- Ship table mode on Friday\n- Katie tests on her phone\n- Raw text is always kept"})
        else:
            calls.append("cleanup")
            raw = user.split("New raw lines to clean:\n", 1)[1].strip().splitlines()
            paras, notes = [], []
            for ln in raw:
                sp, _, text = ln.partition(": ")
                text = text.replace("uh so ", "").strip()
                text = text[:1].upper() + text[1:] + ("" if text.endswith((".", "?")) else ".")
                paras.append(f"**{sp}:** {text}")
                if "I will" in text:
                    notes.append({"kind": "action", "text": f"{sp}: {text}"})
                if "what about" in text.lower():
                    notes.append({"kind": "question", "text": text})
                if "ship" in text.lower():
                    notes.append({"kind": "decision", "text": "Ship table mode Friday"})
            content = json.dumps({"clean": "\n\n".join(paras), "notes": notes,
                                  "summary": f"Release planning ({len(calls)} passes so far)."})
        return {"choices": [{"message": {"content": content}}]}

    return app


INIT_JS = vvc.INIT_JS + """
window.__classify = [];
const _f2 = window.fetch;
window.fetch = function (url, opts) {
  const p = _f2.apply(this, arguments);
  if (String(url).endsWith('/table/classify')) {
    p.then(r => r.clone().json()).then(j => window.__classify.push(j)).catch(() => {});
  }
  return p;
};
"""


async def attr_is(loc, name: str, val: str) -> bool:
    return (await loc.get_attribute(name)) == val


async def count_ge(loc, n: int) -> bool:
    return (await loc.count()) >= n


async def text_has(loc, s: str) -> bool:
    return s in (await loc.inner_text())


async def text_eq(loc, s: str) -> bool:
    return (await loc.inner_text()).strip() == s


async def _until(page, fn, timeout_s: float, step_ms: int = 100) -> bool:
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        try:
            r = fn()
            if asyncio.iscoroutine(r) or isinstance(r, asyncio.Future):
                r = await r
        except Exception:
            r = False
        if r:
            return True
        await page.wait_for_timeout(step_ms)
    return False


async def _browser(p, wav: Path, base: str, viewport, user_agent: str | None = None):
    browser = await p.chromium.launch(headless=True, args=[
        "--no-sandbox", "--disable-dev-shm-usage", "--autoplay-policy=no-user-gesture-required",
        "--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream",
        f"--use-file-for-fake-audio-capture={wav}",
    ])
    kw = {"viewport": viewport}
    if user_agent:
        kw |= {"user_agent": user_agent, "has_touch": True, "is_mobile": True, "device_scale_factor": 2}
    ctx = await browser.new_context(**kw)
    await ctx.grant_permissions(["microphone"], origin=base)
    await ctx.add_init_script(INIT_JS)
    return browser, ctx


async def _scripted(page, script: list[dict], counter: dict) -> None:
    async def on_transcribe(route):
        i = counter["n"]
        counter["n"] += 1
        body = script[i] if i < len(script) else {"text": "", "noise": True, "bytes": 1, "ms": 1}
        await route.fulfill(status=200, content_type="application/json", body=json.dumps(body))
    await page.unroute("**/api/voice/transcribe")
    await page.route("**/api/voice/transcribe", on_transcribe)


def _prompts(conv_dir: Path) -> list[str]:
    f = conv_dir / "prompts.jsonl"
    return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []


async def _open_modes(chat):
    await chat.locator(".voice-btn.modes").click()
    await chat.locator(".msg-sheet-backdrop").wait_for(state="visible", timeout=3000)


async def _shot(page, out: Path, name: str):
    await page.screenshot(path=str(out / f"{name}.png"), full_page=True)


async def _layout_ok(page, chat, label: str, fails: list[str]):
    """Nothing wider than the viewport; the visible bars inside the shell."""
    vw = await page.evaluate("window.innerWidth")
    over = await page.evaluate("""(vw) => {
      const host = document.querySelector('alice-chat');
      const r = host.shadowRoot;
      const bad = [];
      for (const el of r.querySelectorAll('.table-bar, .tx-bar, .tx-chunk, .chat-bubble, .table-live, .composer-row, .tx-seg')) {
        const b = el.getBoundingClientRect();
        if (b.width && (b.right > vw + 1 || b.left < -1)) bad.push(el.className + ' ' + Math.round(b.left) + '..' + Math.round(b.right));
      }
      return bad;
    }""", vw)
    if over:
        fails.append(f"{label}: elements overflow the {vw}px viewport: {over[:4]}")


async def run_table_and_transcript(base: str, out: Path, wav: Path, conv_dir: Path, llm_calls: list[str]) -> list[str]:
    from playwright.async_api import async_playwright

    fails: list[str] = []
    async with async_playwright() as p:
        browser, ctx = await _browser(p, wav, base, {"width": 1280, "height": 860})
        page = await ctx.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        counter = {"n": 0}
        await _scripted(page, TABLE_SCRIPT, counter)
        await vvc._login(page, base)
        chat = page.locator("alice-chat")
        await chat.locator(".voice-btn.modes").wait_for(state="visible", timeout=10000)

        # ── table mode ──
        await _open_modes(chat)
        await _shot(page, out, "modes-sheet-desktop")
        await chat.locator('.sheet-btn[data-action="mode-table"]').click()
        await _shot(page, out, "table-game-picker-desktop")
        await chat.locator('.sheet-btn[data-action="game-dnd5e"]').click()
        bar = chat.locator(".table-bar")
        if not await _until(page, lambda: bar.is_visible(), 3):
            fails.append("table bar not shown")
        if not await _until(page, lambda: attr_is(bar, "data-state", "listening"), 8):
            fails.append(f"table mode never listening ({await bar.get_attribute('data-state')!r})")
        await _shot(page, out, "table-listening-desktop")
        # Clip 1 (small talk): transcribed, classified "no" by the prefilter, nothing sent.
        if not await _until(page, lambda: page.evaluate("window.__classify.length >= 1"), PERIOD_S + 6):
            fails.append("no classifier call after the first line")
        v = await page.evaluate("window.__classify")
        if v and (v[0].get("rules") or v[0].get("via") != "prefilter"):
            fails.append(f"small talk classified as rules: {v[0]}")
        if _prompts(conv_dir):
            fails.append("something was sent to Alice after small talk")
        # Clip 2: a rules question → the fake model says yes → one turn.
        if not await _until(page, lambda: asyncio.sleep(0, len(_prompts(conv_dir)) >= 1), PERIOD_S + 8):
            fails.append("rules question was never sent to Alice")
        pr = _prompts(conv_dir)
        if pr:
            p0 = pr[0]
            for want in ("[table: D&D 5e · rules question]", "rules expert", "Be brief", "cite the rule",
                         "Katie: can I cast shield after I know the attack hits?",
                         "Jason: okay so I'm moving my rogue behind the pillar"):
                if want not in p0:
                    fails.append(f"table prompt missing {want!r}")
            if "Voice message" in p0:
                fails.append("table prompt carries the conversation-mode voice note")
        if "classify" not in llm_calls:
            fails.append("the fake local model was never asked to classify")
        if not await _until(page, lambda: count_ge(chat.locator(".chat-bubble.alice", has_text="Shield is a reaction"), 1), 10):
            fails.append("Alice's rules answer never showed")
        await page.wait_for_timeout(500)
        if await page.evaluate("window.__speak.length"):
            fails.append("table answer was read aloud with read-aloud off (default must be text only)")
        tb = chat.locator(".chat-bubble.table")
        if await tb.count() != 1:
            fails.append(f"expected 1 table bubble, got {await tb.count()}")
        else:
            s = await tb.first.locator("summary").inner_text()
            if "D&D 5e" not in s or "rules question" not in s:
                fails.append(f"table bubble summary: {s!r}")
            if await tb.first.locator(".tl-lines").is_visible():
                fails.append("table bubble transcript not collapsed by default")
            if "(Table mode" in await tb.first.inner_text():
                fails.append("framing note shown in the bubble")
        await _shot(page, out, "table-answered-desktop")
        # Read-aloud on, then clip 3: "Alice, …" inside a two-voice clip → sent at once.
        await bar.locator(".table-tts").click()
        n_cls = len(await page.evaluate("window.__classify"))
        if not await _until(page, lambda: asyncio.sleep(0, len(_prompts(conv_dir)) >= 2), PERIOD_S + 8):
            st = await page.evaluate("""() => { const L = document.querySelector('alice-chat')._listen;
              return L && {asking: L.asking, sentUpto: L.sentUpto, nameWait: L.nameWait, working: document.querySelector('alice-chat')._working,
                lines: L.lines.map(l => [l.speaker, l.text, l.echo])}; }""")
            fails.append(f"'Alice, …' was never sent; state {st}")
        else:
            p1 = _prompts(conv_dir)[1]
            if "[table: D&D 5e · asked by name]" not in p1 or "Katie: Alice, does cover stack with shield?" not in p1 \
                    or "Jason: nice one" not in p1:
                fails.append(f"named prompt wrong: {p1[:300]!r}")
            if len(await page.evaluate("window.__classify")) != n_cls:
                fails.append("classifier ran for a named question")
        if not await _until(page, lambda: page.evaluate("window.__speak.length > 0"), 12):
            fails.append("read-aloud on, but the answer was not spoken")
        # Clip 4: more talk → the live table block (one block, not bubbles).
        live = chat.locator(".table-live")
        if not await _until(page, lambda: live.is_visible(), PERIOD_S + 6):
            fails.append("live table-talk block never showed")
        else:
            t = await live.inner_text()
            if "rolling for damage now" not in t or "1 line " not in t + " ":
                fails.append(f"live block text: {t!r}")
        n_voice = await chat.locator(".chat-bubble.jason.voice").count()
        if n_voice:
            fails.append(f"{n_voice} per-utterance voice bubble(s) in table mode")
        await _layout_ok(page, chat, "table desktop", fails)
        await _shot(page, out, "table-live-desktop")
        await bar.locator(".table-end").click()
        if await bar.is_visible():
            fails.append("End did not close table mode")

        # ── transcript mode ──
        counter["n"] = 0
        await _scripted(page, TX_SCRIPT, counter)
        await _open_modes(chat)
        await chat.locator('.sheet-btn[data-action="mode-transcript"]').click()
        view = chat.locator(".tx-view")
        if not await _until(page, lambda: view.is_visible(), 3):
            fails.append("transcript view not shown")
        if await chat.locator(".chat-composer").is_visible():
            fails.append("chat composer still visible in transcript view")
        await page.wait_for_timeout(1500)
        await _shot(page, out, "transcript-start-desktop")
        if not await _until(page, lambda: count_ge(view.locator(".tx-chunk"), 1), PERIOD_S * 2 + 10):
            fails.append("no cleanup chunk appeared")
        if not await _until(page, lambda: count_ge(view.locator(".tx-note"), 1), PERIOD_S * 2 + 10):
            fails.append("no margin notes appeared")
        if not await _until(page, lambda: counter_ge(counter, 3), PERIOD_S * 2 + 6):
            fails.append("fewer than 3 transcript clips heard")
        await page.wait_for_timeout(PERIOD_S * 1000)
        summ = await view.locator(".tx-summary-body").inner_text()
        if "Release planning" not in summ:
            fails.append(f"rolling summary not shown: {summ!r}")
        await _layout_ok(page, chat, "transcript desktop", fails)
        await _shot(page, out, "transcript-clean-desktop")
        await view.locator('.tx-seg button[data-v="raw"]').click()
        raw_txt = await view.locator(".tx-body").inner_text()
        for want in ("uh so the plan is we ship", "I will test it on my phone tonight", "what about the transcript export"):
            if want not in raw_txt:
                fails.append(f"raw view missing {want!r}")
        await _shot(page, out, "transcript-raw-desktop")
        await view.locator('.tx-seg button[data-v="clean"]').click()

        # Reload mid-session: it's saved server-side; reopen, resume, stop.
        sid = await page.evaluate("document.querySelector('alice-chat')._tx.doc.id")
        n_before = len((await page.evaluate("""async (id) => (await fetch(`/api/voice/transcripts/${id}`)).json()""", sid))["raw"])
        await page.reload()
        await chat.locator(".voice-btn.modes").wait_for(state="visible", timeout=10000)
        await _open_modes(chat)
        await chat.locator('.sheet-btn[data-action="mode-transcripts"]').click()
        item = view.locator(".tx-item").first
        if not await _until(page, lambda: item.is_visible(), 5):
            fails.append("sessions list empty after reload")
        else:
            if "not finished" not in await item.inner_text():
                fails.append("live session not marked unfinished")
            await _shot(page, out, "transcript-sessions-desktop")
            await item.locator("button", has_text="Open").click()
            if not await _until(page, lambda: count_ge(view.locator(".tx-chunk"), 1), 5):
                fails.append("reopened session has no cleaned chunks")
        counter["n"] = 4
        await view.locator(".tx-rec").click()      # Resume
        if not await _until(page, lambda: text_has(view.locator(".tx-body"), "heard after the reload"), PERIOD_S + 8):
            fails.append("resumed recording did not append a line")
        await view.locator(".tx-stop").click()
        if not await _until(page, lambda: text_eq(view.locator(".tx-title"), "Shipping the table mode"), 20):
            fails.append(f"final pass title missing ({await view.locator('.tx-title').inner_text()!r})")
        if "final" not in llm_calls:
            fails.append("no final summary pass")
        md = await page.evaluate("""async (id) => (await fetch(`/api/voice/transcripts/${id}/markdown?download=1`)).text()""", sid)
        for want in ("# Shipping the table mode", "## Summary", "Ship table mode on Friday", "### Action items",
                     "## Transcript (cleaned)", "## Raw transcript", "uh so the plan is we ship",
                     "we keep the raw text no matter what"):
            if want not in md:
                fails.append(f"markdown missing {want!r}")
        (out / "transcript.md").write_text(md)
        doc = await page.evaluate("""async (id) => (await fetch(`/api/voice/transcripts/${id}`)).json()""", sid)
        if len(doc["raw"]) != n_before + 1 or n_before < 4 or doc["status"] != "done":
            fails.append(f"raw lines {len(doc['raw'])} (want {n_before} + 1 resumed), status {doc['status']}")
        texts = [r["text"] for r in doc["raw"]]
        for t in ("uh so the plan is we ship the table mode on friday", "sounds good",
                  "what about the transcript export", "this line was heard after the reload"):
            if t not in texts:
                fails.append(f"raw line lost: {t!r}")
        await _layout_ok(page, chat, "transcript done desktop", fails)
        await _shot(page, out, "transcript-done-desktop")
        if errors:
            fails.append(f"page errors: {errors[:3]}")
        await browser.close()

        # ── iPhone viewport ──
        browser, ctx = await _browser(p, wav, base, {"width": 390, "height": 844}, vvc.IPHONE_UA)
        page = await ctx.new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        counter = {"n": 2}
        await _scripted(page, TABLE_SCRIPT, counter)
        await vvc._login(page, base)
        chat = page.locator("alice-chat")
        await chat.locator(".voice-btn.modes").wait_for(state="visible", timeout=10000)
        await _layout_ok(page, chat, "iphone chat", fails)
        await _open_modes(chat)
        await _shot(page, out, "modes-sheet-iphone")
        await chat.locator('.sheet-btn[data-action="mode-table"]').click()
        await chat.locator('.sheet-btn[data-action="game-other"]').click()
        await chat.locator(".sheet-input").fill("Pathfinder 2e")
        await _shot(page, out, "table-other-iphone")
        await chat.locator('.sheet-btn[data-action="game-start"]').click()
        n0 = len(_prompts(conv_dir))
        if not await _until(page, lambda: asyncio.sleep(0, len(_prompts(conv_dir)) > n0), PERIOD_S + 8):
            fails.append("iphone: named table question not sent")
        elif "[table: Pathfinder 2e · asked by name]" not in _prompts(conv_dir)[-1]:
            fails.append("iphone: free-text game not in the prompt")
        await _until(page, lambda: count_ge(chat.locator(".chat-bubble.alice", has_text="Cover and Shield"), 1), 10)
        await page.wait_for_timeout(PERIOD_S * 1000)
        await _layout_ok(page, chat, "iphone table", fails)
        await _shot(page, out, "table-iphone")
        await chat.locator(".table-bar .table-end").click()
        await _open_modes(chat)
        await chat.locator('.sheet-btn[data-action="mode-transcripts"]').click()
        await chat.locator(".tx-item").first.wait_for(state="visible", timeout=5000)
        await _shot(page, out, "transcript-sessions-iphone")
        await chat.locator(".tx-item").first.locator("button", has_text="Open").click()
        await chat.locator(".tx-chunk").first.wait_for(state="visible", timeout=5000)
        await page.wait_for_timeout(300)
        await _layout_ok(page, chat, "iphone transcript", fails)
        await _shot(page, out, "transcript-iphone")
        if errors:
            fails.append(f"iphone page errors: {errors[:3]}")
        await browser.close()
    return fails


async def counter_ge(counter: dict, n: int) -> bool:
    return counter["n"] >= n


async def run_statussite(base: str, out: Path, wav: Path, sends: list[dict]) -> list[str]:
    from playwright.async_api import async_playwright

    fails: list[str] = []
    async with async_playwright() as p:
        browser, ctx = await _browser(p, wav, base, {"width": 1280, "height": 860})
        page = await ctx.new_page()
        await _scripted(page, [J("Alice, does lethal hits auto wound on a six?")], {"n": 0})
        await vvc._login(page, base)
        chat = page.locator("alice-chat")
        await chat.locator(".voice-btn.modes").wait_for(state="visible", timeout=10000)
        await _open_modes(chat)
        await chat.locator('.sheet-btn[data-action="mode-table"]').click()
        await chat.locator('.sheet-btn[data-action="game-w40k10"]').click()
        if not await _until(page, lambda: asyncio.sleep(0, any("[table:" in str(s.get("text")) for s in sends)), PERIOD_S + 8):
            fails.append("table turn never reached status-site")
        else:
            s = next(s for s in sends if "[table:" in str(s.get("text")))
            if not s["text"].startswith("[table: Warhammer 40k 10th ed · asked by name]\n(Table mode"):
                fails.append(f"status-site text: {s['text'][:120]!r}")
            if s.get("input") == "voice":
                fails.append("table turn marked input=voice")
        await chat.locator(".chat-bubble.table").first.wait_for(state="visible", timeout=5000)
        await _shot(page, out, "table-statussite-desktop")
        await browser.close()
    return fails


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/modes-shots")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    os.environ["ALICE_CONSOLE_VOICE"] = "fake"
    os.environ["FAKE_REPLY_SHORT"] = RULES_ANSWER
    os.environ["FAKE_REPLY_LONG"] = NAME_ANSWER
    rows: list[dict] = []
    sends: list[dict] = []
    llm_calls: list[str] = []
    ports = {"status": vlb.free_port(), "llama": vlb.free_port(), "llm": vlb.free_port()}
    assert vlb.serve(vvc.fake_status_site(rows, sends), ports["status"])
    assert vlb.serve(fake_llm(llm_calls), ports["llm"])
    extra = {"ALICE_CONSOLE_LLM_PROXY_URL": f"http://127.0.0.1:{ports['llm']}"}
    fails: list[str] = []
    with tempfile.TemporaryDirectory() as td:
        wav = Path(td) / "mic.wav"
        vvc.make_wav(wav, seconds=PERIOD_S)
        bindir = Path(td) / "bin"
        bindir.mkdir()
        (bindir / "podman").write_text(vvc.FAKE_PODMAN)
        (bindir / "podman").chmod(0o755)
        conv_dir = Path(td) / "conv"
        conv_dir.mkdir()
        os.environ["FAKE_CONV_DIR"] = str(conv_dir)
        for mode in ("podman-exec", "statussite"):
            root = Path(td) / mode
            root.mkdir()
            proc, base = vlb.start_console(root, mode, ports, bindir, extra)
            try:
                if mode == "podman-exec":
                    f = asyncio.run(run_table_and_transcript(base, out, wav, conv_dir, llm_calls))
                else:
                    f = asyncio.run(run_statussite(base, out, wav, sends))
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
