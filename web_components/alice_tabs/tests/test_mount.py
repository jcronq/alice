"""Tests for ``mount_alice_tabs`` — StaticFiles wiring.

Mirrors the alice_chat equivalent so the shape stays one source of truth.
"""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from web_components.alice_tabs import (
    DEFAULT_PREFIX,
    alice_tabs_static_dir,
    mount_alice_tabs,
)


def _app() -> FastAPI:
    app = FastAPI()
    mount_alice_tabs(app)
    return app


def test_default_prefix_matches_readme():
    assert DEFAULT_PREFIX == "/shared/alice-tabs"


def test_entry_js_served():
    c = TestClient(_app())
    r = c.get(f"{DEFAULT_PREFIX}/alice-tabs.js")
    assert r.status_code == 200
    ctype = r.headers.get("content-type", "")
    assert "javascript" in ctype, ctype
    body = r.text
    assert "customElements.define(\"alice-tabs\"" in body
    assert "attachShadow" in body


def test_helpers_js_served():
    c = TestClient(_app())
    r = c.get(f"{DEFAULT_PREFIX}/tabs-helpers.js")
    assert r.status_code == 200
    assert "export" in r.text
    assert "navKeyIntent" in r.text


def test_manifest_json_served():
    c = TestClient(_app())
    r = c.get(f"{DEFAULT_PREFIX}/manifest.json")
    assert r.status_code == 200
    import json
    data = json.loads(r.text)
    assert data["name"] == "alice-tabs"
    assert "alice-tabs.js" in data["assets"]
    assert "tabs-helpers.js" in data["assets"]


def test_custom_prefix():
    app = FastAPI()
    mount_alice_tabs(app, prefix="/web/tabs")
    c = TestClient(app)
    r = c.get("/web/tabs/alice-tabs.js")
    assert r.status_code == 200
    # default prefix should NOT be mounted when a custom one was used
    r2 = c.get(f"{DEFAULT_PREFIX}/alice-tabs.js")
    assert r2.status_code == 404


def test_static_dir_points_to_src():
    p = alice_tabs_static_dir()
    assert p.is_dir()
    assert (p / "alice-tabs.js").is_file()
    assert (p / "tabs-helpers.js").is_file()
    assert (p / "manifest.json").is_file()


def test_js_has_etag_header():
    # StaticFiles ships an ETag for cache validation — the host can put a
    # CDN in front without the asset silently churning.
    c = TestClient(_app())
    r = c.get(f"{DEFAULT_PREFIX}/alice-tabs.js")
    assert r.status_code == 200
    assert r.headers.get("etag"), "StaticFiles should set an ETag"
