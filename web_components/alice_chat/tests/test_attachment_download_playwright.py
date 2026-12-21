"""Browser pass: Alice's outbound attachments + download buttons in console chat.

The REAL alice-console backend + frontend (podman-exec mode) on a local
port, every external piece faked: Alice's reply row is produced by the
real ``_podman_turn`` → ``_import_reply_attachments`` path, driven by a
fake ``alice-client`` (prints wire events) and a fake container runtime
(``cp`` only). No live console, no live Alice, no LLM.

Checks on desktop Chromium and WebKit with an iPhone profile (iOS
Safari's engine — run inside ``mcr.microsoft.com/playwright/python``,
see PROJECT_PROFILE.md):

* Alice's bubble renders her image inline, her video in the player and
  her PDF as a chip; Jason's uploads keep rendering.
* Every FILE / AUDIO attachment (both sides) has a visible download button,
  ≥44×44, not hover-only, not covered (hit-test at its centre). Images and
  videos have none in the bubble: a tap opens the full-screen viewer, the
  only place their Download / Share live.
* Clicking it downloads under the original filename (``Content-
  Disposition: attachment``) with the right bytes.
* The viewer: a gallery of every image + video in the chat starting at the
  tapped one; swipe left/right (iPhone 13) or arrows / keys (desktop) page;
  swipe UP, ✕, Escape and a backdrop tap close; the page URL never changes.
* Home-screen app (``navigator.standalone`` faked): no link in the chat —
  file download, file chip, viewer download — replaces the app document.
* Phones with Web Share (``navigator.share`` / ``canShare`` faked — headless
  engines have no share sheet): Download (viewer and file buttons) hands the
  real File to the share sheet (iOS: Save Image / Save to Files) instead of
  the ``Content-Disposition: attachment`` URL, whose "open with" sheet had no
  way back to the app; desktop keeps the plain download. The inline image is
  a bare, uncovered ``<img>`` with the iOS callout on (long-press → Save to
  Photos), and long-pressing it doesn't open the bubble menu.

Every other test runs with Web Share removed, so the download fallback stays
covered whatever the engine ships.

``ALICE_CHAT_SHOTS=<dir>`` saves full-page screenshots (chat + lightbox)
per profile.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import shutil
import struct
import subprocess
import sys
import zlib
from pathlib import Path

import pytest

sync_api = pytest.importorskip("playwright.sync_api")
pytest.importorskip("uvicorn")

from web_components.alice_chat.tests import fake_backend  # noqa: E402

REPO = Path(__file__).resolve().parents[3]
CONSOLE_DIR = REPO / "apps" / "alice-console"
SHOTS = os.environ.get("ALICE_CHAT_SHOTS")


def _launchable(name: str) -> bool:
    try:
        with sync_api.sync_playwright() as p:
            getattr(p, name).launch().close()
        return True
    except Exception:
        return False


# iPhone 13 (390x844, touch) on WebKit where it launches (the Playwright image
# on aimax1) and as a Chromium mobile emulation everywhere else.
PROFILES = [
    pr for pr in (("desktop", "chromium", None), ("iphone13", "webkit", "iPhone 13"),
                  ("iphone13-chromium", "chromium", "iPhone 13"))
    if _launchable(pr[1])
]
if not PROFILES:
    pytest.skip("no Playwright browser can launch here", allow_module_level=True)


def _png(w: int, h: int) -> bytes:
    """A w×h RGB gradient PNG (stdlib only)."""
    raw = b"".join(
        b"\x00" + bytes(
            v for x in range(w) for v in (x * 255 // w, y * 255 // h, 160)
        )
        for y in range(h)
    )

    def chunk(t: bytes, d: bytes) -> bytes:
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


def _video(path: Path) -> None:
    if shutil.which("ffmpeg"):
        subprocess.run(
            ["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi",
             "-i", "testsrc=size=320x240:rate=10:duration=2", "-c:v", "mpeg4",
             "-pix_fmt", "yuv420p", str(path)], check=True)
    else:  # bytes don't matter for layout; the tile still renders
        path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64)


@pytest.fixture(scope="module")
def console_url(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("console-attach")
    sys.path.insert(0, str(CONSOLE_DIR))
    try:
        main = importlib.import_module("backend.main")
    except ImportError as e:  # pragma: no cover
        pytest.skip(f"alice-console deps missing: {e}")
    saved = {k: getattr(main, k) for k in (
        "CHAT_MODE", "CHAT_ATTACH_DIR", "CHAT_PODMAN_LOG", "CONTAINER_CMD",
        "ALICE_CONTAINER", "_podman_client_cmd", "_load_auth", "_verify_session",
        "_start_podman_turn", "_session_payload")}
    main.CHAT_MODE = "podman-exec"
    main.CHAT_ATTACH_DIR = tmp / "staged"
    main.CHAT_PODMAN_LOG = tmp / "chat.jsonl"
    main._start_podman_turn = lambda prompt, *a, **k: None  # composer sends never run a turn
    main._load_auth = lambda: {"session_key": "c2Vzc2lvbg"}
    main._verify_session = lambda key, s: {"u": "jason", "exp": 9_999_999_999}
    # Page routes (``/`` → /login redirect) check the multi-user session.
    _primary = main._principals.primary(main._principals_map())
    main._session_payload = lambda cookie: (
        {"u": "jason", "exp": 9_999_999_999, "p": _primary.id, "role": _primary.role} if cookie else None)
    main.app.dependency_overrides[main.require_session] = lambda: {"u": "jason", "exp": 9_999_999_999}

    # Jason's earlier uploads, through the real POST path.
    from fastapi.testclient import TestClient

    big = _png(1600, 1000)
    with TestClient(main.app) as c:
        r = c.post("/api/chat", data={"text": "here's the screenshot and the log"},
                   files=[("attachments", ("IMG_2041.png", _png(900, 600), "image/png")),
                          ("attachments", ("server.log", b"line 1\nline 2\n", "text/plain"))])
        assert r.status_code == 202, r.text

    # Alice's reply: fake container FS + runtime + alice-client.
    croot = tmp / "container"
    outbox = croot / "state/outbox/chat"
    outbox.mkdir(parents=True)
    (outbox / "a1b2c3d4e5f6-render-final.png").write_bytes(big)
    _video(outbox / "a1b2c3d4e5f6-walkthrough.mp4")
    (outbox / "a1b2c3d4e5f6-quote.pdf").write_bytes(b"%PDF-1.4\n% fake\n")
    runtime = tmp / "fake-runtime"
    runtime.write_text(
        "#!" + sys.executable + "\nimport shutil, sys\n"
        "ctr, src = sys.argv[2].split(':', 1)\n"
        f"shutil.copyfile({str(croot)!r} + src, sys.argv[3])\n")
    runtime.chmod(0o755)
    main.CONTAINER_CMD = [str(runtime)]
    main.ALICE_CONTAINER = "fake-alice"
    atts = [
        {"path": "/state/outbox/chat/a1b2c3d4e5f6-render-final.png", "name": "render-final.png"},
        {"path": "/state/outbox/chat/a1b2c3d4e5f6-walkthrough.mp4", "name": "walkthrough.mp4"},
        {"path": "/state/outbox/chat/a1b2c3d4e5f6-quote.pdf", "name": "quote.pdf"},
    ]
    events = [
        {"type": "turn_start", "turn_id": "T1"},
        {"type": "reply", "turn_id": "T1", "reply_index": 0,
         "text": "Done — the final render, a short walkthrough, and the quote as a PDF.",
         "attachments": atts},
        {"type": "done"},
    ]
    lines = "".join(json.dumps(e) + "\n" for e in events)
    main._podman_client_cmd = lambda: [
        sys.executable, "-c", f"import sys\nsys.stdin.read()\nsys.stdout.write({lines!r})\n"]
    # Own thread: Playwright's sync API may already own this thread's loop.
    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(1) as ex:
        ex.submit(asyncio.run, main._podman_turn("x")).result(timeout=60)

    url, stop = fake_backend.serve(main.app)
    yield url, {"render-final.png": big}
    stop()
    main.app.dependency_overrides.pop(main.require_session, None)
    for k, v in saved.items():
        setattr(main, k, v)


@pytest.fixture(scope="module")
def pw():
    with sync_api.sync_playwright() as p:
        yield p


# Installed home-screen app: iOS reports ``navigator.standalone === true``
# (and display-mode: standalone). Playwright can't install a PWA, so fake both.
STANDALONE_JS = r"""
Object.defineProperty(Navigator.prototype, 'standalone', {get: () => true, configurable: true});
const _mm = window.matchMedia.bind(window);
window.matchMedia = (q) => /display-mode:\s*standalone/.test(q)
  ? {matches: true, media: q, onchange: null,
     addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {}}
  : _mm(q);
"""


# Default: no Web Share, so the plain-download path is deterministic.
NO_SHARE_JS = r"""
for (const k of ['share', 'canShare'])
  Object.defineProperty(Navigator.prototype, k, {value: undefined, configurable: true, writable: true});
"""

# A share sheet that records what it was handed. ``window.__shareReject`` =
# an error name makes the next call reject with it (e.g. NotAllowedError when
# the tap's activation lapsed while the bytes downloaded).
FAKE_SHARE_JS = r"""
window.__shares = [];
Object.defineProperty(Navigator.prototype, 'canShare', {configurable: true, writable: true,
  value: (d) => !!(d && Array.isArray(d.files) && d.files.length && d.files.every(f => f instanceof File))});
Object.defineProperty(Navigator.prototype, 'share', {configurable: true, writable: true,
  value: async (d) => {
    const f = d && d.files && d.files[0];
    if (window.__shareReject) {
      const name = window.__shareReject; window.__shareReject = null;
      window.__shares.push({rejected: name});
      throw new DOMException('fake', name);
    }
    window.__shares.push(f ? {name: f.name, type: f.type, size: f.size, n: d.files.length} : {url: d.url});
  }});
"""


def _open(pw, request, console_url, standalone=False, share=False):
    pid, bname, device = request.param
    base, blobs = console_url
    browser = getattr(pw, bname).launch()
    if device:
        opts = {k: v for k, v in pw.devices[device].items() if k != "default_browser_type"}
    else:
        opts = {"viewport": {"width": 1280, "height": 800}}
    ctx = browser.new_context(accept_downloads=True, color_scheme="dark", **opts)
    if standalone:
        ctx.add_init_script(STANDALONE_JS)
    ctx.add_init_script(FAKE_SHARE_JS if share else NO_SHARE_JS)
    host = base.split("//", 1)[1].split(":")[0]
    ctx.add_cookies([{"name": "alice_console_session", "value": "x", "domain": host, "path": "/"}])
    pg = ctx.new_page()
    pg.goto(base + "/#chat", wait_until="domcontentloaded")
    pg.wait_for_function(
        "() => { const r = document.querySelector('alice-chat')?.shadowRoot;"
        " return r && r.querySelectorAll('.chat-bubble.alice .att-item').length >= 3 }",
        timeout=20000)
    # Let images/video posters load before measuring.
    pg.wait_for_function(
        "() => [...document.querySelector('alice-chat').shadowRoot"
        ".querySelectorAll('img.attachment')].every(i => i.complete && i.naturalWidth > 0)",
        timeout=20000)
    pg.wait_for_timeout(300)
    pg.profile = pid  # type: ignore[attr-defined]
    pg.blobs = blobs  # type: ignore[attr-defined]
    pg.touch = bool(device)  # type: ignore[attr-defined]
    return pg, ctx, browser


@pytest.fixture(params=PROFILES, ids=[p[0] for p in PROFILES])
def page(request, pw, console_url):
    pg, ctx, browser = _open(pw, request, console_url)
    yield pg
    ctx.close()
    browser.close()


@pytest.fixture(params=PROFILES, ids=[p[0] for p in PROFILES])
def standalone_page(request, pw, console_url):
    pg, ctx, browser = _open(pw, request, console_url, standalone=True)
    pg.profile += "-standalone"  # type: ignore[attr-defined]
    yield pg
    ctx.close()
    browser.close()


@pytest.fixture(params=PROFILES, ids=[p[0] for p in PROFILES])
def share_page(request, pw, console_url):
    standalone = request.param[2] is not None  # phones: the installed app
    pg, ctx, browser = _open(pw, request, console_url, standalone=standalone, share=True)
    pg.profile += "-share"  # type: ignore[attr-defined]
    yield pg
    ctx.close()
    browser.close()


def _shot(pg, name):
    if SHOTS:
        Path(SHOTS).mkdir(parents=True, exist_ok=True)
        pg.screenshot(path=str(Path(SHOTS) / f"{name}-{pg.profile}.png"), full_page=True)


BUTTONS = """() => {
  const r = document.querySelector('alice-chat').shadowRoot;
  return [...r.querySelectorAll('.att-item')].map(item => {
    const b = item.querySelector('.att-dl');
    const bubble = item.closest('.chat-bubble');
    if (!b) return {missing: true, from: bubble.classList.contains('alice') ? 'alice' : 'jason',
                    kind: item.className};
    b.scrollIntoView({block: 'center'});
    const box = b.getBoundingClientRect();
    const cs = getComputedStyle(b);
    const hit = r.elementFromPoint(box.left + box.width / 2, box.top + box.height / 2);
    return {
      from: bubble.classList.contains('alice') ? 'alice' : 'jason',
      kind: item.className, w: box.width, h: box.height,
      visible: cs.visibility === 'visible' && cs.display !== 'none' && parseFloat(cs.opacity) > 0.9,
      hit: !!hit && (hit === b || b.contains(hit)),
      href: b.getAttribute('href'), download: b.getAttribute('download'),
      // Image buttons sit ON the thumbnail's corner (not beside / below it).
      onImage: (() => {
        const img = item.querySelector('img.attachment');
        if (!img) return null;
        const i = img.getBoundingClientRect();
        return box.left >= i.left && box.right <= i.right && box.top >= i.top && box.bottom <= i.bottom;
      })(),
    };
  });
}"""


def test_alice_reply_renders_her_attachments(page):
    info = page.evaluate("""() => {
      const r = document.querySelector('alice-chat').shadowRoot;
      const b = [...r.querySelectorAll('.chat-bubble.alice')].pop();
      return {
        text: b.querySelector('.body').textContent,
        img: b.querySelector('img.attachment')?.naturalWidth || 0,
        video: !!b.querySelector('video'),
        chip: b.querySelector('.att-file .attachment-chip')?.textContent || '',
      };
    }""")
    assert "final render" in info["text"]
    assert info["img"] == 1600  # full-resolution source
    assert info["video"] is True
    assert "quote.pdf" in info["chip"]
    _shot(page, "chat")


def test_files_have_visible_44px_download_media_do_not(page):
    buttons = page.evaluate(BUTTONS)
    assert len(buttons) == 5, buttons  # Jason: png + log; Alice: png + mp4 + pdf
    assert {b["from"] for b in buttons} == {"alice", "jason"}
    for b in buttons:
        if "att-image" in b["kind"] or "att-video" in b["kind"]:
            assert b.get("missing"), b  # tap → viewer; Download lives there
            continue
        assert not b.get("missing"), b
        assert b["w"] >= 44 and b["h"] >= 44, b
        assert b["visible"] and b["hit"], b  # no hover needed, nothing on top
        assert "download=1" in b["href"] and b["download"], b
    assert sum(1 for b in buttons if not b.get("missing")) == 2


def test_download_saves_original_filename_and_bytes(page):
    r = page.evaluate_handle("() => document.querySelector('alice-chat').shadowRoot")
    btn = r.evaluate_handle(
        "r => [...r.querySelectorAll('.chat-bubble.alice .att-file .att-dl')][0]")
    url0 = page.url
    with page.expect_download() as dl:
        btn.as_element().click()
    d = dl.value
    assert d.suggested_filename == "quote.pdf"
    assert Path(d.path()).read_bytes() == b"%PDF-1.4\n% fake\n"
    assert page.url == url0
    # Server side: every attachment URL serves Content-Disposition: attachment.
    heads = page.evaluate("""async () => {
      const r = document.querySelector('alice-chat').shadowRoot;
      const out = [];
      for (const a of r.querySelectorAll('.chat-bubble .att-dl')) {
        const res = await fetch(a.href);
        out.push([a.getAttribute('download'), res.status, res.headers.get('content-disposition')]);
      }
      return out;
    }""")
    for name, status, cd in heads:
        assert status == 200 and cd.startswith("attachment;") and name in cd, (name, cd)


VIEW_JS = """() => {
  const r = document.querySelector('alice-chat').shadowRoot;
  const lb = r.querySelector('.lightbox'), cur = r.querySelector('.lb-slide.current');
  const shown = (el) => !el.hidden && getComputedStyle(el).display !== 'none';
  const dl = r.querySelector('.lb-dl');
  return {open: !lb.hidden, count: r.querySelector('.lb-count').textContent,
          name: r.querySelector('.lb-name').textContent,
          kind: cur ? (cur.querySelector('video') ? 'video' : 'image') : null,
          dl: dl.getAttribute('href'), dlTarget: dl.getAttribute('target'),
          next: shown(r.querySelector('.lb-next')), prev: shown(r.querySelector('.lb-prev'))};
}"""

# Synthetic touch sequence on the viewer (same fields the handlers read; works
# on every engine, unlike the Touch constructor).
SWIPE_JS = """async ([dx, dy, ms]) => {
  const r = document.querySelector('alice-chat').shadowRoot;
  const stage = r.querySelector('.lightbox .lb-stage');
  const target = r.querySelector('.lb-slide.current') || stage;
  const b = stage.getBoundingClientRect();
  const x0 = b.left + b.width / 2, y0 = b.top + b.height / 2;
  const fire = (type, x, y, down) => {
    const t = {identifier: 1, target, clientX: x, clientY: y, pageX: x, pageY: y, screenX: x, screenY: y};
    const ev = new Event(type, {bubbles: true, cancelable: true, composed: true});
    Object.defineProperty(ev, 'touches', {value: down ? [t] : []});
    Object.defineProperty(ev, 'changedTouches', {value: [t]});
    target.dispatchEvent(ev);
  };
  const steps = 8;
  fire('touchstart', x0, y0, true);
  for (let i = 1; i <= steps; i++) {
    await new Promise(res => setTimeout(res, ms / steps));
    fire('touchmove', x0 + dx * i / steps, y0 + dy * i / steps, true);
  }
  fire('touchend', x0 + dx, y0 + dy, false);
  await new Promise(res => setTimeout(res, 450));
}"""


def _open_alice_image(page):
    page.evaluate("""() => document.querySelector('alice-chat').shadowRoot
      .querySelector('.chat-bubble.alice .attachment-link').scrollIntoView({block: 'center'})""")
    link = page.locator("alice-chat .chat-bubble.alice .attachment-link").first
    link.tap() if page.touch else link.click()
    page.locator("alice-chat .lightbox").wait_for(state="visible", timeout=5000)
    page.wait_for_function(
        "() => document.querySelector('alice-chat').shadowRoot"
        ".querySelector('.lb-slide.current .lb-img')?.naturalWidth > 0")


def _swipe(page, dx, dy, ms=250):
    page.evaluate(SWIPE_JS, [dx, dy, ms])
    return page.evaluate(VIEW_JS)


def test_tap_image_opens_full_screen_gallery(page):
    url0 = page.url
    page.evaluate("() => { window.__sameDoc = 1; }")
    _open_alice_image(page)
    m = page.evaluate("""() => {
      const r = document.querySelector('alice-chat').shadowRoot;
      const lb = r.querySelector('.lightbox'), img = r.querySelector('.lb-slide.current .lb-img');
      const box = (el) => { const b = el.getBoundingClientRect(); return {w: b.width, h: b.height, top: b.top, left: b.left}; };
      return {lb: box(lb), img: box(img), natural: img.naturalWidth, vw: innerWidth, vh: innerHeight,
              close: box(r.querySelector('.lb-close')), dl: box(r.querySelector('.lb-dl'))};
    }""")
    v = page.evaluate(VIEW_JS)
    assert v["open"] and v["kind"] == "image" and v["name"] == "render-final.png"
    assert v["count"] == "2 / 3"  # Jason's png, Alice's png, Alice's mp4
    assert m["natural"] == 1600
    assert m["lb"]["w"] == pytest.approx(m["vw"], abs=1) and m["lb"]["h"] == pytest.approx(m["vh"], abs=1)
    assert m["img"]["w"] >= min(m["vw"], 1600) - 2 or m["img"]["h"] >= m["vh"] * 0.6
    assert m["close"]["w"] >= 44 and m["close"]["h"] >= 44
    assert m["dl"]["w"] >= 44 and m["dl"]["h"] >= 44 and "download=1" in v["dl"]
    assert v["dlTarget"] is None  # browser tab: a plain download
    cd = page.evaluate("(u) => fetch(u).then(r => r.headers.get('content-disposition'))", v["dl"])
    assert cd.startswith("attachment;") and "render-final.png" in cd
    assert page.url == url0 and page.evaluate("() => window.__sameDoc") == 1
    _shot(page, "lightbox")
    page.locator("alice-chat .lb-close").click()
    page.locator("alice-chat .lightbox").wait_for(state="hidden", timeout=5000)
    assert page.url == url0 and page.evaluate("() => window.__sameDoc") == 1


def test_swipe_pages_and_swipe_up_closes(page):
    if not page.touch:
        pytest.skip("touch profile only")
    url0 = page.url
    _open_alice_image(page)
    v = _swipe(page, -200, 0)
    assert (v["count"], v["kind"], v["name"]) == ("3 / 3", "video", "walkthrough.mp4"), v
    _shot(page, "viewer-video")
    v = _swipe(page, -200, 0)  # past the end: stays
    assert v["count"] == "3 / 3", v
    v = _swipe(page, 200, 0)
    v = _swipe(page, 200, 30)  # mostly horizontal still pages, doesn't close
    assert v["open"] and (v["count"], v["name"]) == ("1 / 3", "IMG_2041.png"), v
    v = _swipe(page, 0, 260)  # swipe DOWN never closes
    assert v["open"] and v["count"] == "1 / 3", v
    v = _swipe(page, -20, 40)  # tiny drag snaps back
    assert v["open"] and v["count"] == "1 / 3", v
    v = _swipe(page, 30, -220)  # mostly vertical UP: closes, no paging
    assert not v["open"], v
    assert page.url == url0


def test_real_touch_swipe_chromium(page):
    """Real CDP touch events (passive / preventDefault wiring) on the emulated iPhone 13."""
    if page.profile != "iphone13-chromium":
        pytest.skip("Chromium touch emulation only")
    _open_alice_image(page)
    cdp = page.context.new_cdp_session(page)
    vw, vh = page.evaluate("() => [innerWidth, innerHeight]")

    def drag(x0, y0, x1, y1):
        cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": x0, "y": y0}]})
        for i in range(1, 9):
            cdp.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": [
                {"x": x0 + (x1 - x0) * i / 8, "y": y0 + (y1 - y0) * i / 8}]})
            page.wait_for_timeout(25)
        cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
        page.wait_for_timeout(450)
        return page.evaluate(VIEW_JS)

    # Start on the backdrop band under the bar (not on the picture / player).
    v = drag(vw * 0.8, vh - 30, vw * 0.2, vh - 30)
    assert v["count"] == "3 / 3", v
    v = drag(vw / 2, vh - 30, vw / 2, vh - 330)
    assert not v["open"], v


def test_desktop_arrows_keys_backdrop(page):
    if page.touch:
        pytest.skip("desktop only")
    _open_alice_image(page)
    v = page.evaluate(VIEW_JS)
    assert v["next"] and v["prev"]
    page.locator("alice-chat .lb-next").click()
    page.wait_for_timeout(350)
    v = page.evaluate(VIEW_JS)
    assert (v["count"], v["kind"], v["next"]) == ("3 / 3", "video", False), v
    page.keyboard.press("ArrowLeft")
    page.wait_for_timeout(350)
    page.keyboard.press("ArrowLeft")
    page.wait_for_timeout(350)
    v = page.evaluate(VIEW_JS)
    assert (v["count"], v["prev"]) == ("1 / 3", False), v
    page.keyboard.press("Escape")
    assert not page.evaluate(VIEW_JS)["open"]
    _open_alice_image(page)
    vw, vh = page.evaluate("() => [innerWidth, innerHeight]")
    page.mouse.click(vw / 2, vh - 6)  # backdrop below the picture
    page.wait_for_timeout(200)
    assert not page.evaluate(VIEW_JS)["open"]


def test_video_full_screen_button_opens_viewer(page):
    page.evaluate("""() => document.querySelector('alice-chat').shadowRoot
      .querySelector('.chat-bubble.alice .att-full').scrollIntoView({block: 'center'})""")
    btn = page.locator("alice-chat .chat-bubble.alice .att-full").first
    box = btn.bounding_box()
    assert box["width"] >= 44 and box["height"] >= 44
    btn.tap() if page.touch else btn.click()
    page.locator("alice-chat .lightbox").wait_for(state="visible", timeout=5000)
    v = page.evaluate(VIEW_JS)
    assert (v["count"], v["kind"], v["name"]) == ("3 / 3", "video", "walkthrough.mp4"), v
    assert page.evaluate("""() => document.querySelector('alice-chat').shadowRoot
      .querySelector('.lb-slide.current video').controls""")
    page.locator("alice-chat .lb-close").click()


def test_standalone_app_never_replaces_document(standalone_page):
    """Home-screen app: file download, file chip and viewer download keep the app."""
    page = standalone_page
    url0 = page.url
    assert page.evaluate("() => navigator.standalone === true && matchMedia('(display-mode: standalone)').matches")
    page.evaluate("() => { window.__sameDoc = 1; }")
    ctx = page.context
    for sel in (".chat-bubble.alice .att-file .att-dl", ".chat-bubble.alice .att-file .attachment-chip"):
        page.evaluate("(s) => document.querySelector('alice-chat').shadowRoot.querySelector(s)"
                      ".scrollIntoView({block: 'center'})", sel)
        loc = page.locator("alice-chat " + sel).first
        loc.tap() if page.touch else loc.click()
        page.wait_for_timeout(800)
        assert page.url == url0 and page.evaluate("() => window.__sameDoc") == 1, sel
        assert loc.get_attribute("target") == "_blank", sel
    _open_alice_image(page)
    v = page.evaluate(VIEW_JS)
    assert v["dlTarget"] == "_blank", v
    dl = page.locator("alice-chat .lb-dl")
    dl.tap() if page.touch else dl.click()
    page.wait_for_timeout(800)
    assert page.url == url0 and page.evaluate("() => window.__sameDoc") == 1
    assert page.evaluate(VIEW_JS)["open"]  # still in the viewer, app intact
    _shot(page, "standalone-viewer")
    for p in ctx.pages:
        if p is not page:
            p.close()


def _shares(page):
    return page.evaluate("() => window.__shares")


def test_phone_download_opens_share_sheet_not_open_with(share_page):
    """iPhone: viewer Download → share sheet with the image File (Save Image)."""
    page = share_page
    if not page.touch:
        pytest.skip("phone profiles")
    url0 = page.url
    page.evaluate("() => { window.__sameDoc = 1; }")
    n_pages = len(page.context.pages)
    _open_alice_image(page)
    assert page.evaluate("""() => getComputedStyle(document.querySelector('alice-chat').shadowRoot
      .querySelector('.lb-share')).display""") == "none"  # Download IS share here
    dl = page.locator("alice-chat .lb-dl")
    _shot(page, "share-viewer")
    dl.tap()
    page.wait_for_function("() => window.__shares.length > 0", timeout=5000)
    got = _shares(page)[-1]
    assert got == {"name": "render-final.png", "type": "image/png",
                   "size": len(page.blobs["render-final.png"]), "n": 1}, got
    assert page.url == url0 and page.evaluate("() => window.__sameDoc") == 1
    assert len(page.context.pages) == n_pages  # no sheet / tab opened
    assert page.evaluate(VIEW_JS)["open"]  # still in the viewer, app intact
    # Video: fetched on tap, then the share sheet (Save Video).
    _swipe(page, -200, 0)
    dl.tap()
    page.wait_for_function("() => window.__shares.length > 1", timeout=10000)
    assert _shares(page)[-1]["name"] == "walkthrough.mp4"
    assert page.url == url0 and len(page.context.pages) == n_pages


def test_phone_file_download_shares_and_retries_after_lapsed_activation(share_page):
    page = share_page
    if not page.touch:
        pytest.skip("phone profiles")
    url0 = page.url
    n_pages = len(page.context.pages)
    sel = ".chat-bubble.alice .att-file .att-dl"
    page.evaluate("(s) => document.querySelector('alice-chat').shadowRoot.querySelector(s)"
                  ".scrollIntoView({block: 'center'})", sel)
    btn = page.locator("alice-chat " + sel).first
    page.evaluate("() => { window.__shareReject = 'NotAllowedError'; }")
    btn.tap()
    page.wait_for_function("() => window.__shares.length > 0", timeout=5000)
    page.wait_for_timeout(100)
    assert btn.get_attribute("data-share") == "ready"
    assert btn.locator(".dl-label").text_content() == "Save"
    _shot(page, "share-file-ready")
    btn.tap()  # bytes cached: shares straight away
    page.wait_for_function("() => window.__shares.length > 1", timeout=5000)
    got = _shares(page)[-1]
    assert got["name"] == "quote.pdf" and got["size"] == len(b"%PDF-1.4\n% fake\n"), got
    assert btn.get_attribute("data-share") == "" and btn.locator(".dl-label").text_content() == "Download"
    assert page.url == url0 and len(page.context.pages) == n_pages


def test_desktop_keeps_plain_download_even_with_web_share(share_page):
    page = share_page
    if page.touch:
        pytest.skip("desktop only")
    btn = page.locator("alice-chat .chat-bubble.alice .att-file .att-dl").first
    with page.expect_download() as dl:
        btn.click()
    assert dl.value.suggested_filename == "quote.pdf"
    assert _shares(page) == []


def test_inline_image_is_long_press_savable(share_page):
    """A real same-origin <img>, nothing on top, iOS callout on, no bubble menu."""
    page = share_page
    info = page.evaluate("""() => {
      const r = document.querySelector('alice-chat').shadowRoot;
      const img = r.querySelector('.chat-bubble.alice img.attachment');
      img.scrollIntoView({block: 'center'});
      const b = img.getBoundingClientRect();
      const hit = r.elementFromPoint(b.left + b.width / 2, b.top + b.height / 2);
      const cs = getComputedStyle(img);
      return {tag: img.tagName, sameOrigin: new URL(img.src).origin === location.origin,
              hit: hit === img, callout: cs.webkitTouchCallout ?? cs.getPropertyValue('-webkit-touch-callout'),
              bg: getComputedStyle(img.parentElement).backgroundImage,
              linkHref: img.closest('a') && img.closest('a').getAttribute('href')};
    }""")
    assert info["tag"] == "IMG" and info["sameOrigin"] and info["hit"], info
    assert info["bg"] == "none", info
    if page.touch:
        assert info["linkHref"] is None, info  # bare image: Save to Photos menu, not link menu
        if info["callout"]:  # WebKit exposes it; Chromium doesn't
            assert info["callout"] == "default", info
        # Long-press (pointerdown held past the menu delay) stays the OS's.
        img = page.locator("alice-chat .chat-bubble.alice img.attachment").first
        box = img.bounding_box()
        page.evaluate("""([x, y]) => {
          const r = document.querySelector('alice-chat').shadowRoot;
          const img = r.querySelector('.chat-bubble.alice img.attachment');
          img.dispatchEvent(new PointerEvent('pointerdown', {bubbles: true, composed: true,
            pointerType: 'touch', clientX: x, clientY: y, isPrimary: true}));
        }""", [box["x"] + box["width"] / 2, box["y"] + box["height"] / 2])
        page.wait_for_timeout(900)
        assert page.evaluate("""() => { const s = document.querySelector('alice-chat').shadowRoot
          .querySelector('.msg-sheet-backdrop'); return !!s && !s.hidden
          && getComputedStyle(s).display !== 'none'; }""") is False
        page.evaluate("""() => document.querySelector('alice-chat').shadowRoot
          .querySelector('.chat-bubble.alice img.attachment').dispatchEvent(
            new PointerEvent('pointerup', {bubbles: true, composed: true, pointerType: 'touch'}))""")
        # Tap still opens the viewer.
        _open_alice_image(page)
    else:
        assert info["linkHref"], info  # desktop: middle-click / new tab still work
    _shot(page, "share-chat")
