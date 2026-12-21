"""alice-console profile picture: upload → validate → crop/resize → webp,
served behind the session gate with a content-hash version; remove falls
back to the letter."""
from __future__ import annotations

import base64
import io
import json
import secrets
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

PIL = pytest.importorskip("PIL")
from PIL import Image  # noqa: E402

_CONSOLE_DIR = Path(__file__).resolve().parents[1] / "apps" / "alice-console"
sys.path.insert(0, str(_CONSOLE_DIR))
main = pytest.importorskip("backend.main")
sec = pytest.importorskip("backend.security")
from backend import avatar  # noqa: E402

PASSWORD = "correct horse battery"


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _img(fmt: str, size=(400, 200), mode="RGB", color=(200, 30, 30)) -> bytes:
    im = Image.new(mode, size, color)
    # left third blue so we can tell the crop is centered
    im.paste((0, 0, 255) if mode == "RGB" else (0, 0, 255, 255), (0, 0, size[0] // 3, size[1]))
    buf = io.BytesIO()
    im.save(buf, format=fmt)
    return buf.getvalue()


@pytest.fixture
def client(tmp_path, monkeypatch):
    salt = secrets.token_bytes(16)
    f = tmp_path / "cfg" / "auth.json"
    f.parent.mkdir()
    f.write_text(json.dumps({
        "username": "jason", "hash": _b64(main._scrypt(PASSWORD, salt)),
        "salt": _b64(salt), "session_key": _b64(secrets.token_bytes(32)),
    }))
    monkeypatch.setattr(main, "AUTH_FILE", f)
    main.app.dependency_overrides.pop(main.require_session, None)
    sec.LIMITER.reset()
    c = TestClient(main.app, base_url="http://testserver")
    assert c.post("/login", data={"username": "jason", "password": PASSWORD}, follow_redirects=False).status_code in (200, 302, 303)
    yield c
    sec.LIMITER.reset()


def _upload(c, data: bytes, name="p.png", ctype="image/png"):
    return c.post("/api/account/avatar", files={"file": (name, data, ctype)})


def test_process_image_crops_center_and_resizes_to_256_webp():
    out = avatar.process_image(_img("JPEG", (900, 300)), "image/jpeg")
    im = Image.open(io.BytesIO(out))
    assert im.format == "WEBP" and im.size == (256, 256)
    # 900x300 → center 300x300 square is all red (blue strip is x<300)
    r, g, b = im.convert("RGB").getpixel((5, 128))
    assert r > 150 and b < 80


@pytest.mark.parametrize("fmt,ctype", [("PNG", "image/png"), ("WEBP", "image/webp"), ("JPEG", "image/jpeg")])
def test_process_image_accepts_formats(fmt, ctype):
    assert Image.open(io.BytesIO(avatar.process_image(_img(fmt), ctype))).size == (256, 256)


def test_process_image_keeps_alpha():
    out = avatar.process_image(_img("PNG", mode="RGBA", color=(0, 0, 0, 0)), "image/png")
    assert "A" in Image.open(io.BytesIO(out)).getbands()


@pytest.mark.parametrize("data,ctype,status", [
    (b"<svg xmlns='http://www.w3.org/2000/svg'/>", "image/svg+xml", 415),
    (b"<html>hi</html>", "image/png", 415),
    (b"GIF89a" + b"\0" * 40, "image/png", 415),
    (b"", "image/png", 400),
])
def test_process_image_rejects(data, ctype, status):
    with pytest.raises(ValueError) as e:
        avatar.process_image(data, ctype)
    assert e.value.args[1] == status


def test_process_image_rejects_gif_even_if_decodable():
    buf = io.BytesIO()
    Image.new("RGB", (10, 10)).save(buf, format="GIF")
    with pytest.raises(ValueError):
        avatar.process_image(buf.getvalue(), "image/png")


def test_process_image_size_cap(monkeypatch):
    monkeypatch.setattr(avatar, "MAX_UPLOAD_BYTES", 100)
    with pytest.raises(ValueError) as e:
        avatar.process_image(_img("PNG"), "image/png")
    assert e.value.args[1] == 413


def test_process_image_pixel_cap(monkeypatch):
    monkeypatch.setattr(avatar, "MAX_PIXELS", 100)
    with pytest.raises(ValueError) as e:
        avatar.process_image(_img("PNG"), "image/png")
    assert e.value.args[1] == 413


def test_heic_without_decoder_says_so(monkeypatch):
    monkeypatch.setattr(avatar, "heic_supported", lambda: False)
    monkeypatch.setattr(avatar, "_register_heif", lambda: None)
    with pytest.raises(ValueError) as e:
        avatar.process_image(b"\0\0\0\x18ftypheic" + b"\0" * 64, "image/heic")
    assert e.value.args[1] == 415 and "HEIC" in e.value.args[0]


def test_upload_serve_remove_roundtrip(client, tmp_path):
    assert client.get("/api/me").json()["avatar_version"] is None
    assert client.get("/api/account/avatar").status_code == 404

    r = _upload(client, _img("PNG"))
    assert r.status_code == 200, r.text
    v = r.json()["avatar_version"]
    assert v and client.get("/api/me").json()["avatar_version"] == v

    stored = tmp_path / "cfg" / "avatars" / "jason.webp"
    assert stored.exists() and (stored.stat().st_mode & 0o777) == 0o600

    got = client.get(f"/api/account/avatar?v={v}")
    assert got.status_code == 200 and got.headers["content-type"] == "image/webp"
    assert "immutable" in got.headers["cache-control"]
    assert "no-cache" in client.get("/api/account/avatar").headers["cache-control"]
    assert Image.open(io.BytesIO(got.content)).size == (256, 256)

    # a new picture → a new version
    v2 = _upload(client, _img("JPEG", color=(10, 200, 10)), "p.jpg", "image/jpeg").json()["avatar_version"]
    assert v2 != v

    assert client.post("/api/account/avatar/delete").status_code == 200
    assert not stored.exists()
    assert client.get("/api/me").json()["avatar_version"] is None
    assert client.get("/api/account/avatar").status_code == 404


def test_upload_rejects_non_image_and_keeps_old(client):
    v = _upload(client, _img("PNG")).json()["avatar_version"]
    r = _upload(client, b"<script>alert(1)</script>", "x.html", "text/html")
    assert r.status_code == 415
    assert client.get("/api/me").json()["avatar_version"] == v


def test_avatar_routes_need_session(client):
    anon = TestClient(main.app, base_url="http://testserver")
    assert anon.get("/api/account/avatar").status_code == 401
    assert anon.post("/api/account/avatar", files={"file": ("p.png", _img("PNG"), "image/png")}).status_code == 401
    assert anon.post("/api/account/avatar/delete").status_code == 401
