#!/usr/bin/env python3
"""Review pages in the console (/review/<slug>), desktop + phone, whole page.

All loopback: this tree's console in front of the REAL status site on a
temporary STATUS_DIR, so an answer writes its surface there and nowhere else.
Checks, per viewport:
  signed out  /review/<slug> asks for sign-in, then lands on that page; the
              API and every file refuse.
  page        summary, question, clips, picture, PDF, technical link; a clip
              plays and seeks (byte ranges); a second clip stops the first; no
              sideways scroll; what he types survives a poll.
  answer      "Ask for changes" without text is refused, with text it makes
              exactly one surface; the page then says so.
  compare     versions of a talk side by side: tapped through, a rejoined piece
              offers only what is left, how they were made stays hidden until he
              picks, picks survive a reload, one answer goes out with all of it.
  each        many files with a verdict each: a tap plays the next, verdicts can
              be changed and survive a reload, kept ones play one after another,
              he can send early and the rest goes out as "not judged"; sound,
              picture and document in one list.
  text        a text called page.txt stands on the page, with a button that
              reads read-aloud.mp3 out; scripts in the text don't run.
  links       a home-network link in the chat and the row on Tasks open the
              page here, Back returns; a home-only address elsewhere is marked.

  python3 apps/alice-console/scripts/verify_review_pages.py --out /tmp/review-shots
  … --item <copy of a review-items/<slug> directory>   show that one as well
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import re
import shutil
import struct
import sys
import tempfile
import threading
import wave
from pathlib import Path

import httpx

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[2] / "src"))
from _nav import open_tab  # noqa: E402
from verify_local_backends import PASSWORD, fake_llama, free_port, serve, start_console  # noqa: E402

KEY = "fake-key"
HOME = "http://192.168.1.20:8095"
VIEWPORTS = (("desktop", 1440, 900, False), ("phone", 390, 844, True))
fails: list[str] = []


def check(ok: object, what: str) -> None:
    print(("ok    " if ok else "FAIL  ") + what, flush=True)
    if not ok:
        fails.append(what)


TALKS = {"question": "Which one feels most like a person?", "scenes": [
    {"id": "s1", "title": "At the door", "intro": "You knock.", "versions": [
        {"label": "A", "method": "Made by hand.", "parts": [{"audio": "line0.wav", "nodes": {
            "n1": {"npc": "\"Who is it?\"", "options": [{"text": "Me.", "to": "n2"}, {"text": "What's that smell?", "to": "n3"}, {"text": "Unanswered", "to": None}]},
            "n2": {"npc": "\"Then come in.\"", "end": True},
            "n3": {"npc": "\"Soup.\"", "rejoin": "n1"}}}]},
        {"label": "B", "method": "Made by machine.", "parts": [{"title": "Day one", "note": "It rains.", "script": [
            {"npc": "\"Yes?\""}, {"you": "It's me.", "others": ["Nobody."]}, {"npc": "\"Oh. You.\""}]}]}]},
    {"id": "s2", "title": "At the gate", "versions": [
        {"label": "A", "method": "Made by machine.", "parts": [{"script": [{"npc": "\"Halt.\""}]}]},
        {"label": "B", "method": "Made by hand.", "parts": [{"script": [{"npc": "\"Stop.\""}]}]}]}]}


def seed(tmp: Path, item: Path | None):
    from PIL import Image
    from status_site import review_items
    from status_site.server import Config, SectionBroadcaster, make_server, section_renderers

    # Never this machine's own tasks and to-dos, not even to read.
    os.environ["ALICE_MIND"] = str(tmp / "nomind")
    for name in ("ALICE_REVIEW_TODOS_PATH", "ALICE_STATE_DB_PATH"):
        os.environ[name] = str(tmp / "nomind" / name)
    cfg = Config(status_dir=tmp / "status", surface_dir=tmp / "surface", upload_dir=tmp / "uploads",
                 key=KEY, port=0, host="127.0.0.1", public_url=HOME)
    cfg.status_dir.mkdir()
    (cfg.status_dir / "pages.json").write_text('[{"slug":"index","title":"Overview"}]')
    files = []
    for n in range(3):
        p = tmp / f"line{n}.wav"
        with wave.open(str(p), "wb") as w:
            w.setparams((1, 2, 16000, 0, "NONE", ""))
            w.writeframes(b"".join(struct.pack("<h", int(6000 * math.sin(i / (6 + n)))) for i in range(16000 * 12)))
        files.append({"path": str(p), "group": "The shopkeeper", "caption": f"Line {n + 1}", "text": f"\"Come in, come in.\" ({n + 1})"})
    Image.new("RGB", (1600, 700), "#335577").save(tmp / "shop.png")
    (tmp / "notes.txt").write_text("Plain notes.\n")
    files += [{"path": str(tmp / "shop.png"), "group": "The shop", "caption": "How it looks now"},
              {"path": str(tmp / "notes.txt"), "group": "The shop"}]
    for tag, *_ in VIEWPORTS:
        review_items.save(cfg.status_dir, f"voice-{tag}", {
            "title": "Hear the shopkeeper", "summary": "The shopkeeper has a new voice. These are three of her lines, as the game plays them.",
            "ask": "Is this her?", "approve_does": "She sounds like this for everybody.",
            "link": f"The game at home={HOME}/game", "technical": ["https://github.com/acme/widgets/pull/12"], "files": files,
        }, new=True)
    (tmp / "talks.txt").write_text(json.dumps(TALKS))
    for tag, *_ in VIEWPORTS:
        review_items.save(cfg.status_dir, f"talks-{tag}", {
            "title": "Two ways to say hello", "summary": "The same short talk, written in two ways. Which one sounds right?",
            "ask": "Pick one for each scene.", "approve_does": "Your picks are sent.",
            "files": [{"path": str(tmp / "talks.txt")}, {"path": str(tmp / "line0.wav")}]}, new=True)
    each = []
    for n in range(1, 7):
        p = tmp / f"hum-{n}.wav"
        with wave.open(str(p), "wb") as w:
            w.setparams((1, 2, 24000, 0, "NONE", ""))
            w.writeframes(b"".join(struct.pack("<h", int(6000 * math.sin(i / (6 + n)))) for i in range(24000 * 4 // 10)))
        each.append({"id": f"h{n}", "name": f"Hum {n}", "group": "Low" if n < 4 else "High", "file": p.name})
    each += [{"id": "p1", "name": "Shop", "group": "Pictures", "file": "shop.png"}, {"id": "d1", "name": "Notes", "group": "Texts", "file": "notes.txt"}]
    (tmp / "each.txt").write_text(json.dumps({"question": "Does this sound like her?", "verdicts": ["Keep", "Robotic", "Not her"], "together": "Keep", "items": each}))
    for tag, *_ in VIEWPORTS:
        review_items.save(cfg.status_dir, f"each-{tag}", {
            "title": "One by one", "summary": "Six short hums, a picture and a text. Say for each what you think of it.",
            "ask": "Tap a verdict for each.", "approve_does": "Your verdicts are sent.",
            "files": [{"path": str(tmp / "each.txt")}, *({"path": str(tmp / e["file"])} for e in each)]}, new=True)
    (tmp / "page.txt").write_text("# The plan\n\nOne **bold** word.\n\n| Ring | Who |\n|---|---|\n| Home | all |\n\n<script>window.bad = 1</script><img src=x onerror='window.bad=1'>\n")
    shutil.copy(tmp / "line0.wav", tmp / "read-aloud.mp3")
    for tag, *_ in VIEWPORTS:
        review_items.save(cfg.status_dir, f"text-{tag}", {
            "title": "A plan to read", "summary": "A longer text. You can read it here, or listen to it instead.",
            "ask": "Is that right?", "approve_does": "It is done like this.",
            "files": [{"path": str(tmp / "page.txt")}, {"path": str(tmp / "read-aloud.mp3")}]}, new=True)
    if item:
        shutil.copytree(item, cfg.status_dir / "review-items" / item.name)
    (cfg.status_dir / ".chat.jsonl").write_text("".join(json.dumps(
        {"id": f"m{i}", "from": "alice", "at": f"2026-01-0{i + 1}T10:00:00+00:00", "text": f"Ready ({tag}): {HOME}/?p=review-voice-{tag}"}) + "\n"
        for i, (tag, *_) in enumerate(VIEWPORTS)))
    srv = make_server(cfg)
    cfg.broadcaster = SectionBroadcaster(section_renderers(cfg), tick_seconds=0.3)
    cfg.broadcaster.start()
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return cfg, srv.server_address[1]


async def sign_in(page) -> None:
    await page.fill("#username", "jason")
    await page.fill("#password", PASSWORD)
    await page.click('.login-form button[type="submit"]')


PLAY = """async (a) => { a.muted = true; await a.play();
  await new Promise(r => setTimeout(r, 900)); const t0 = a.currentTime;
  const to = a.duration * 0.7; a.currentTime = to; await new Promise(r => a.addEventListener("seeked", r, {once: true}));
  await new Promise(r => setTimeout(r, 700));
  return {t0, to, t1: a.currentTime, dur: a.duration, paused: a.paused}; }"""


async def whole_page(page, path: Path) -> None:
    await page.evaluate("document.querySelectorAll('#reviewPage img').forEach(i => { i.loading = 'eager'; })")
    await page.wait_for_timeout(800)
    await page.screenshot(path=str(path), full_page=True)


async def run(base: str, cfg, out: Path, item: str) -> None:
    from playwright.async_api import async_playwright

    surfaces = lambda: list(cfg.surface_dir.glob("*.md")) if cfg.surface_dir.is_dir() else []  # noqa: E731
    async with async_playwright() as p:
        browser = await p.chromium.launch(args=["--no-sandbox"])
        for tag, w, h, phone in VIEWPORTS:
            slug, before = f"voice-{tag}", len(surfaces())
            ctx = await browser.new_context(viewport={"width": w, "height": h}, is_mobile=phone, has_touch=phone,
                                            device_scale_factor=2 if phone else 1)
            page = await ctx.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda e, errors=errors: errors.append(str(e)))
            ranges: list[int] = []
            page.on("response", lambda r, ranges=ranges: ranges.append(r.status) if "/file/" in r.url and r.url.endswith(".wav") else None)

            await page.goto(f"{base}/review/{slug}")
            await page.wait_for_selector("#loginForm")
            check("shopkeeper" not in (await page.content()).lower(), f"{tag}: signed out, the page shows only the sign-in")
            await page.screenshot(path=str(out / f"{tag}-signed-out.png"), full_page=True)
            await sign_in(page)
            await page.wait_for_selector(".review-file audio")
            check(page.url == f"{base}/review/{slug}", f"{tag}: after sign-in he is on the page he wanted ({page.url})")

            text = await page.inner_text("#reviewPage")
            for want in ("Hear the shopkeeper", "three of her lines", "What I need from you", "Is this her?", "Line 3", "Approve", "Ask for changes", "Technical details"):
                check(want in text, f"{tag}: the page shows “{want}”")
            check(await page.locator(".review-file img").evaluate("async i => { i.loading='eager'; await i.decode(); return i.naturalWidth }") == 1600, f"{tag}: the picture loads")
            check("home network only" in await page.locator('[data-testid="review-link"]').evaluate("a => getComputedStyle(a, '::after').content"), f"{tag}: a home-only link is marked")
            check(await page.evaluate("document.documentElement.scrollWidth <= innerWidth"), f"{tag}: no sideways scroll")
            await whole_page(page, out / f"{tag}-review.png")

            text_page = await ctx.new_page()
            await text_page.goto(f"{base}/review/text-{tag}")
            await text_page.wait_for_selector('[data-testid="review-text"] td')
            check(await text_page.inner_text('[data-testid="review-text"] h1') == "The plan" and await text_page.locator("#review-files > *").count() == 0,
                  f"{tag}: the text stands on the page, not as a file to open")
            check(await text_page.evaluate("window.bad === undefined"), f"{tag}: nothing in the text runs")
            check(await text_page.evaluate("document.documentElement.scrollWidth <= innerWidth"), f"{tag}: the text makes no sideways scroll")
            read = text_page.locator('#review-read [data-testid="read-aloud"]')
            await read.click()
            await text_page.wait_for_timeout(1500)
            check(await text_page.locator("body > audio").evaluate("a => a.currentTime") > 0.3 and "Pause" in await read.inner_text(), f"{tag}: Read aloud plays")
            await read.click()
            await text_page.wait_for_timeout(300)   # the label follows the sound
            check(await text_page.locator("body > audio").evaluate("a => a.paused") and "Go on" in await read.inner_text(), f"{tag}: and pauses, to go on later")
            await whole_page(text_page, out / f"{tag}-text.png")
            await text_page.close()

            clips = page.locator(".review-file audio")
            got = await clips.nth(0).evaluate(PLAY)
            check(got["t0"] > 0.2 and got["t1"] > got["to"] and not got["paused"], f"{tag}: a clip plays and seeks {got}")
            check(206 in ranges, f"{tag}: the clips came in byte ranges")
            await clips.nth(1).evaluate("async a => { a.muted = true; await a.play(); }")
            check(await clips.nth(0).evaluate("a => a.paused"), f"{tag}: starting another clip stops the first")

            await page.fill("#reviewNotes", "half a thought")
            await page.wait_for_timeout(5600)   # one poll
            check(await page.input_value("#reviewNotes") == "half a thought" and not await clips.nth(1).evaluate("a => a.paused"),
                  f"{tag}: a poll leaves his text and the clip alone")
            await page.fill("#reviewNotes", "")
            await page.click('[data-testid="review-changes"]')
            check("Write what should change" in await page.inner_text("#review-answer") and len(surfaces()) == before, f"{tag}: changes need words")

            # The link in the chat and the row on Tasks.
            await page.click(".review-back")
            await page.wait_for_selector(f'#reviewList a[href="/review/{slug}"]')
            check(page.url.endswith("/#tasks") and await clips.nth(1).evaluate("a => a.paused"), f"{tag}: back to Tasks, sound off")
            await page.screenshot(path=str(out / f"{tag}-tasks.png"), full_page=True)
            await page.click(f'#reviewList a[href="/review/{slug}"]')
            await page.wait_for_selector(".review-file audio")
            check(page.url == f"{base}/review/{slug}", f"{tag}: the row on Tasks opens the page")
            await page.go_back()
            await page.wait_for_selector('[data-panel="tasks"].active')
            check(page.url.endswith("/#tasks"), f"{tag}: Back returns to Tasks")
            await open_tab(page, "chat")
            link = page.locator("alice-chat").locator(f'a[href="/review/{slug}"]')
            await link.wait_for()
            check(await link.inner_text() == f"{base}/review/{slug}", f"{tag}: the chat shows the console's address, not the home one")
            await page.screenshot(path=str(out / f"{tag}-chat.png"))
            await link.click()
            await page.wait_for_selector(".review-file audio")
            check(page.url == f"{base}/review/{slug}" and len(ctx.pages) == 1, f"{tag}: the link in the chat opens the page")

            await page.fill("#reviewNotes", "slower, please")
            await page.dblclick('[data-testid="review-changes"]')
            await page.wait_for_selector('[data-testid="review-settled"]')
            await page.wait_for_timeout(5600)
            new = surfaces()
            check(len(new) == before + 1 and any("status-review-modify" in s.read_text() and "slower, please" in s.read_text() for s in new),
                  f"{tag}: one answer, one surface")
            check("You asked for changes" in await page.inner_text("#review-ask") and not await page.locator("#reviewNotes").count(), f"{tag}: the page says what he answered")
            await whole_page(page, out / f"{tag}-answered.png")
            await page.reload()
            await page.wait_for_selector('[data-testid="review-settled"]')
            check("slower, please" in await page.inner_text("#review-ask"), f"{tag}: and still does after a reload")

            # Versions of a talk, compared blind.
            before = len(surfaces())
            await page.goto(f"{base}/review/talks-{tag}")
            s1 = page.locator('[data-scene="s1"]')
            await s1.wait_for()
            check("Made by" not in await page.inner_text("#reviewPage") and await page.locator("#picksSend").is_disabled(), f"{tag}: how they were made isn't shown yet")
            check(not await page.locator("text=Unanswered").count(), f"{tag}: an answer without a reply isn't offered")
            await s1.locator(".talk-option", has_text="smell").click()
            check(await s1.locator(".talk-option").all_inner_texts() == ["Me."], f"{tag}: back among the answers, the used one is gone")
            await s1.locator(".talk-option").click()
            check("The talk ends here" in await s1.inner_text(), f"{tag}: the talk ends")
            await s1.locator(".talk-tab", has_text="B").click()
            check("Nobody." in await s1.inner_text() and "Soup" not in await s1.inner_text(), f"{tag}: the other version shows")
            check(await page.evaluate("document.documentElement.scrollWidth <= innerWidth"), f"{tag}: versions: no sideways scroll")
            await whole_page(page, out / f"{tag}-talks.png")
            await s1.locator('[data-pick="A"]').click()
            check("Made by machine." in await s1.inner_text() and "Made by" not in await page.locator('[data-scene="s2"]').inner_text(), f"{tag}: a pick shows how that scene was made, no other")
            await s1.locator('[data-pick="B"]').click()
            await s1.locator("textarea").fill("she sounds tired")
            await page.reload()
            await s1.wait_for()
            check(await s1.locator("textarea").input_value() == "she sounds tired" and "1 of 2" in await page.inner_text("#picksCount"), f"{tag}: picks survive a reload")
            await page.locator('[data-scene="s2"] [data-pick="none"]').click()
            await page.click("#picksSend")
            await page.wait_for_selector('[data-testid="review-settled"]')
            said = [s.read_text() for s in surfaces()]
            check(len(said) == before + 1 and any("At the door: A (Made by hand.), changed after the reveal to B (Made by machine.)" in s and "she sounds tired" in s and "At the gate: can't tell" in s for s in said),
                  f"{tag}: one answer with every pick and remark")
            check("You sent your picks." in await page.inner_text("#review-ask"), f"{tag}: the page says that they were sent")

            # Many files, a verdict each.
            before = len(surfaces())
            await page.goto(f"{base}/review/each-{tag}")
            card = page.locator(".each-card")
            await card.wait_for()
            verdict = lambda v: page.locator(f'[data-verdict="{v}"]')  # noqa: E731
            shows = lambda what: page.wait_for_function("t => document.querySelector('.each-name').textContent.startsWith(t)", arg=what)  # noqa: E731
            # What the player really starts, in order.
            await page.evaluate("""() => { window.heard = []; const a = document.querySelector('.each-card audio');
                a.muted = true; a.addEventListener('playing', () => heard.push(document.querySelector('.each-cell.now')?.textContent || document.querySelector('.each-name').firstChild.textContent)); }""")
            check("8 left" in await card.inner_text() and await page.locator("#picksSend").is_disabled(), f"{tag}: each: all to do, nothing to send yet")
            check(await page.locator(".each-together").is_hidden(), f"{tag}: each: nothing kept, nothing to compare")
            await page.click(".each-play")
            await page.wait_for_function("() => heard.length === 1")
            await page.wait_for_function("() => document.querySelector('.each-play').textContent.includes('Play') && !document.querySelector('.each-play').classList.contains('on')")
            await page.click(".each-play")
            await page.wait_for_function("() => heard.length === 2")
            await page.fill("#each-remark", "nice and warm")
            await verdict("Keep").dblclick()
            await shows("Hum 2")
            await page.wait_for_function("() => heard.length === 3")
            check(await page.evaluate("heard") == ["Hum 1", "Hum 1", "Hum 2"], f"{tag}: each: play, play again, and a verdict plays the next {await page.evaluate('heard')}")
            check("7 left" in await card.inner_text() and not await page.input_value("#each-remark"), f"{tag}: each: a double tap judges one file only")
            check(await page.evaluate("document.documentElement.scrollWidth <= innerWidth"), f"{tag}: each: no sideways scroll")
            await page.wait_for_timeout(400)
            await verdict("Robotic").click()
            await shows("Hum 3")
            await page.reload()
            await card.wait_for()
            check("Hum 3" in await card.inner_text() and "6 left" in await card.inner_text(), f"{tag}: each: goes on where he stopped")
            await page.click("text=← Back")
            await page.click("text=← Back")
            check(await page.input_value("#each-remark") == "nice and warm" and await verdict("Keep").get_attribute("aria-pressed") == "true", f"{tag}: each: his verdict and remark are kept")
            await page.click("text=Next →")
            await page.wait_for_timeout(400)
            await verdict("Keep").click()     # changed his mind about Hum 2
            await shows("Hum 3")
            await page.wait_for_timeout(400)
            await verdict("Not her").click()
            await shows("Hum 4")
            await page.wait_for_timeout(400)
            await verdict("Keep").click()
            await shows("Hum 5")
            await page.click(".each-all summary")
            await page.click('.each-cell[data-id="p1"]')
            await page.wait_for_function("() => document.querySelector('.each-stage img')?.naturalWidth === 1600")
            check(await page.locator(".each-play").count() == 0, f"{tag}: each: a picture shows as a picture")
            await whole_page(page, out / f"{tag}-each-picture.png")
            await verdict("Keep").click()
            await shows("Notes")
            check(await page.locator(".each-stage a").get_attribute("target") == "_blank", f"{tag}: each: a document opens")

            # The kept ones, side by side.
            row = page.locator(".each-together .each-row .review-btn")
            check(await page.locator("[data-choose]").all_inner_texts() == ["Hum 1", "Hum 2", "Hum 4", "Shop"] and await row.is_disabled(), f"{tag}: each: the kept ones can be compared, none chosen yet")
            await page.click('[data-key="all-Low"]')
            await page.click('[data-choose="h4"]')
            await page.click('[data-choose="p1"]')
            check(await page.locator(".each-together img").count() == 1, f"{tag}: each: a chosen picture shows beside the others")
            await page.evaluate("""() => { window.heard = []; const a = document.querySelector('.each-card audio'); a.muted = true;
                a.addEventListener('playing', () => heard.push(document.querySelector('[data-choose].now')?.textContent)); }""")
            await row.click()
            await page.wait_for_function("() => heard.length === 2")
            await whole_page(page, out / f"{tag}-each.png")
            await page.wait_for_function("() => heard.length === 3 && !document.querySelector('[data-choose].now')", timeout=8000)
            check(await page.evaluate("heard") == ["Hum 1", "Hum 2", "Hum 4"], f"{tag}: each: they play one after another {await page.evaluate('heard')}")
            await row.click()
            await row.click()
            await page.wait_for_timeout(1000)
            check(await page.evaluate("heard.length") <= 4 and "Play" in await row.inner_text(), f"{tag}: each: and stop when he says so")
            await page.locator(".each-now button").click()
            await shows("Hum 1")

            note = await page.inner_text("#picksCount")
            check("5 of 8" in note and "other 3 go out as “not judged”" in note, f"{tag}: each: it says what happens to the rest ({note})")
            await page.dblclick("#picksSend")
            await page.wait_for_selector('[data-testid="review-settled"]')
            said = [s.read_text() for s in surfaces()]
            plays = []
            want = ("5 of 8 judged.\nHum 1: Keep. Remark: nice and warm\nHum 2: Keep\nHum 3: Not her\nHum 4: Keep\n"
                    "Hum 5: not judged\nHum 6: not judged\nShop: Keep\nNotes: not judged\n")
            said = [re.sub(r" \(played (\d+) times\)", lambda m: plays.append(int(m[1])) or "", s) for s in said]
            check(len(said) == before + 1 and any(want in s for s in said), f"{tag}: each: one answer, one line for each file")
            check(plays and plays[0] >= 2, f"{tag}: each: and how often he played the one he played again ({plays})")
            check("You sent your verdicts." in await page.inner_text("#review-ask"), f"{tag}: each: the page says that they were sent")
            await page.wait_for_selector(".each-card")
            check(await verdict("Keep").is_disabled() and await page.locator(".each-play").is_enabled(), f"{tag}: each: sent is sent, but he can still listen")

            # A tapped alert, with the console open: the service worker's message.
            await page.goto(f"{base}/#chat")
            await page.wait_for_selector("#profileBtn")
            await page.wait_for_timeout(500)
            await page.evaluate("""u => navigator.serviceWorker.dispatchEvent(
                new MessageEvent('message', {data: {type: 'alice-push-open', msg_id: 'm1', url: u}}))""", f"/review/{slug}")
            await page.wait_for_selector('[data-testid="review-settled"]')
            check(page.url == f"{base}/review/{slug}", f"{tag}: a tapped alert opens the page")
            alert = await browser.new_context(viewport={"width": w, "height": h})
            signed_out = await alert.new_page()
            await signed_out.goto(f"{base}/?m=m1")
            await signed_out.wait_for_selector("#loginForm")
            await sign_in(signed_out)
            await signed_out.wait_for_selector("#profileBtn")
            try:   # the page tidies ?m= away as it starts
                await signed_out.wait_for_url(f"{base}/#chat", timeout=10000)
            except Exception:
                pass
            check(signed_out.url.startswith(f"{base}/#chat"), f"{tag}: signed out, an alert comes back to the chat ({signed_out.url})")
            await alert.close()

            await page.goto(f"{base}/review/not-there")
            await page.wait_for_selector("text=There is nothing to review here any more.")
            if item:
                await page.goto(f"{base}/review/{item}")
                await page.wait_for_selector(".review-file")
                n = await page.locator(".review-file").count()
                if await page.locator(".review-file audio").count():
                    got = await page.locator(".review-file audio").last.evaluate(PLAY)
                    check(got["t0"] > 0.2 and got["t1"] > got["to"], f"{tag}: {item}: the last clip plays and seeks {got}")
                sizes = await page.locator(".review-file img").evaluate_all(
                    "l => Promise.all(l.map(async i => { i.loading = 'eager'; await i.decode(); return i.naturalWidth; }))")
                check(all(sizes), f"{tag}: {item}: {n} files, pictures load {sizes}")
                await page.evaluate("scrollTo(0, 0)")
                await whole_page(page, out / f"{tag}-{item}.png")
            check(not errors, f"{tag}: no script errors {errors}")
            await ctx.close()
        await browser.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--item", type=Path)
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    # The status site runs in this process and may write one more file while the folder is taken away.
    with tempfile.TemporaryDirectory(prefix="review-pages-", ignore_cleanup_errors=True) as t:
        tmp = Path(t)
        cfg, status_port = seed(tmp, args.item)
        llama = free_port()
        serve(fake_llama(), llama)
        proc, base = start_console(tmp, "statussite", {"status": status_port, "llama": llama}, tmp, {"ALICE_CONSOLE_VOICE": "off"})
        try:
            fid = json.loads((cfg.status_dir / "review-items/voice-phone/item.json").read_text())["files"][0]["id"]
            for path in ("/api/review/voice-phone", f"/api/review/voice-phone/file/{fid}"):
                check(httpx.get(base + path).status_code == 401, f"signed out: {path} refused")
            # Media requests are dropped all the time (seeking); none may stay
            # open towards the status site, which the chat shares.
            with httpx.Client(base_url=base) as c:
                c.post("/login", data={"username": "jason", "password": PASSWORD})
                for _ in range(150):
                    with c.stream("GET", f"/api/review/voice-phone/file/{fid}") as r:
                        next(r.iter_raw(1))
                check(c.get("/api/review/voice-phone", timeout=20).status_code == 200, "150 dropped downloads later it still answers")
            asyncio.run(run(base, cfg, args.out, args.item.name if args.item else ""))
        finally:
            proc.terminate()
            proc.wait(20)
    print(f"{len(fails)} failed" if fails else "all good")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
