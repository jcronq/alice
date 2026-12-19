#!/usr/bin/env python3
"""Screenshots of the composer's Send-button hint tooltip.

LOCAL ONLY: starts ``tests/fake_backend.py`` on 127.0.0.1 — never a live
console, never a live Alice.

Desktop (Chromium): idle / hovered / keyboard-focused, plus hovered with
the jump-to-latest chip showing and with a video upload in flight.
iPhone 15 Pro + iPad Pro 11 (WebKit when it launches, else Chromium device
emulation): Send focused + tapped — no hint — plus jump chip.

    python3 web_components/alice_chat/scripts/shoot_send_hint.py --out /tmp/shots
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
    ("desktop", "chromium", None),
    ("iphone", "webkit", "iPhone 15 Pro"),
    ("ipad", "webkit", "iPad Pro 11"),
]


def hint_state(pg) -> dict:
    return pg.evaluate(
        """() => { const r = document.querySelector('#ac').shadowRoot;
          const h = r.querySelector('.send-hint'); const cs = getComputedStyle(h);
          const comp = r.querySelector('.chat-composer').getBoundingClientRect();
          const hr = h.getBoundingClientRect();
          return {shown: cs.display !== 'none' && cs.visibility === 'visible' && +cs.opacity > 0.9,
                  inside_composer: cs.display === 'none' || (hr.left >= comp.left && hr.right <= comp.right
                                   && hr.top >= comp.top && hr.bottom <= comp.bottom),
                  describedby: r.querySelector('.btn-primary').getAttribute('aria-describedby'),
                  row_text: r.querySelector('.composer-row').innerText.replace(/\\s+/g, ' ')}; }"""
    )


def push(pg, base, path, body) -> None:
    pg.evaluate("([u, b]) => fetch(u, {method:'POST', headers:{'Content-Type':'application/json'},"
                " body: JSON.stringify(b)})", [base + path, body])


def scroll_up(pg) -> None:
    pg.evaluate("() => { const l = document.querySelector('#ac').shadowRoot.querySelector('.chat-log');"
                " l.scrollTop = Math.max(0, l.scrollHeight * 0.3); l.dispatchEvent(new Event('scroll')); }")
    pg.wait_for_timeout(300)


def shoot(pg, out: Path, name: str, res: dict) -> None:
    pg.screenshot(path=str(out / f"{name}.png"), full_page=True)
    res[name] = hint_state(pg)


def run(pg, base, out: Path, tag: str, theme: str, touch: bool, clip: Path | None) -> dict:
    res: dict = {}
    pg.goto(f"{base}/?theme={theme}")
    pg.wait_for_function("() => document.querySelector('#ac')?.shadowRoot"
                         "?.querySelectorAll('.chat-bubble').length >= 20")
    pg.wait_for_timeout(600)
    ac = pg.locator("#ac")
    send = ac.locator(".btn-primary")
    shoot(pg, out, f"{tag}-1-idle", res)
    if touch:
        ac.locator("textarea").tap()
        send.focus()
        pg.wait_for_timeout(400)
        shoot(pg, out, f"{tag}-2-send-focused-no-hint", res)
        scroll_up(pg)
        push(pg, base, "/test/push", {"count": 2})
        pg.wait_for_timeout(800)
        shoot(pg, out, f"{tag}-3-jump-chip-no-hint", res)
        return res
    send.hover()
    pg.wait_for_timeout(500)
    shoot(pg, out, f"{tag}-2-send-hovered", res)
    pg.mouse.move(5, 5)
    ac.locator("textarea").focus()
    pg.keyboard.press("Tab")
    pg.wait_for_timeout(400)
    shoot(pg, out, f"{tag}-3-send-keyboard-focused", res)
    ac.locator("textarea").focus()
    scroll_up(pg)
    push(pg, base, "/test/push", {"count": 2})
    pg.wait_for_timeout(800)
    send.hover()
    pg.wait_for_timeout(500)
    shoot(pg, out, f"{tag}-4-hovered-with-jump-chip", res)
    if clip is not None:
        pg.mouse.move(5, 5)
        ac.locator("textarea").fill("Clip from the beach")
        ac.locator("input[type=file]").set_input_files(str(clip))
        push(pg, base, "/test/config", {"upload_delay": 0.08})
        send.click()
        ac.locator(".upload-progress").wait_for(timeout=10000)
        send.hover()
        pg.wait_for_timeout(700)
        shoot(pg, out, f"{tag}-5-hovered-during-video-upload", res)
        push(pg, base, "/test/config", {"upload_delay": 0})
    return res


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--touch-engine", default="webkit", help="webkit or chromium (device emulation)")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="alice-chat-hint-"))
    clip = None
    try:
        clip = tmp / "IMG_4821.mp4"
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                        "testsrc2=size=1280x720:rate=30:duration=6", "-c:v", "libx264", "-preset",
                        "ultrafast", "-b:v", "20M", "-pix_fmt", "yuv420p", str(clip)], check=True)
    except (OSError, subprocess.CalledProcessError):
        clip = None
    report: dict = {}
    with sync_playwright() as p:
        for name, engine, device in PROFILES:
            if device:
                engine = args.touch_engine
            app = fake_backend.make_app(tmp / f"store-{name}", seed=40)
            base, stop = fake_backend.serve(app)
            browser = getattr(p, engine).launch()
            try:
                for theme in ("dark", "light"):
                    kw = p.devices[device] if device else {"viewport": {"width": 1280, "height": 860}}
                    ctx = browser.new_context(**kw)
                    pg = ctx.new_page()
                    report[f"{name}-{theme}"] = run(pg, base, out, f"{name}-{engine}-{theme}", theme,
                                                    touch=bool(device), clip=clip if theme == "dark" else None)
                    ctx.close()
            finally:
                browser.close()
                stop()
    (out / "report.json").write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
