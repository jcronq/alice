"""Tests for ``mount_alice_chat`` — StaticFiles wiring."""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from web_components.alice_chat import DEFAULT_PREFIX, mount_alice_chat, alice_chat_static_dir


def _app() -> FastAPI:
    app = FastAPI()
    mount_alice_chat(app)
    return app


def test_default_prefix_matches_readme():
    assert DEFAULT_PREFIX == "/shared/alice-chat"


def test_entry_js_served():
    c = TestClient(_app())
    r = c.get(f"{DEFAULT_PREFIX}/alice-chat.js")
    assert r.status_code == 200
    # Starlette's TypeMap labels .js as application/javascript on
    # modern Python; older versions may say text/javascript. Both are
    # valid; either is MDN-blessed. Just confirm it's a JS media type.
    ctype = r.headers.get("content-type", "")
    assert "javascript" in ctype, ctype
    body = r.text
    assert "customElements.define(\"alice-chat\"" in body
    assert "attachShadow" in body


def test_helpers_js_served():
    c = TestClient(_app())
    r = c.get(f"{DEFAULT_PREFIX}/chat-helpers.js")
    assert r.status_code == 200
    assert "export" in r.text
    assert "shouldSubmitOnKey" in r.text


def test_manifest_json_served():
    c = TestClient(_app())
    r = c.get(f"{DEFAULT_PREFIX}/manifest.json")
    assert r.status_code == 200
    import json
    data = json.loads(r.text)
    assert data["name"] == "alice-chat"
    assert "alice-chat.js" in data["assets"]


def test_marked_bundle_served():
    c = TestClient(_app())
    r = c.get(f"{DEFAULT_PREFIX}/marked.min.js")
    assert r.status_code == 200


def test_custom_prefix():
    app = FastAPI()
    mount_alice_chat(app, prefix="/web/chat")
    c = TestClient(app)
    r = c.get("/web/chat/alice-chat.js")
    assert r.status_code == 200
    # default prefix should NOT be mounted when a custom one was used
    r2 = c.get(f"{DEFAULT_PREFIX}/alice-chat.js")
    assert r2.status_code == 404


def test_static_dir_points_to_src():
    p = alice_chat_static_dir()
    assert p.is_dir()
    assert (p / "alice-chat.js").is_file()
    assert (p / "chat-helpers.js").is_file()
    assert (p / "manifest.json").is_file()
