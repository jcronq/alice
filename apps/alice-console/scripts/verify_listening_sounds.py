#!/usr/bin/env python3
"""Playwright: listening sounds (web_components/alice_chat/src/listening-sounds.js) in the real
console, fakes only: a fake microphone, STT, TTS and status site, over the streaming socket.

He says something short, she answers; then he tells a story with a pause in it, and she answers
again. The same conversation six times, side by side, each with a console of its own:

  off    the setting isn't there → nothing is loaded, no sound is made
  on     a hum in the pause, a "hm" or a breath before an answer, all through the page's
         AudioContext; what is sent, the bubbles and the number of interruptions are as in "off"
  news   the second thing said is good news → "oh" before the answer
  ask    …is the same news with a request → no "oh", the "hm" as ever
  other  the second thing said is in somebody else's voice → no sound after that
  short  voice ID only ever says "probably him", and the story pauses after three and a half
         seconds, on "…I was fiddling on" → a hum there too

    python3 apps/alice-console/scripts/verify_listening_sounds.py --out /tmp/listening-shots
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify_local_backends as vlb  # noqa: E402
import verify_turn_taking as vtt  # noqa: E402

MADE = json.loads((vlb.APP_DIR / "assets/listening/sounds.json").read_text())
STORY = "we drove up to the lake with the kids and then we went"
SECOND = {"news": "We found the cat, she was in the attic.", "ask": "We found the cat, so please take the poster down."}
# A short question; then six seconds, a pause of 1.1 s, and the rest.
BURSTS = [(1.0, 1.6, 1), (11.0, 6.0, 1), (18.1, 1.2, 1)]
SHORT = [(1.0, 1.6, 1), (11.0, 3.5, 1), (15.6, 1.2, 1)]
WAV_S = 34.0

WATCH = """
window.__sounds = [];
// As in Safari, where playback closes a microphone that isn't conversation mode's.
if (!navigator.audioSession) Object.defineProperty(navigator, "audioSession", {value: {type: "auto"}, configurable: true});
const _start = AudioBufferSourceNode.prototype.start;
AudioBufferSourceNode.prototype.start = function (...a) {
  window.__sounds.push({t: performance.now(), ms: Math.round(this.buffer.duration * 1000)});
  return _start.apply(this, a);
};
"""


async def talk(p, base: str, out: Path, name: str, wav: Path, rows: list, sends: list) -> dict:
    rows.clear()
    sends.clear()
    vtt.STATE.update(draft="", think=1.6, gen=vtt.STATE["gen"] + 1,
                     reply="That sounds like a lovely long day out there with all of the children, honestly.")
    browser = await p.chromium.launch(headless=True, args=[
        "--no-sandbox", "--disable-dev-shm-usage", "--autoplay-policy=no-user-gesture-required",
        "--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream",
        f"--use-file-for-fake-audio-capture={wav}%noloop"])
    ctx = await browser.new_context(viewport=vlb.PHONE)
    await ctx.grant_permissions(["microphone"], origin=base)
    page = await ctx.new_page()
    await page.add_init_script(vtt.INSTRUMENT + WATCH)
    errors: list[str] = []
    loaded: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("request", lambda r: loaded.append(r.url) if "listening" in r.url else None)
    finals = {"n": 0}

    def on_stream(ws):
        server = ws.connect_to_server()

        def from_server(msg):
            d = json.loads(msg)
            if d.get("type") == "partial" and d.get("text"):
                d["text"] += " and I was fiddling on" if name == "short" else " and"      # he plainly goes on
            if d.get("type") == "final" and d["result"].get("text"):
                finals["n"] += 1
                if finals["n"] > 1 and name in SECOND:
                    d["result"]["text"] = SECOND[name]
                who = "probably:jason" if name == "short" else "katie" if name == "other" and finals["n"] > 1 else "jason"
                d["result"] |= {"speaker": {"speaker": who, "score": .8}, "voice_token": f"tok-{finals['n']}"}
            ws.send(json.dumps(d))
        server.on_message(from_server)
    await page.route_web_socket("**/api/voice/stream", on_stream)
    await vtt._login(page, base)
    chat = page.locator("alice-chat")
    await page.evaluate("""() => { const el = document.querySelector('alice-chat'), f = el._releaseMic; window.__released = 0;
        el._releaseMic = function (...a) { if (this._conv) window.__released += 1; return f.apply(this, a); }; }""")
    await chat.locator(".voice-btn.conv").click()
    await page.wait_for_timeout(17600)
    await page.screenshot(path=str(out / f"listening-{name}-pause.png"))
    await page.wait_for_timeout(10500)
    await page.screenshot(path=str(out / f"listening-{name}-end.png"))
    got = await page.evaluate("""() => { const el = document.querySelector('alice-chat'), c = el._conv; return { released: window.__released,
        sounds: window.__sounds, tm: window.__tm.map(e => ({do: e.do, ev: e.ev, why: e.why, t: e.t})),
        made: c && c.sounds ? c.sounds.played.map(p => ({...p})) : null, off: c && c.sounds ? c.sounds.off : null,
        why: c && c.sounds ? c.sounds.why : null, words: !!(c && c.tm.words)}; }""")
    got |= {"sent": [s["text"] for s in sends], "errors": errors, "loaded": loaded,
            "bubbles": [await b.inner_text() for b in await chat.locator(".chat-bubble .body").all()]}
    await browser.close()
    return got


def judge(r: dict[str, dict]) -> list[str]:
    fails = []
    off, other = r["off"], r["other"]

    def need(ok: bool, what: str) -> None:
        if not ok:
            fails.append(what)

    for n, x in r.items():
        need(not x["errors"], f"{n}: page errors {x['errors']}")
        need(not x["released"], f"{n}: the microphone was closed {x['released']} time(s) during the conversation")
        need(x["words"], f"{n}: not in word mode")
        need(len(x["sent"]) == 2, f"{n}: sent {x['sent']}")
        need(not any(e.get("do") == "stop_tts" for e in x["tm"]), f"{n}: she was interrupted")
    need(not off["sounds"] and off["made"] is None and not any(".js" in u or ".wav" in u for u in off["loaded"]),
         f"off: {off['sounds']} {off['loaded']}")
    for n in ("on", "short"):
        on = r[n]
        kinds = [m["kind"] for m in on["made"] or []]
        need(kinds.count("mm-hm") == 1, f"{n}: no hum in the pause: {kinds} ({on['why']})")
        need(set(kinds) & {"hm", "breath"} != set(), f"{n}: nothing before an answer: {kinds}")
        need(len(on["sounds"]) == len(kinds), f"{n}: made {kinds}, played {on['sounds']}")
        need(on["sent"] == off["sent"], f"{n}: sent something else: {on['sent']} / {off['sent']}")
        need(on["bubbles"] == off["bubbles"], f"{n}: other bubbles: {on['bubbles']} / {off['bubbles']}")
        sends = [e["t"] for e in on["tm"] if e.get("do") == "send"]
        hums = [m["at"] for m in on["made"] or [] if m["kind"] == "mm-hm"]
        need(bool(hums) and len(sends) == 2 and sends[0] < hums[0] < sends[1] - 2500, f"{n}: hum at {hums}, sent at {sends}")
    for n, kind, never in (("news", "oh", "hm"), ("ask", "hm", "oh")):
        x = r[n]
        made = [m["kind"] for m in x["made"] or []]
        need(made.count(kind) == 1 and never not in made, f"{n}: {made} ({x['why']})")
        need(x["sent"][1:] == [SECOND[n]] and x["sent"][0] == off["sent"][0], f"{n}: sent {x['sent']}")
        t = [e["t"] for e in x["tm"] if e.get("do") == "send"]
        need(all(m["at"] > t[-1] for m in x["made"] or [] if m["kind"] == kind), f"{n}: {x['made']}, sent at {t}")
    need(other["off"] == "another voice", f"other: still on ({other['off']})")
    ends = [e["t"] for e in other["tm"] if e.get("do") == "send"]
    need(all(m["at"] < ends[-1] for m in other["made"] or []), f"other: {other['made']} after {ends}")
    return fails


NAMES = ("off", "on", "news", "ask", "other", "short")


def one(name: str, out: Path) -> dict:
    """One of the conversations."""
    os.environ |= {"ALICE_CONSOLE_VOICE": "fake", "ALICE_CONSOLE_VOICE_FAKE_TEXT": STORY}
    rows: list[dict] = []
    sends: list[dict] = []
    ports = {"status": vlb.free_port(), "llama": vlb.free_port()}
    assert vlb.serve(vtt.fake_status_site(rows, sends), ports["status"])
    with tempfile.TemporaryDirectory() as td:
        root, bindir, wav = (Path(td) / x for x in ("console", "bin", "mic.wav"))
        root.mkdir()
        bindir.mkdir()
        vtt.PERIOD_S = WAV_S
        vtt.make_wav(wav, SHORT if name == "short" else BURSTS)
        proc, base = vlb.start_console(root, "statussite", ports, bindir)
        if name != "off":
            (root / "home/.config/alice-console/voice.json").write_text(
                json.dumps({"tts_voice": MADE["voice"], "listening_sounds": {"for": ["jason"]}}))

        async def run() -> dict:
            from playwright.async_api import async_playwright

            async with async_playwright() as p:
                return await talk(p, base, out, name, wav, rows, sends)
        try:
            return asyncio.run(run())
        finally:
            proc.terminate()
            proc.wait(10)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/listening-shots")
    ap.add_argument("--one", choices=NAMES, help="only this conversation; prints what happened, judges nothing")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    if args.one:
        print("RESULT " + json.dumps(one(args.one, out)))
        return 0
    jobs = {n: subprocess.Popen([sys.executable, __file__, "--out", str(out), "--one", n], stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True) for n in NAMES}
    said = {n: job.communicate()[0] for n, job in jobs.items()}
    r = {}
    for n, text in said.items():
        got = [line for line in text.splitlines() if line.startswith("RESULT ")]
        if not got:
            print(f"FAIL {n} ended with {jobs[n].returncode}: {text[-3000:]}")
            return 1
        r[n] = json.loads(got[0].removeprefix("RESULT "))
        print(n, json.dumps({k: r[n][k] for k in ("sent", "made", "off", "why")}))
    fails = judge(r)
    for f in fails:
        print("FAIL", f)
    print("OK" if not fails else f"{len(fails)} failure(s)")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
