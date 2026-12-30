#!/usr/bin/env python3
"""Playwright: conversation-mode turn-taking (web_components/alice_chat/src/
turn-machine.js) against the real console, fakes only. VAD-clip path: the
streaming socket is refused, so the page falls back to per-clip /transcribe.

Chromium's fake mic plays a WAV per case (synthetic voiced bursts); every
/transcribe goes to the real console (fake STT) and its response is rewritten
per clip, so the scripted transcript / speaker verdict is what the clip
would give. A fake status-site answers each message after ``think`` seconds
(queued while an earlier turn is still open, like the real one) and can post
an unprompted ``kind: status`` message. No live Alice / STT / TTS / GPU.

  pause_merge     "Yeah, uh" · 1.2 s · "another idea." → ONE message
  unfinished      "...my wife is kind of" · 2.6 s · "Distant and cold." → ONE
                  message (a trailing-off clip waits ~3 s; it went out as two
                  messages 6 s apart on 2026-12-20)
  capture_order   two clips 1 s apart, the head's STT lands 2 s after the
                  tail's → ONE message, head first
  adds            a 2.8 s pause (window fires, sent), then he carries on while
                  Alice is thinking → that turn is to end (POST /api/chat/cut),
                  what he adds goes out with what is unanswered; the first
                  turn's answer, if it comes all the same, is shown, marked
                  "not read aloud", never spoken; the second one's is
  reply_before_rest  he carries on, THEN her answer to the first turn lands, then
                  he finishes → it is out of date: marked, not spoken; both his
                  messages stay visible and get one answer
  live_draft      the backend streams her answer: she speaks before it is
                  finished, he cuts in, and she is told what he had heard
  baby_cry        7 s of sustained voiced sound over her reply that every clip
                  calls noise (a crying baby) → never stops her, at most one
                  duck, nothing sent (desktop + iPhone UA)
  short_sent      a "too short to identify" clip is sent (no held bubble)
  unknown_sent    an unrecognized voice is sent, labelled
  inherit         a short clip 3 s after a confident one goes out with
                  voice_tokens[{inherit: <that clip>}]
  status_quiet    a status post (worker milestone) during the conversation is
                  shown, never read aloud
  barge_user      he talks over a long spoken reply (loud, sustained) → playback
                  ducks ≤ 500 ms after his speech onset, stops once his clip's
                  transcript has words (≤ 3 s); that speech is the next message
                  (desktop + iPhone UA)
  barge_noise     a loud voiced burst over her that the server calls noise (kids,
                  TV) → ducked, then restored; she keeps talking, nothing sent
  clatter         a loud broadband burst over her (dropped pan) → the VAD never
                  starts: no duck, no stop, nothing sent
  noise_thinking  sent, then a noise burst while Alice thinks → nothing is cut off;
                  her answer to the first turn is spoken
  echo_quiet      the same, but the burst is quiet like Alice's own voice leaking
                  past the canceller → no barge-in, nothing sent (desktop + iPhone UA)
  squeal_gap      "Yeah, uh" · a squeal in the pause → the squeal (server: noise)
                  neither joins nor becomes a message
  still           "Let me look.", then a tool for 12 s → "Still looking." is heard once,
                  is no message, and what she found follows
  still_over      the same, and he speaks after it → she isn't told he heard it, no more of it
  end_undo        End → "Conversation ended · Undo" toast, Undo resumes; no confirm

    python3 apps/alice-console/scripts/verify_turn_taking.py --out /tmp/turn-shots [--cases a,b-iphone]

``--list`` names the runs (a case in IPHONE_TOO has a second one, ``<case>-iphone``).
Each is on its own and takes about 25 s, all but a few of them waiting, so the
test runs them side by side.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
import time
import wave
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify_local_backends as vlb  # noqa: E402

PERIOD_S = 22.0
IPHONE_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 "
             "(KHTML, like Gecko) Version/18.1 Mobile/15E148 Safari/604.1")
LONG_REPLY = " ".join(f"Sentence number {i} of a long spoken answer that keeps going for a while." for i in range(1, 9))
ECHO_GAIN = 0.012     # ≈ -50 dBFS: her voice leaking past the canceller
STATE = {"think": 30.0, "reply": "Okay.", "gen": 0, "draft": "", "look": 0.0}
CUTS: list[dict] = []

# name: (bursts [(at, len, gain)], per-clip [(text, speaker|None, delay_s)], think_s, reply, iphone)
CASES: dict[str, dict] = {
    "pause_merge": dict(bursts=[(1.0, 1.0, 1), (3.2, 1.4, 1)],
                        clips=[("Yeah, uh", None, 0), ("another idea for the lights.", None, 0)]),
    "unfinished": dict(bursts=[(1.0, 1.4, 1), (5.0, 1.2, 1)],
                       clips=[("I think my wife is kind of", None, 0), ("Distant and cold.", None, 0)]),
    "capture_order": dict(bursts=[(1.0, 1.4, 1), (3.4, 1.2, 1)],
                          clips=[("Yes, it was. But when you get these um", None, 2.0),
                                 ("you realise it's late.", None, 0)]),
    "adds": dict(bursts=[(1.0, 1.4, 1), (5.3, 1.4, 1)], think=6.0,
                      clips=[("Tell me about the trip.", None, 0), ("Especially the hotel.", None, 0)]),
    "short_sent": dict(bursts=[(1.0, 0.8, 1)], clips=[("Yes please.", {"speaker": "short", "speech_s": 0.6}, 0)]),
    "unknown_sent": dict(bursts=[(1.0, 1.6, 1)],
                         clips=[("Turn off the lights.", {"speaker": "unknown", "score": 0.3}, 0)]),
    "inherit": dict(bursts=[(1.0, 2.4, 1), (6.6, 0.7, 1)], think=0.3,
                    clips=[("Can you add milk to the list?", {"speaker": "jason", "score": 0.8}, 0),
                           ("Butter too.", {"speaker": "short", "speech_s": 0.5}, 0)]),
    "status_quiet": dict(bursts=[(1.0, 1.4, 1)], think=0.5, status_at=5.0,
                         clips=[("What's the weather?", None, 0)]),
    "barge_user": dict(bursts=[(1.0, 1.4, 1), (7.5, 1.6, 1)], think=0.5, reply=LONG_REPLY,
                       clips=[("Read me something long.", None, 0), ("Stop, that's enough.", None, 0)]),
    "barge_noise": dict(bursts=[(1.0, 1.4, 1), (7.5, 1.0, 1)], think=0.5, reply=LONG_REPLY,
                        clips=[("Read me something long.", None, 0), (None, None, 0)]),
    "clatter": dict(bursts=[(1.0, 1.4, 1), (7.5, 0.8, 1, "clatter")], think=0.5, reply=LONG_REPLY,
                    clips=[("Read me something long.", None, 0), ("CLATTER", None, 0)]),
    "noise_thinking": dict(bursts=[(1.0, 1.4, 1), (5.3, 1.0, 1)], think=6.0,
                           clips=[("Tell me about the trip.", None, 0), (None, None, 0)]),
    "echo_quiet": dict(bursts=[(1.0, 1.4, 1), (7.5, 1.6, ECHO_GAIN)], think=0.5, reply=LONG_REPLY,
                       clips=[("Read me something long.", None, 0), ("ECHO", None, 0)]),
    "squeal_gap": dict(bursts=[(1.0, 1.0, 1), (2.9, 0.6, 1, "squeal")],
                       clips=[("Yeah, uh", None, 0), ("Yeah, yeah, yeah.", None, 0)]),
    "live_draft": dict(bursts=[(1.0, 1.4, 1), (9.0, 1.6, 1)], think=1.0, draft=LONG_REPLY,
                       clips=[("Read me something long.", None, 0), ("No, something shorter please.", None, 0)]),
    "reply_before_rest": dict(bursts=[(1.0, 1.4, 1), (5.3, 4.0, 1)], think=3.6,
                              clips=[("Tell me about the trip.", None, 0), ("And especially", None, 0),
                                     ("the hotel please.", None, 0)]),
    "baby_cry": dict(bursts=[(1.0, 1.4, 1), (7.5, 7.0, 1)], think=0.5, reply=LONG_REPLY,
                     clips=[("Read me something long.", None, 0)] + [(None, None, 0)] * 10),
    "still": dict(bursts=[(1.0, 1.4, 1)], think=0.5, look=12.0, clips=[("What were the three points?", None, 0)]),
    "still_over": dict(bursts=[(1.0, 1.4, 1), (17.0, 1.2, 1)], think=0.5, look=60.0,
                       clips=[("What were the three points?", None, 0), ("Never mind.", None, 0)]),
    "end_undo": dict(bursts=[], clips=[]),
}
IPHONE_TOO = {"barge_user", "barge_noise", "echo_quiet", "adds", "reply_before_rest", "baby_cry"}
RUNS = [n + tail for n in CASES for tail in (("", "-iphone") if n in IPHONE_TOO else ("",))]


def make_wav(path: Path, bursts: list[tuple[float, float, float]], rate: int = 48000) -> None:
    import numpy as np  # noqa: PLC0415

    rng = np.random.default_rng(7)
    t_abs = np.arange(int(rate * PERIOD_S)) / rate
    s = rng.uniform(-1, 1, len(t_abs)) * 0.002
    for at, ln, gain, *kind in bursts:
        now = (at <= t_abs) & (t_abs < at + ln)
        t = t_abs[now] - at
        edge = np.minimum(1.0, np.minimum(t, ln - t) / 0.03)
        if kind and kind[0] == "clatter":    # broadband crash: loud, but not speech-shaped
            s[now] += 0.35 * edge * np.exp(-3 * t) * rng.uniform(-1, 1, len(t))
        elif kind and kind[0] == "squeal":   # a warbling ~3.4 kHz tone (fake VAD: not speech)
            ph = np.cumsum(2 * np.pi * 3400 * (1 + 0.05 * np.sin(2 * np.pi * 6 * t)) / rate)
            s[now] += 0.25 * edge * np.sin(ph)
        else:
            ph = np.cumsum(2 * np.pi * (140 + 25 * np.sin(2 * np.pi * 0.7 * t)) / rate)
            env = 0.55 + 0.45 * np.sin(2 * np.pi * 4.0 * t) ** 2
            s[now] += 0.22 * gain * env * edge * sum(np.sin(k * ph) / k for k in range(1, 9))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes((np.clip(s, -1, 1) * 32767).astype("<i2").tobytes())


DRAFTS: list[dict] = []      # what the stream has to say, for whoever listens


def fake_status_site(rows: list[dict], sends: list[dict]) -> FastAPI:
    """Replies after STATE["think"] s. A message sent while an earlier one is
    unanswered is stored ``queued`` until that answer lands (status-site
    semantics: Alice ingests it in the next turn)."""
    app = FastAPI()
    pending: list[dict] = []

    def now() -> str:
        return datetime.now(timezone.utc).isoformat()

    @app.get("/api/chat")
    async def get_chat(limit: int = 200):
        return {"messages": rows[-limit:]}

    @app.post("/api/chat")
    async def post_chat(req: Request):
        d = await req.json()
        sends.append({**d, "_t": time.time()})
        row = {"from": "jason", "at": now(), "text": d["text"]}
        for k in ("client_id", "input", "speaker"):
            if d.get(k):
                row[k] = d[k]
        if pending:
            row["queued"] = True
        rows.append(row)
        pending.append(row)

        gen = STATE["gen"]

        async def reply():
            await asyncio.sleep(STATE["think"])
            if gen != STATE["gen"]:       # a previous case's turn: never leaks into the next
                pending.clear()
                return
            if STATE["look"] and not d.get("spoken_over", {}).get("heard") and len(sends) == STATE["n0"] + 1:
                ev = {"type": "chat.draft", "turn_id": "live", "reply_index": 0, "text": "Let me look. "}
                DRAFTS.extend([ev, {"type": "chat.looking", "turn_id": "live", "on": True}])
                await asyncio.sleep(STATE["look"])
                if gen == STATE["gen"]:
                    DRAFTS.extend([{"type": "chat.looking", "turn_id": "live", "on": False},
                                   {**ev, "text": "Let me look. Found it. "}])
                return
            if STATE["draft"] and len(sends) and not d.get("spoken_over"):
                text = STATE["draft"]          # a quarter of a second per sentence, and never finished
                for i in range(1, 9):
                    DRAFTS.append({"type": "chat.draft", "turn_id": "live", "reply_index": 0,
                                   "text": ". ".join(text.split(". ")[:i]) + ". "})
                    await asyncio.sleep(0.25)
                return
            first = d["text"].split("\n")[-1][:80]
            rows.append({"from": "alice", "at": now(), "kind": "reply", "in_reply_to": row["at"],
                         "text": STATE["reply"] if STATE["reply"] != "Okay." else f"Re: {first}"})
            if row in pending:
                pending.remove(row)
            for r in rows:            # the next queued message is ingested now
                if r.get("queued"):
                    r["queued"] = False
                    break
        asyncio.get_running_loop().create_task(reply())
        return {"ok": True}

    @app.get("/api/events")
    async def events():
        async def gen():
            yield b'data: {"type":"snapshot"}\n\n'
            n = len(DRAFTS)
            while True:
                await asyncio.sleep(0.05)
                for ev in DRAFTS[n:]:
                    yield f"data: {json.dumps(ev)}\n\n".encode()
                n = len(DRAFTS)
        return StreamingResponse(gen(), media_type="text/event-stream")

    return app


async def _login(page, base):
    await page.goto(f"{base}/login")
    await page.fill("#username", "jason")
    await page.fill("#password", vlb.PASSWORD)
    await page.click('.login-form button[type="submit"]')
    await page.wait_for_selector("#profileBtn", timeout=10000)


# Records every effect the turn machine asks for, with page time.
INSTRUMENT = """
(async () => {
  await customElements.whenDefined('alice-chat');
  const P = customElements.get('alice-chat').prototype;
  window.__tm = [];
  const eff = P._convEffect;
  P._convEffect = function (c, e) { window.__tm.push({...e, t: performance.now()}); return eff.call(this, c, e); };
  const disp = P._convDispatch;
  P._convDispatch = function (ev) {
    if (ev.type === 'vad_start' || ev.type === 'vad_end' || ev.type === 'tts_started' || ev.type === 'tts_ended')
      window.__tm.push({ev: ev.type, at: ev.at, t: performance.now(), playing: this._speakingNow});
    return disp.call(this, ev);
  };
})();
"""


async def one_case(p, base, out, name, case, wav, rows, sends, iphone=False) -> list[str]:
    tag = name + ("-iphone" if iphone else "")
    fails: list[str] = []
    CUTS.clear()
    STATE.update(look=case.get("look", 0.0), n0=len(sends), draft=case.get("draft", ""), think=case.get("think", 30.0), reply=case.get("reply", "Okay."), gen=STATE["gen"] + 1)
    rows.clear()    # else an earlier case's bubbles, rendered late, are counted as this one's
    browser = await p.chromium.launch(headless=True, args=[
        "--no-sandbox", "--disable-dev-shm-usage", "--autoplay-policy=no-user-gesture-required",
        "--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream",
        f"--use-file-for-fake-audio-capture={wav}"])
    kw = dict(viewport=vlb.PHONE, user_agent=IPHONE_UA, has_touch=True, is_mobile=True) if iphone \
        else dict(viewport={"width": 1280, "height": 860})
    ctx = await browser.new_context(**kw)
    await ctx.grant_permissions(["microphone"], origin=base)
    page = await ctx.new_page()
    await page.add_init_script(INSTRUMENT)
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    clip_n = {"i": 0}
    seen: list[dict] = []
    spoken: list[str] = []
    posts: list[dict] = []

    async def on_transcribe(route):
        r = await route.fetch()
        j = await r.json()
        i = clip_n["i"]
        clip_n["i"] += 1
        if i < len(case["clips"]) and not j.get("noise"):
            text, sp, delay = case["clips"][i]
            if text is None:                       # the server's verdict: noise (kids, TV)
                j["noise"] = True
                text = ""
            j["text"] = text
            j["clip_id"] = f"clip-{i}"
            if sp:
                j["speaker"] = sp
                j["voice_token"] = f"tok-{i}"
            if delay:
                await asyncio.sleep(delay)
        seen.append({"i": i, "text": j.get("text"), "noise": bool(j.get("noise"))})
        await route.fulfill(status=200, content_type="application/json", body=json.dumps(j))

    whole: list[str] = []    # whole messages read aloud (/speakable), vs sentence chunks (/speak)

    async def on_speak(route):
        try:
            t = json.loads(route.request.post_data or "{}").get("text", "")
            (whole if route.request.url.endswith("/speakable") else spoken).append(t)
        except ValueError:
            pass
        await route.continue_()

    async def on_chat(route):
        if route.request.method == "POST":
            try:
                posts.append(json.loads(route.request.post_data or "{}"))
            except ValueError:
                pass
        await route.continue_()

    # These cases script each VAD clip's transcript via /transcribe. Streaming
    # word mode (#1036) transcribes over WS /api/voice/stream instead, where
    # the fake STT turns any sound into words — so the socket is refused and
    # the page runs the VAD-clip fallback these cases describe. Word mode is
    # covered by test_turn_machine_words.py + verify_voice_conversation.py.
    await page.route_web_socket("**/api/voice/stream", lambda ws: ws.close())
    await page.route("**/api/voice/transcribe", on_transcribe)
    await page.route("**/api/voice/speak", on_speak)
    await page.route("**/api/voice/speakable", on_speak)
    await page.route("**/api/chat", on_chat)

    async def on_cut(route):
        CUTS.append(json.loads(route.request.post_data or "{}"))
        await route.continue_()

    await page.route("**/api/chat/cut", on_cut)
    await _login(page, base)
    chat = page.locator("alice-chat")
    conv = chat.locator(".voice-btn.conv")
    await conv.wait_for(state="visible", timeout=10000)
    n0 = len(sends)
    vis0 = await chat.locator(".chat-bubble.jason.voice:not(.superseded):not(.voice-live)").count()
    t0 = time.monotonic()
    await conv.click()

    if name == "end_undo":
        await page.wait_for_timeout(800)
        await chat.locator(".conv-end").click()
        toast = chat.locator(".conv-toast")
        if not await toast.is_visible() or "Undo" not in await toast.inner_text():
            fails.append(f"{tag}: no Undo toast after End")
        if await conv.get_attribute("aria-pressed") != "false":
            fails.append(f"{tag}: End didn't end the mode")
        await page.screenshot(path=str(out / f"turn-{tag}-toast.png"))
        await chat.locator(".conv-undo").click()
        await page.wait_for_timeout(300)
        if await conv.get_attribute("aria-pressed") != "true":
            fails.append(f"{tag}: Undo didn't resume")
        await chat.locator(".conv-end").click()
        await page.wait_for_timeout(4500)
        if await toast.is_visible():
            fails.append(f"{tag}: toast still up after 4.5 s")
        await browser.close()
        return fails + [f"{tag}: page errors {errors[:3]}"] * bool(errors)

    status_posted = False
    while time.monotonic() - t0 < PERIOD_S - 1:
        if case.get("status_at") and not status_posted and time.monotonic() - t0 > case["status_at"]:
            rows.append({"from": "alice", "at": datetime.now(timezone.utc).isoformat(), "kind": "status",
                         "text": "Worker milestone: the build finished."})
            status_posted = True
        await page.wait_for_timeout(100)
    await page.screenshot(path=str(out / f"turn-{tag}.png"))
    tm = await page.evaluate("window.__tm || []")
    got = [s for s in sends[n0:] if s.get("input") == "voice"]
    texts = [s["text"] for s in got]
    held = await chat.locator(".chat-bubble.voice-held").count()
    visible_voice = await chat.locator(".chat-bubble.jason.voice:not(.superseded):not(.voice-live)").count() - vis0
    print(f"  {tag}: sent={texts} spoken={[x[:30] for x in spoken]} transcribes={len(seen)}", flush=True)
    clips = case["clips"]

    def want(cond, msg):
        if not cond:
            fails.append(f"{tag}: {msg} (sent={texts}, spoken={[x[:30] for x in spoken]})")

    if name == "pause_merge":
        want(texts == [f"{clips[0][0]} {clips[1][0]}"], "want one stitched message")
    elif name == "unfinished":
        want(texts == [f"{clips[0][0]} {clips[1][0]}"], "a trailing-off clip must wait for the rest")
    elif name == "capture_order":
        want(texts == [f"{clips[0][0]} {clips[1][0]}"], "clips must be ordered by capture start")
    elif name in ("adds", "reply_before_rest"):
        first, *rest = [c[0] for c in clips]
        want(texts == [first, " ".join(rest)], "want what he said, then what he added, each once")
        want(len(posts) == 2 and posts[1].get("spoken_over", {}).get("before") == [first],
             f"she isn't told what is unanswered: {posts[-1].get('spoken_over')}")
        want([c["client_id"] for c in CUTS] == [posts[0]["client_id"]], f"want the first turn ended, once: {CUTS}")
        want(visible_voice == 2, f"want both of his messages visible, got {visible_voice}")
        # (Its sound may have been fetched while he was still talking.)
        want(sum(e.get("ev") == "tts_started" for e in tm) == 1, "want one answer spoken, to all of it")
        want(any(f"Re: {' '.join(rest)}" in x for x in whole), f"the answer to all of it wasn't spoken: {whole}")
        sup = chat.locator(".chat-bubble.alice.reply-superseded")
        want(await sup.count() == 1 and f"Re: {first}" in await sup.first.inner_text(),
             "the answer that came too late isn't shown and marked")
    elif name == "live_draft":
        want(texts == [c[0] for c in clips], "want both messages")
        want(len(spoken) >= 2 and spoken[0].startswith("Sentence number 1"), "she didn't speak while it was written")
        over = posts[-1].get("spoken_over", {})
        want(over.get("before") == [] and over.get("heard", "").startswith("Sentence number 1")
             and over["heard"].endswith(" …") and "number 8" not in over["heard"], f"what he heard: {over}")
        want(CUTS and CUTS[-1]["heard"] == over.get("heard"), f"the turn wasn't ended with that: {CUTS}")
        want(any("Re: No, something shorter" in x for x in whole), f"the new answer wasn't spoken: {whole}")
    elif name == "still":
        want([x for x in spoken if x] == ["Let me look.", "Still looking.", "Found it."], "want one line, between the two")
        want(texts == [clips[0][0]], "it became a message")
        want(not await chat.locator(".chat-bubble", has_text="Still looking").count(), "it stands in the chat")
    elif name == "still_over":
        want([x for x in spoken if x][:2] == ["Let me look.", "Still looking."] and len(spoken) == 2, "want one line and no more")
        want(texts == [c[0] for c in clips], "want both messages")
        want("Still" not in json.dumps(posts[-1].get("spoken_over", {})), f"she is told: {posts[-1].get('spoken_over')}")
    elif name == "baby_cry":
        want(not any(e.get("do") == "stop_tts" for e in tm), "the crying stopped her")
        want(sum(1 for e in tm if e.get("do") == "duck") <= 1, "ducked more than once")
        want(not CUTS and not any(e.get("do") == "cut" for e in tm), "the crying cut a turn off")
        want(texts == [clips[0][0]], "the crying became a message")
        want(len(spoken) + len(whole) >= 3, f"she stopped reading: {len(spoken)} chunks")
    elif name == "squeal_gap":
        want(texts == [clips[0][0]], "a squeal in the pause must neither merge nor send")
    elif name in ("short_sent", "unknown_sent"):
        want(texts == [clips[0][0]], "want it sent")
        want(held == 0, "a held bubble came back")
    elif name == "inherit":
        want(len(posts) >= 2, "want two sends")
        if len(posts) >= 2:
            want(posts[1].get("voice_tokens") == [{"token": "tok-1", "inherit": "clip-0"}],
                 f"voice_tokens {posts[1].get('voice_tokens')}")
            want(posts[0].get("voice_token") == "tok-0", "first send keeps the single token")
    elif name == "status_quiet":
        want(status_posted, "status post not injected")
        want(not any("Worker milestone" in x for x in whole + spoken), "a status post was read aloud")
        want(any("Re: What's the weather" in x for x in whole), "the reply wasn't read aloud")
    elif name == "barge_user":
        stops = [e for e in tm if e.get("do") == "stop_tts" and e.get("why") == "barge-in"]
        ducks = [e for e in tm if e.get("do") == "duck"]
        starts = [e for e in tm if e.get("ev") == "vad_start" and e.get("playing")]
        want(stops and ducks and starts, "no barge-in")
        if stops and ducks and starts:
            dl = ducks[0]["t"] - starts[0]["at"]
            sl = stops[0]["t"] - starts[0]["at"]
            print(f"  {tag}: barge-in duck {dl:.0f} ms, stop {sl:.0f} ms after speech onset", flush=True)
            want(dl <= 500, f"duck took {dl:.0f} ms (want ≤ 500)")
            want(sl <= 3000, f"confirmed stop took {sl:.0f} ms (want ≤ 3000)")
        want(len(texts) == 2 and texts[1] == clips[1][0], "the barge-in speech must be the next message")
    elif name == "barge_noise":
        want(any(e.get("do") == "duck" for e in tm), "the burst never ducked her")
        want(any(e.get("do") == "unduck" for e in tm), "her volume was never restored")
        want(not any(e.get("do") == "stop_tts" for e in tm), "noise stopped her")
        want(texts == [clips[0][0]], "noise became a message")
        want(len(spoken) + len(whole) >= 3, f"she stopped reading: {len(spoken)} chunks")
    elif name == "clatter":
        want(not any(e.get("ev") == "vad_start" and e.get("playing") for e in tm), "clatter started the VAD")
        want(not any(e.get("do") in ("duck", "stop_tts") for e in tm), "clatter ducked / stopped her")
        want(texts == [clips[0][0]], "clatter became a message")
    elif name == "noise_thinking":
        want(not CUTS and not any(e.get("do") == "cut" for e in tm), "noise cut the turn off")
        want(texts == [clips[0][0]], "noise became a message")
        want(any("Re: Tell me about the trip." in x for x in whole), f"her answer wasn't spoken: {whole}")
    elif name == "echo_quiet":
        want(not any(e.get("do") == "stop_tts" for e in tm), "echo barged in")
        want(texts == [clips[0][0]], "echo became a message")
        want(sum(1 for e in tm if e.get("ev") == "tts_started") >= 1, "never spoke")
    if errors:
        fails.append(f"{tag}: page errors {errors[:3]}")
    await conv.click()
    await browser.close()
    return fails


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/turn-shots")
    ap.add_argument("--cases", default=",".join(RUNS))
    ap.add_argument("--list", action="store_true", help="only print the names for --cases")
    args = ap.parse_args()
    if args.list:
        print("\n".join(RUNS))
        return 0
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    os.environ["ALICE_CONSOLE_VOICE"] = "fake"
    rows: list[dict] = []
    sends: list[dict] = []
    ports = {"status": vlb.free_port(), "llama": vlb.free_port()}
    assert vlb.serve(fake_status_site(rows, sends), ports["status"])
    names = [n for n in args.cases.split(",") if n]
    fails: list[str] = []
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        root = td / "console"
        root.mkdir()
        bindir = td / "bin"
        bindir.mkdir()
        proc, base = vlb.start_console(root, "statussite", ports, bindir)

        async def run() -> list[str]:
            from playwright.async_api import async_playwright

            f: list[str] = []
            async with async_playwright() as p:
                for run_name in names:
                    n = run_name.removesuffix("-iphone")
                    wav = td / f"{n}.wav"
                    if not wav.exists():
                        make_wav(wav, CASES[n]["bursts"])
                    f += await one_case(p, base, out, n, CASES[n], wav, rows, sends, iphone=n != run_name)
            return f
        try:
            fails = asyncio.run(run())
        finally:
            proc.terminate()
            proc.wait(10)
    for f in fails:
        print("FAIL", f)
    print(f"screenshots: {out}")
    print("OK" if not fails else f"{len(fails)} failure(s)")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
