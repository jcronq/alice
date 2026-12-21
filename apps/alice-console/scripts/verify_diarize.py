#!/usr/bin/env python3
"""Playwright pass for per-word speaker tags (fakes only, local temp root).

Katie and Jason enroll with their own fake mics; then a third mic plays one
burst where Katie talks, both overlap, and Jason finishes. Push-to-talk and
conversation mode must both show the message as per-speaker lines, chip
"several voices", and Speaking's prompt must carry the lines plus the note
that explains them. The "(overlapping)" line is informational here: Chrome's
capture path mostly drops the fake overlap. Fake diarizer: each pitch is a
person (backend/diarize.py FakeDiarizer).

    python3 apps/alice-console/scripts/verify_diarize.py --out /tmp/diarize-shots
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
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify_local_backends as vlb  # noqa: E402
import verify_speaker_id as vs  # noqa: E402
from _nav import open_tab  # noqa: E402

FAKE_TEXT = "Turn on the porch light and lock the back door please."
KATIE = (210, 8)
JASON = (1100, 2)
OVERLAP_AT, OVERLAP_END = 1.25, 1.95    # seconds into the speech burst


def _voice(f0: float, harmonics: int, rate: int, phase: float, t: float) -> tuple[float, float]:
    phase += 2 * math.pi * (f0 * (1 + 0.04 * math.sin(2 * math.pi * 0.7 * t))) / rate
    return phase, sum(math.sin(k * phase) / k for k in range(1, harmonics + 1))


def make_mix(path: Path, rate: int = 48000) -> None:
    """Katie, then both at once, then Jason, in one burst per loop."""
    rnd = random.Random(7)
    n = int(rate * vs.PERIOD_S)
    a0, a1 = int(vs.SPEECH_AT_S * rate), int((vs.SPEECH_AT_S + vs.SPEECH_S) * rate)
    frames = bytearray()
    pk = pj = 0.0
    for i in range(n):
        s = rnd.uniform(-1, 1) * 0.002
        if a0 <= i < a1:
            t = (i - a0) / rate
            env = 0.55 + 0.45 * math.sin(2 * math.pi * 4.0 * t) ** 2
            edge = min(1.0, t / 0.03, (vs.SPEECH_S - t) / 0.03)
            pk, vk = _voice(*KATIE, rate, pk, t)
            pj, vj = _voice(*JASON, rate, pj, t)
            mix = (vk if t < OVERLAP_END else 0.0) + (vj if t >= OVERLAP_AT else 0.0)
            s += 0.18 * env * edge * mix
        frames += struct.pack("<h", int(max(-1, min(1, s)) * 32767))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(frames))


async def run(base: str, out: Path, wavs: dict[str, Path], home: Path, conv_dir: Path) -> list[str]:
    from playwright.async_api import async_playwright

    fails: list[str] = []
    async with async_playwright() as p:
        for name in ("katie", "jason"):
            browser, page, errors = await vs._browser(p, wavs[name], base, {"width": 1280, "height": 900})
            await vs.open_speakers(page)
            await vs.enroll_via_ui(page, name, out)
            if errors:
                fails.append(f"{name} enroll page errors: {errors[:3]}")
            await browser.close()

        browser, page, errors = await vs._browser(p, wavs["mix"], base, {"width": 1280, "height": 900})
        await open_tab(page, 'chat')
        chat = page.locator("alice-chat")
        await chat.locator(".voice-btn.mic").wait_for(state="visible", timeout=10000)

        # Push-to-talk.
        await vs.ptt(page, chat, 0)
        ps = await vs.wait_prompts(conv_dir, 1)
        last = ps[-1] if ps else ""
        if "(Speakers: more than one voice" not in last:
            fails.append(f"PTT prompt has no several-voices note: {last[:300]!r}")
        if "\nKatie: " not in last or "\nJason: " not in last.replace("(overlapping):", ""):
            fails.append(f"PTT prompt not split into Katie / Jason lines: {last[-300:]!r}")
        overlap_seen = "\n(overlapping): " in last
        await page.wait_for_timeout(800)
        c = await vs.chips(chat)
        if c[:1] != ["several voices (voice)"]:
            fails.append(f"PTT chip: {c}")
        body = await chat.locator(".chat-bubble.jason.voice .body").first.inner_text()
        if not body.startswith("Katie: ") or "Jason: " not in body:
            fails.append(f"PTT bubble isn't per-speaker lines: {body!r}")
        rows = [json.loads(x) for x in (home / ".config/alice-console/chat-podman.jsonl").read_text().splitlines()]
        if rows[0].get("speaker") != "multiple":
            fails.append(f"stored row speaker: {rows[0].get('speaker')}")
        await page.screenshot(path=str(out / "chat-two-voices-ptt.png"))

        # Conversation mode: both voices enrolled → sent without a tap.
        before = len(vs.prompts(conv_dir))
        conv = chat.locator(".voice-btn.conv")
        await conv.click()
        ps = await vs.wait_prompts(conv_dir, before + 1, timeout_s=30)
        if len(ps) <= before:
            fails.append("conversation mode: two enrolled voices weren't sent")
        elif "(Speakers: more than one voice" not in ps[-1]:
            fails.append(f"conversation prompt: {ps[-1][:300]!r}")
        else:
            overlap_seen = overlap_seen or "\n(overlapping): " in ps[-1]
        # Chrome's capture path (noise suppression) mostly drops the first fake
        # voice once the second starts, so the overlap rarely survives here.
        # Overlap tagging is pinned by tests/test_alice_console_voice_diarize.py
        # and the real-model numbers in PROJECT_PROFILE; this is informational.
        print("overlap line seen in a take:", overlap_seen)
        await page.wait_for_timeout(1000)
        await page.screenshot(path=str(out / "chat-two-voices-conv.png"))
        await conv.click()
        if errors:
            fails.append(f"page errors: {errors[:3]}")
        await browser.close()
    return fails


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/diarize-shots")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    os.environ["ALICE_CONSOLE_VOICE"] = "fake"
    os.environ["ALICE_CONSOLE_VOICE_FAKE_TEXT"] = FAKE_TEXT
    ports = {"status": vlb.free_port(), "llama": vlb.free_port()}
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        wavs = {"katie": td / "katie.wav", "jason": td / "jason.wav", "mix": td / "mix.wav"}
        vs.make_wav(wavs["katie"], *KATIE)
        vs.make_wav(wavs["jason"], *JASON)
        make_mix(wavs["mix"])
        bindir = td / "bin"
        bindir.mkdir()
        (bindir / "podman").write_text(vs.FAKE_PODMAN)
        (bindir / "podman").chmod(0o755)
        conv_dir = td / "conv"
        conv_dir.mkdir()
        os.environ["FAKE_CONV_DIR"] = str(conv_dir)
        os.environ["ALICE_CONSOLE_VOICE_CLIPS_DIR"] = str(td / "clips")
        root = td / "console"
        root.mkdir()
        proc, base = vlb.start_console(root, "podman-exec", ports, bindir)
        try:
            fails = asyncio.run(run(base, out, wavs, root / "home", conv_dir))
        finally:
            proc.terminate()
            proc.wait(10)
        for j in sorted((td / "clips").glob("*/*.json"))[-2:]:
            r = json.loads(j.read_text())
            print("clip:", r.get("speaker"), (r.get("diar") or {}).get("segments"), repr(r.get("lines")))
    for f in fails:
        print("FAIL", f)
    print(f"screenshots: {out}")
    print("OK" if not fails else f"{len(fails)} failure(s)")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
