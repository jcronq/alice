"""alice-console asset cache policy: pages carry content-hash ``?v=`` on
every asset URL and are ``no-cache``; versioned assets are immutable;
unversioned ones (ES-module imports) always revalidate. An unversioned
alice-chat.js once outlived a deploy on Jason's iPhone."""
from __future__ import annotations

import hashlib
import importlib
import re
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

_CONSOLE_DIR = Path(__file__).resolve().parents[1] / "apps" / "alice-console"
sys.path.insert(0, str(_CONSOLE_DIR))
try:
    main = importlib.import_module("backend.main")
except ImportError as e:
    pytest.skip(f"alice-console deps missing: {e}", allow_module_level=True)

REPO = Path(__file__).resolve().parents[1]


def _sha12(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()[:12]


def _file_for(url: str) -> Path:
    if url.startswith("/shared/alice-chat/"):
        return REPO / "web_components/alice_chat/src" / url.split("/shared/alice-chat/", 1)[1]
    return _CONSOLE_DIR / "frontend" / url.lstrip("/")


@pytest.fixture
def client():
    main.app.dependency_overrides[main.require_session] = lambda: {"u": "t", "exp": 9999}
    try:
        with TestClient(main.app) as c:
            yield c
    finally:
        main.app.dependency_overrides.pop(main.require_session, None)


def test_login_page_versions_every_asset_and_is_no_cache(client):
    r = client.get("/login")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-cache"
    urls = re.findall(r'(?:src|href)="(/[^"]+\.(?:js|css))(?:\?v=([0-9a-f]{12}))?"', r.text)
    assert urls
    for url, v in urls:
        assert v == _sha12(_file_for(url)), url


def test_index_versions_shared_chat_bundle(monkeypatch):
    monkeypatch.setattr(main, "_session_ok", lambda s: True)
    with TestClient(main.app) as c:
        r = c.get("/", cookies={main.SESSION_COOKIE: "x"})
    assert r.status_code == 200 and r.headers["cache-control"] == "no-cache"
    v = _sha12(REPO / "web_components/alice_chat/src/alice-chat.js")
    assert f'src="/shared/alice-chat/alice-chat.js?v={v}"' in r.text
    assert re.search(r'src="/app\.js\?v=[0-9a-f]{12}"', r.text)
    # Every local .js/.css reference is versioned.
    assert not re.findall(r'(?:src|href)="/[^"?]+\.(?:js|css)"', r.text)


@pytest.mark.parametrize("url", ["/app.js", "/style.css", "/shared/alice-chat/alice-chat.js",
                                 "/shared/alice-chat/chat-helpers.js"])
def test_asset_cache_headers(client, url):
    r = client.get(url)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-cache"
    assert r.headers.get("etag") or r.headers.get("last-modified")
    r = client.get(url + "?v=abcdef012345")
    assert r.headers["cache-control"] == "private, max-age=31536000, immutable"


def test_version_changes_with_content(tmp_path):
    f = tmp_path / "a.js"
    f.write_text("one")
    v1 = main.asset_version(f)
    f.write_text("two!")
    assert main.asset_version(f) != v1


def test_deploy_strip_matches_served_page(client):
    """deploy.sh compares served /login minus ``?v=…`` with the commit file."""
    served = client.get("/login").text
    stripped = re.sub(r'\?v=[0-9a-f]{12}"', '"', served)
    assert stripped == (_CONSOLE_DIR / "frontend/login.html").read_text()


def test_shared_module_imports_are_versioned(client):
    r = client.get("/shared/alice-chat/alice-chat.js?v=abcdef012345")
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/javascript")
    v = _sha12(REPO / "web_components/alice_chat/src/chat-helpers.js")
    assert f'from "./chat-helpers.js?v={v}"' in r.text
    assert 'from "./chat-helpers.js"' not in r.text
    # deploy.sh strips ?v= and compares with the commit's bytes.
    src = (REPO / "web_components/alice_chat/src/alice-chat.js").read_text()
    assert re.sub(r'\?v=[0-9a-f]{12}"', '"', r.text) == src
