"""alice-console home-screen app (PWA): manifest, icons, head tags.

The manifest and icons are public (fetched before login, and by the OS
installer without the console session) and must be served byte-for-byte.
"""
from __future__ import annotations

import json
import secrets
import struct
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

_CONSOLE_DIR = Path(__file__).resolve().parents[1] / "apps" / "alice-console"
sys.path.insert(0, str(_CONSOLE_DIR))

main = pytest.importorskip("backend.main")
sec = pytest.importorskip("backend.security")

FRONTEND = _CONSOLE_DIR / "frontend"
MANIFEST = FRONTEND / "manifest.webmanifest"


@pytest.fixture
def client(tmp_path, monkeypatch):
    # A real auth file so the session gate is live (no session cookie sent).
    f = tmp_path / "auth.json"
    f.write_text(json.dumps({
        "username": "jason", "hash": "x", "salt": "x",
        "session_key": secrets.token_urlsafe(32),
    }))
    monkeypatch.setattr(main, "AUTH_FILE", f)
    main.app.dependency_overrides.pop(main.require_session, None)
    return TestClient(main.app, base_url="http://testserver", client=("127.0.0.1", 40000))


def _png_size(data: bytes) -> tuple[int, int]:
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    return struct.unpack(">II", data[16:24])


def test_manifest_required_fields():
    m = json.loads(MANIFEST.read_text())
    assert m["name"] == "Alice" and m["short_name"] == "Alice"
    assert m["display"] == "standalone"
    assert m["start_url"] == "/" and m["scope"] == "/"
    for k in ("background_color", "theme_color"):
        assert m[k].startswith("#") and len(m[k]) == 7
    icons = {(i["sizes"], i.get("purpose", "any")): i for i in m["icons"]}
    assert {("192x192", "any"), ("512x512", "any"), ("512x512", "maskable")} <= set(icons)
    for (sizes, _), icon in icons.items():
        assert icon["type"] == "image/png"
        # Every icon URL is a served, public route backed by a real PNG of that size.
        assert icon["src"] in main._PWA_FILES and icon["src"] in sec.PUBLIC_PATHS
        rel, _ = main._PWA_FILES[icon["src"]]
        w, h = _png_size((FRONTEND / rel).read_bytes())
        assert f"{w}x{h}" == sizes


def test_assets_served_without_session(client):
    for url, (rel, ctype) in main._PWA_FILES.items():
        r = client.get(url)
        assert r.status_code == 200, url
        assert r.content == (FRONTEND / rel).read_bytes(), url
        assert r.headers["content-type"].startswith(ctype), url
        assert r.headers["cache-control"] == "no-cache", url
    assert _png_size(client.get("/apple-touch-icon.png").content) == (180, 180)
    # A neighbour under /icons/ is still gated — the allowlist is per file.
    assert client.get("/icons/other.png").status_code == 401


@pytest.mark.parametrize("page", ["index.html", "login.html"])
def test_head_tags(page):
    html = (FRONTEND / page).read_text()
    for tag in (
        '<link rel="manifest" href="/manifest.webmanifest" crossorigin="use-credentials">',
        '<link rel="apple-touch-icon" sizes="180x180" href="/apple-touch-icon.png">',
        '<meta name="apple-mobile-web-app-capable" content="yes">',
        '<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">',
        '<meta name="apple-mobile-web-app-title" content="Alice">',
        '<meta name="theme-color"',
        "viewport-fit=cover",
    ):
        assert tag in html, (page, tag)


def test_login_page_links_manifest(client):
    r = client.get("/login")
    assert r.status_code == 200
    assert 'rel="manifest"' in r.text and "apple-touch-icon" in r.text
