#!/usr/bin/env python3
"""Full-page screenshots of <alice-chat>'s video attach flow + jump button.

LOCAL ONLY: starts ``tests/fake_backend.py`` on 127.0.0.1 and drives it
with Playwright — never a live console, never a live Alice.

Profiles: iPhone 15 Pro + iPad Pro 11 (WebKit = iOS Safari's engine) and
desktop (Chromium). WebKit needs system libs most containers lack; run in
``mcr.microsoft.com/playwright/python`` (see PROJECT_PROFILE.md).

    python3 web_components/alice_chat/scripts/shoot_video_jump.py --out /tmp/shots

Needs ffmpeg on PATH (makes the test clip; the fake backend extracts
frames with the real video_frames helper).
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(REPO), str(REPO / "src")]

from playwright.sync_api import sync_playwright  # noqa: E402

from web_components.alice_chat.tests import fake_backend  # noqa: E402

PROFILES = [
    ("iphone", "webkit", "iPhone 15 Pro"),
    ("ipad", "webkit", "iPad Pro 11"),
    ("desktop", "chromium", None),
]


def make_clip(path: Path) -> None:
    subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30:duration=6",
         "-c:v", "libx264", "-preset", "ultrafast", "-b:v", "20M", "-pix_fmt", "yuv420p",
         "-movflags", "+faststart", str(path)],
        check=True,
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--only", default="", help="comma list of profiles")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="alice-chat-shots-"))
    clip = tmp / "IMG_4821.mp4"
    make_clip(clip)
    report: dict = {}

    with sync_playwright() as p:
        for name, engine, device in PROFILES:
            if args.only and name not in args.only.split(","):
                continue
            app = fake_backend.make_app(tmp / f"store-{name}", seed=40)
            base, stop = fake_backend.serve(app)
            browser = getattr(p, engine).launch()
            try:
                for theme in ("dark", "light"):
                    ctx_kw = p.devices[device] if device else {"viewport": {"width": 1280, "height": 860}}
                    ctx = browser.new_context(**ctx_kw)
                    pg = ctx.new_page()
                    report[f"{name}-{theme}"] = run_profile(pg, base, out, f"{name}-{theme}", clip,
                                                            with_video=(theme == "dark"), theme=theme)
                    ctx.close()
            finally:
                browser.close()
                stop()
    (out / "report.json").write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))
    return 0


def state(pg) -> dict:
    return pg.evaluate(
        """() => { const r = document.querySelector('#ac').shadowRoot;
          const log = r.querySelector('.chat-log'); const b = r.querySelector('.jump-latest');
          const br = b.getBoundingClientRect(); const comp = r.querySelector('.chat-composer').getBoundingClientRect();
          return {visible: !b.hidden, label: r.querySelector('.jump-label').textContent,
                  distance: Math.round(log.scrollHeight - log.scrollTop - log.clientHeight),
                  button_px: [Math.round(br.width), Math.round(br.height)],
                  button_above_composer: b.hidden || br.bottom <= comp.top}; }"""
    )


def push(pg, base, path, body) -> None:
    pg.evaluate("([u, b]) => fetch(u, {method:'POST', headers:{'Content-Type':'application/json'},"
                " body: JSON.stringify(b)})", [base + path, body])


def run_profile(pg, base, out: Path, tag: str, clip: Path, with_video: bool, theme: str) -> dict:
    res: dict = {}
    pg.goto(f"{base}/?theme={theme}")
    pg.wait_for_function("() => document.querySelector('#ac')?.shadowRoot"
                         "?.querySelectorAll('.chat-bubble').length >= 20")
    pg.wait_for_timeout(600)
    ac = pg.locator("#ac")

    if with_video:
        ac.locator("textarea").fill("Here's the clip from the beach")
        ac.locator("input[type=file]").set_input_files(str(clip))
        pg.screenshot(path=str(out / f"{tag}-1-video-attached.png"), full_page=True)
        push(pg, base, "/test/config", {"upload_delay": 0.08})
        ac.locator("button[type=submit]").click()
        ac.locator(".upload-progress").wait_for(timeout=10000)
        pg.wait_for_timeout(900)
        res["progress_label"] = ac.locator(".upload-progress").inner_text()
        pg.screenshot(path=str(out / f"{tag}-2-video-uploading.png"), full_page=True)
        pg.wait_for_function(
            "() => { const v = document.querySelector('#ac').shadowRoot"
            ".querySelector('.chat-bubble.jason .attachment-video video');"
            " return v && v.poster && v.poster.includes('.frame-01.jpg') }", timeout=60000)
        push(pg, base, "/test/config", {"upload_delay": 0})
        pg.wait_for_timeout(1200)
        res["video_caption"] = ac.locator(".attachment-video .video-caption").last.inner_text()
        pg.screenshot(path=str(out / f"{tag}-3-video-sent.png"), full_page=True)

    # Jump button: scrolled up → new messages arriving → tapped.
    pg.evaluate("() => { const l = document.querySelector('#ac').shadowRoot.querySelector('.chat-log');"
                " l.scrollTop = Math.max(0, l.scrollHeight * 0.3); l.dispatchEvent(new Event('scroll')); }")
    pg.wait_for_timeout(300)
    res["scrolled_up"] = state(pg)
    pg.screenshot(path=str(out / f"{tag}-4-jump-scrolled-up.png"), full_page=True)
    push(pg, base, "/test/push", {"count": 3})
    pg.wait_for_function("() => document.querySelector('#ac').shadowRoot"
                         ".querySelector('.jump-label').textContent === '3 new'", timeout=10000)
    res["new_arriving"] = state(pg)
    pg.screenshot(path=str(out / f"{tag}-5-jump-3-new.png"), full_page=True)
    if _is_touch(pg):
        ac.locator(".jump-latest").tap()
    else:
        ac.locator(".jump-latest").click()
    pg.wait_for_function("() => { const l = document.querySelector('#ac').shadowRoot.querySelector('.chat-log');"
                         " return l.scrollHeight - l.scrollTop - l.clientHeight <= 40 }", timeout=5000)
    pg.wait_for_timeout(400)
    res["after_tap"] = state(pg)
    pg.screenshot(path=str(out / f"{tag}-6-jump-tapped.png"), full_page=True)
    return res


def _is_touch(pg) -> bool:
    return bool(pg.evaluate("() => matchMedia('(pointer: coarse)').matches"))


if __name__ == "__main__":
    raise SystemExit(main())
