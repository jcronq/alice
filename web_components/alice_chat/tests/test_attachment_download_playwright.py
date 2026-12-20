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
* EVERY attachment (both sides) has a visible download button, ≥44×44,
  not hover-only, not covered (hit-test at its centre).
* Clicking it downloads under the original filename (``Content-
  Disposition: attachment``) with the right bytes.
* Tapping an image opens the full-size lightbox (download + 44px close).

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


PROFILES = [
    pr for pr in (("desktop", "chromium", None), ("iphone", "webkit", "iPhone 15 Pro"))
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
        "_start_podman_turn")}
    main.CHAT_MODE = "podman-exec"
    main.CHAT_ATTACH_DIR = tmp / "staged"
    main.CHAT_PODMAN_LOG = tmp / "chat.jsonl"
    main._start_podman_turn = lambda prompt, *a, **k: None  # composer sends never run a turn
    main._load_auth = lambda: {"session_key": "c2Vzc2lvbg"}
    main._verify_session = lambda key, s: {"u": "jason", "exp": 9_999_999_999}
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


@pytest.fixture(params=PROFILES, ids=[p[0] for p in PROFILES])
def page(request, pw, console_url):
    pid, bname, device = request.param
    base, blobs = console_url
    browser = getattr(pw, bname).launch()
    opts = dict(pw.devices[device]) if device else {"viewport": {"width": 1280, "height": 800}}
    ctx = browser.new_context(accept_downloads=True, color_scheme="dark", **opts)
    host = base.split("//", 1)[1].split(":")[0]
    ctx.add_cookies([{"name": "alice_console_session", "value": "x", "domain": host, "path": "/"}])
    pg = ctx.new_page()
    pg.goto(base + "/#chat", wait_until="domcontentloaded")
    pg.wait_for_function(
        "() => { const r = document.querySelector('alice-chat')?.shadowRoot;"
        " return r && r.querySelectorAll('.chat-bubble.alice .att-dl').length >= 3 }",
        timeout=20000)
    # Let images/video posters load before measuring.
    pg.wait_for_function(
        "() => [...document.querySelector('alice-chat').shadowRoot"
        ".querySelectorAll('img.attachment')].every(i => i.complete && i.naturalWidth > 0)",
        timeout=20000)
    pg.wait_for_timeout(300)
    pg.profile = pid  # type: ignore[attr-defined]
    pg.blobs = blobs  # type: ignore[attr-defined]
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
    if (!b) return {missing: true, from: bubble.className};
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


def test_every_attachment_has_visible_44px_download(page):
    buttons = page.evaluate(BUTTONS)
    assert len(buttons) == 5, buttons  # Jason: png + log; Alice: png + mp4 + pdf
    assert {b["from"] for b in buttons} == {"alice", "jason"}
    for b in buttons:
        assert not b.get("missing"), b
        assert b["w"] >= 44 and b["h"] >= 44, b
        assert b["visible"] and b["hit"], b  # no hover needed, nothing on top
        assert "download=1" in b["href"] and b["download"], b
        if "att-image" in b["kind"]:
            assert b["onImage"] is True, b


def test_download_saves_original_filename_and_bytes(page):
    r = page.evaluate_handle("() => document.querySelector('alice-chat').shadowRoot")
    btn = r.evaluate_handle(
        "r => [...r.querySelectorAll('.chat-bubble.alice .att-image .att-dl')][0]")
    with page.expect_download() as dl:
        btn.as_element().click()
    d = dl.value
    assert d.suggested_filename == "render-final.png"
    assert Path(d.path()).read_bytes() == page.blobs["render-final.png"]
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


def test_tap_image_opens_full_size_lightbox(page):
    page.evaluate("""() => {
      const r = document.querySelector('alice-chat').shadowRoot;
      [...r.querySelectorAll('.chat-bubble.alice .attachment-link')][0].scrollIntoView({block:'center'});
    }""")
    link = page.locator("alice-chat .chat-bubble.alice .attachment-link").first
    link.click()
    lb = page.locator("alice-chat .lightbox")
    lb.wait_for(state="visible", timeout=5000)
    page.wait_for_function(
        "() => document.querySelector('alice-chat').shadowRoot.querySelector('.lb-img').naturalWidth > 0")
    m = page.evaluate("""() => {
      const r = document.querySelector('alice-chat').shadowRoot;
      const lb = r.querySelector('.lightbox'), img = r.querySelector('.lb-img');
      const box = (el) => { const b = el.getBoundingClientRect(); return {w: b.width, h: b.height, top: b.top, left: b.left}; };
      return {lb: box(lb), img: box(img), natural: img.naturalWidth, vw: innerWidth, vh: innerHeight,
              close: box(r.querySelector('.lb-close')), dl: box(r.querySelector('.lb-dl')),
              dlHref: r.querySelector('.lb-dl').getAttribute('href'),
              name: r.querySelector('.lb-name').textContent};
    }""")
    assert m["natural"] == 1600
    assert m["lb"]["w"] == pytest.approx(m["vw"], abs=1) and m["lb"]["h"] == pytest.approx(m["vh"], abs=1)
    assert m["img"]["w"] >= min(m["vw"], 1600) - 2  # fills the width it has
    assert m["close"]["w"] >= 44 and m["close"]["h"] >= 44
    assert m["dl"]["w"] >= 44 and m["dl"]["h"] >= 44 and "download=1" in m["dlHref"]
    assert m["name"] == "render-final.png"
    _shot(page, "lightbox")
    page.locator("alice-chat .lb-close").click()
    lb.wait_for(state="hidden", timeout=5000)
