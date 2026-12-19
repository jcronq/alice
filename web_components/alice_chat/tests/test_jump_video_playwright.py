"""Browser tests: jump-to-latest button + video attachments in <alice-chat>.

LOCAL fake backend only (``fake_backend.py``) — never a live console or
a live Alice. Runs each test on every browser that can launch here:
Chromium (desktop) and WebKit with an iPhone profile (iOS Safari's
engine). WebKit needs system libs most dev containers lack; run the
whole file inside ``mcr.microsoft.com/playwright/python`` to cover it
(see web_components/alice_chat/PROJECT_PROFILE.md).

Set ``ALICE_CHAT_SHOTS=<dir>`` to also save full-page screenshots.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

sync_api = pytest.importorskip("playwright.sync_api")
pytest.importorskip("uvicorn")

from web_components.alice_chat.tests import fake_backend  # noqa: E402

SHOTS = os.environ.get("ALICE_CHAT_SHOTS")
HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def _launchable(name: str) -> bool:
    try:
        with sync_api.sync_playwright() as p:
            getattr(p, name).launch().close()
        return True
    except Exception:
        return False


BROWSERS = [b for b in ("chromium", "webkit") if _launchable(b)]
if not BROWSERS:
    pytest.skip("no Playwright browser can launch here", allow_module_level=True)


@pytest.fixture(scope="module")
def backend(tmp_path_factory):
    store = tmp_path_factory.mktemp("store")
    app = fake_backend.make_app(store, seed=40)
    url, stop = fake_backend.serve(app)
    yield url
    stop()


@pytest.fixture(scope="module")
def pw():
    with sync_api.sync_playwright() as p:
        yield p


@pytest.fixture(params=BROWSERS)
def page(request, pw, backend):
    name = request.param
    browser = getattr(pw, name).launch()
    if name == "webkit":
        ctx = browser.new_context(**pw.devices["iPhone 15 Pro"])
    else:
        ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    pg = ctx.new_page()
    pg.browser_name = name  # type: ignore[attr-defined]
    yield pg
    ctx.close()
    browser.close()


def _post(pg, base, path, body):
    pg.evaluate("([u, b]) => fetch(u, {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(b)})",
                [base + path, body])


def _boot(pg, base, theme="dark", endpoint="/api/chat"):
    pg.goto(f"{base}/?theme={theme}&endpoint={endpoint}")
    pg.wait_for_function(
        "() => { const r = document.querySelector('#ac')?.shadowRoot;"
        " return r && r.querySelectorAll('.chat-bubble').length >= 20 }"
    )
    # Let the SSE connect so pushes arrive.
    pg.wait_for_timeout(400)


def _state(pg):
    return pg.evaluate(
        """() => { const ac = document.querySelector('#ac'); const r = ac.shadowRoot;
          const log = r.querySelector('.chat-log'); const b = r.querySelector('.jump-latest');
          const rect = b.getBoundingClientRect();
          return {hidden: b.hidden, label: r.querySelector('.jump-label').textContent,
                  dist: log.scrollHeight - log.scrollTop - log.clientHeight,
                  scrollTop: log.scrollTop, w: rect.width, h: rect.height,
                  bg: getComputedStyle(b).backgroundColor, color: getComputedStyle(b).color,
                  bubbles: r.querySelectorAll('.chat-bubble').length}; }"""
    )


def _scroll_to(pg, top):
    pg.evaluate("(t) => { const l = document.querySelector('#ac').shadowRoot.querySelector('.chat-log');"
                " l.scrollTop = t; l.dispatchEvent(new Event('scroll')); }", top)
    pg.wait_for_timeout(100)


def _shot(pg, name):
    if SHOTS:
        Path(SHOTS).mkdir(parents=True, exist_ok=True)
        pg.screenshot(path=str(Path(SHOTS) / f"{pg.browser_name}-{name}.png"), full_page=True)


# ── jump-to-latest ───────────────────────────────────────────────────


def test_jump_hidden_at_bottom_visible_when_scrolled_up(page, backend):
    _boot(page, backend)
    s = _state(page)
    assert s["hidden"] and s["dist"] <= 40
    _scroll_to(page, 0)
    s = _state(page)
    assert not s["hidden"] and s["label"] == ""
    assert s["w"] >= 44 and s["h"] >= 44  # touch target
    _shot(page, "jump-scrolled-up")


def test_jump_threshold_near_bottom_stays_hidden(page, backend):
    _boot(page, backend)
    max_top = page.evaluate("() => { const l = document.querySelector('#ac').shadowRoot.querySelector('.chat-log');"
                            " return l.scrollHeight - l.clientHeight }")
    _scroll_to(page, max_top - 20)
    assert _state(page)["hidden"]
    _scroll_to(page, max_top - 200)
    assert not _state(page)["hidden"]


def test_new_messages_while_scrolled_up_count_and_dont_move_view(page, backend):
    _boot(page, backend)
    _scroll_to(page, 100)
    before = _state(page)["scrollTop"]
    _post(page, backend, "/test/push", {"count": 3})
    page.wait_for_function("() => document.querySelector('#ac').shadowRoot"
                           ".querySelector('.jump-label').textContent === '3 new'")
    s = _state(page)
    assert abs(s["scrollTop"] - before) < 2  # never yanked away from what you're reading
    assert not s["hidden"]
    _shot(page, "jump-3-new")


def test_tap_smooth_scrolls_to_latest_and_resumes_sticking(page, backend):
    _boot(page, backend)
    _scroll_to(page, 0)
    _post(page, backend, "/test/push", {"count": 2})
    page.wait_for_function("() => document.querySelector('#ac').shadowRoot"
                           ".querySelector('.jump-label').textContent === '2 new'")
    page.locator("#ac").locator(".jump-latest").click()
    page.wait_for_function(
        "() => { const l = document.querySelector('#ac').shadowRoot.querySelector('.chat-log');"
        " return l.scrollHeight - l.scrollTop - l.clientHeight <= 40 }", timeout=5000)
    page.wait_for_timeout(300)
    s = _state(page)
    assert s["hidden"] and s["label"] == ""
    _shot(page, "jump-after-tap")
    # Stick-to-bottom resumed: the next message follows without a button.
    _post(page, backend, "/test/push", {"text": "after the jump"})
    page.wait_for_function("() => [...document.querySelector('#ac').shadowRoot"
                           ".querySelectorAll('.chat-bubble')].some(b => b.textContent.includes('after the jump'))")
    page.wait_for_timeout(200)
    s = _state(page)
    assert s["hidden"] and s["dist"] <= 40


def test_streaming_draft_counts_once(page, backend):
    _boot(page, backend)
    _scroll_to(page, 0)
    _post(page, backend, "/test/draft", {"turn_id": "tX", "text": "typing"})
    _post(page, backend, "/test/draft", {"turn_id": "tX", "text": "typing more words"})
    page.wait_for_function("() => document.querySelector('#ac').shadowRoot"
                           ".querySelector('.jump-label').textContent === '1 new'")
    # Draft growing doesn't pull the view down while scrolled up.
    assert _state(page)["scrollTop"] < 5


def test_chat_reset_rewind_resets_button(page, backend):
    _boot(page, backend)
    _scroll_to(page, 0)
    _post(page, backend, "/test/push", {"count": 1})
    page.wait_for_function("() => document.querySelector('#ac').shadowRoot"
                           ".querySelector('.jump-label').textContent === '1 new'")
    # Rewind / edit / delete end in a chat.reset → full reload at the bottom.
    page.evaluate("() => document.querySelector('#ac')._applyEvent({type: 'chat.reset'})")
    page.wait_for_timeout(500)
    s = _state(page)
    assert s["hidden"] and s["label"] == "" and s["dist"] <= 40


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_button_readable_in_both_themes(page, backend, theme):
    _boot(page, backend, theme=theme)
    _scroll_to(page, 0)
    s = _state(page)
    assert not s["hidden"]
    if theme == "light":
        assert s["bg"] in ("rgb(240, 242, 245)",) and s["color"] == "rgb(29, 31, 36)"
    else:
        assert s["bg"] == "rgb(27, 29, 37)" and s["color"] == "rgb(232, 232, 234)"
    _shot(page, f"jump-{theme}")


# ── attachments: accept list, video, progress, too-big ───────────────


def test_accept_list_has_video_and_no_multidot(page, backend):
    _boot(page, backend)
    accept = page.evaluate("() => document.querySelector('#ac').shadowRoot"
                           ".querySelector('input[type=file]').accept")
    parts = accept.split(",")
    for want in ("image/*", "video/*", "video/quicktime", "video/mp4", "video/webm", ".mov", ".m4v"):
        assert want in parts
    assert not [p for p in parts if p.startswith(".") and p.count(".") > 1]


def test_picker_takes_iphone_mov_and_heic(page, backend, tmp_path):
    _boot(page, backend)
    mov = tmp_path / "IMG_0042.MOV"
    mov.write_bytes(b"\x00\x00\x00\x14ftypqt  " + b"\x00" * 64)
    heic = tmp_path / "IMG_0043.HEIC"
    heic.write_bytes(b"\x00\x00\x00\x18ftypheic" + b"\x00" * 64)
    page.locator("#ac").locator("input[type=file]").set_input_files([str(mov), str(heic)])
    chips = page.locator("#ac").locator(".attachments .attachment-chip")
    assert chips.count() == 2
    assert "🎬 IMG_0042.MOV" in chips.nth(0).inner_text()


def test_too_big_file_shows_clear_error(page, backend):
    _boot(page, backend)
    page.evaluate("() => document.querySelector('#ac')._addAttachment("
                  "{name: 'long-clip.mov', size: 812 * 1024 * 1024, type: 'video/quicktime'})")
    err = page.locator("#ac").locator(".composer-error")
    assert err.is_visible()
    text = err.inner_text()
    assert "long-clip.mov" in text and "812 MB" in text and "500 MB" in text
    assert page.locator("#ac").locator(".attachments .attachment-chip").count() == 0
    _shot(page, "too-big-client")


def test_server_413_is_explained_on_the_bubble(page, backend, tmp_path):
    _boot(page, backend, endpoint="/api/small")
    f = tmp_path / "clip.mp4"
    f.write_bytes(b"\x00" * (2 * 1024 * 1024))
    page.locator("#ac").locator("input[type=file]").set_input_files(str(f))
    page.locator("#ac").locator("button[type=submit]").click()
    failed = page.locator("#ac").locator(".chat-bubble.failed .send-failed")
    failed.wait_for(timeout=10000)
    assert "clip.mp4 is over 1 MB" in failed.inner_text()
    assert "clip.mp4" in page.locator("#ac").locator(".composer-error").inner_text()


@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg needed to make a test clip")
def test_video_upload_progress_then_inline_player(page, backend, tmp_path):
    clip = tmp_path / "beach.mp4"
    subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    "testsrc2=size=640x360:rate=30:duration=4", "-f", "lavfi", "-i",
                    "anoisesrc=d=4:a=0.02", "-c:v", "libx264", "-preset", "ultrafast",
                    "-b:v", "8M", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(clip)],
                   check=True)
    _boot(page, backend)
    _post(page, backend, "/test/config", {"upload_delay": 0.05})
    try:
        videos_before = page.locator("#ac").locator(".chat-bubble.jason .attachment-video").count()
        page.locator("#ac").locator("textarea").fill("Check out this clip")
        page.locator("#ac").locator("input[type=file]").set_input_files(str(clip))
        _shot(page, "video-attached")
        page.locator("#ac").locator("button[type=submit]").click()
        prog = page.locator("#ac").locator(".upload-progress")
        prog.wait_for(timeout=5000)
        page.wait_for_timeout(300)
        label = prog.inner_text()
        assert "Uploading" in label or "Processing" in label
        _shot(page, "video-uploading")
        # Server row replaces the echo: player with extracted-frame poster.
        page.wait_for_function(
            "() => { const v = document.querySelector('#ac').shadowRoot"
            ".querySelector('.chat-bubble.jason .attachment-video video');"
            " return v && v.poster && v.poster.includes('.frame-01.jpg') }", timeout=30000)
        page.wait_for_function("() => !document.querySelector('#ac').shadowRoot"
                               ".querySelector('.upload-progress')", timeout=10000)
        # The echo was replaced in place, not duplicated.
        assert page.locator("#ac").locator(".chat-bubble.jason .attachment-video").count() == videos_before + 1
    finally:
        _post(page, backend, "/test/config", {"upload_delay": 0})
    vid = page.locator("#ac").locator(".chat-bubble.jason .attachment-video video").last
    assert vid.get_attribute("controls") is not None
    assert vid.get_attribute("playsinline") is not None
    cap = page.locator("#ac").locator(".chat-bubble.jason .attachment-video .video-caption").last
    assert "beach.mp4" in cap.inner_text() and "4.0 s" in cap.inner_text()
    # Poster loads and the video source answers Range with 206.
    poster_ok = page.evaluate("(u) => fetch(u).then(r => r.ok && r.headers.get('content-type'))",
                              vid.get_attribute("poster"))
    assert poster_ok == "image/jpeg"
    status = page.evaluate("(u) => fetch(u.split('#')[0], {headers: {Range: 'bytes=0-99'}}).then(r => r.status)",
                           vid.get_attribute("src"))
    assert status == 206
    page.wait_for_timeout(500)
    _shot(page, "video-sent")
