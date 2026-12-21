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


@pytest.mark.parametrize("fmt,ctype", [("PNG", "image/png"), ("WEBP", "image/webp"), ("JPEG", "image/jpeg"),
                                       ("GIF", "image/gif"), ("BMP", "image/bmp"), ("TIFF", "image/tiff")])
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


# ---------- broad formats (2026-12-21: iPhone selfie got a 415) ----------

def _mpo() -> bytes:
    """A JPEG with an MPF second image — how iPhone HDR JPEGs carry the
    gain map. Pillow reports these as format "MPO"; the old allowlist
    (JPEG/PNG/WEBP/HEIF) rejected them with "Pick a JPEG…" (415)."""
    buf = io.BytesIO()
    Image.new("RGB", (400, 300), (200, 30, 30)).save(
        buf, format="MPO", save_all=True, append_images=[Image.new("RGB", (40, 30), (0, 0, 0))])
    assert Image.open(io.BytesIO(buf.getvalue())).format == "MPO"
    return buf.getvalue()


def _heic(bits: int = 8) -> bytes:
    heif = pytest.importorskip("pillow_heif")
    np = pytest.importorskip("numpy")
    if bits == 8:
        buf = io.BytesIO()
        heif.from_pillow(Image.open(io.BytesIO(_img("PNG", (400, 300))))).save(buf, quality=90)
        return buf.getvalue()
    arr = np.zeros((300, 400, 3), dtype=np.uint16)
    arr[..., 0] = 60000          # red …
    arr[:, :130, 0] = 0
    arr[:, :130, 2] = 60000      # … with a blue left strip
    buf = io.BytesIO()
    heif.from_bytes(mode="RGB;16", size=(400, 300), data=arr.tobytes()).save(buf, quality=-1)
    return buf.getvalue()


@pytest.mark.parametrize("ctype", ["image/jpeg", "", "application/octet-stream", "image/heic", "text/plain"])
def test_mpo_jpeg_accepted_whatever_the_declared_type(ctype):
    assert Image.open(io.BytesIO(avatar.process_image(_mpo(), ctype))).size == (256, 256)


@pytest.mark.parametrize("bits", [8, 10])
@pytest.mark.parametrize("ctype", ["image/heic", "image/heif", "", "application/octet-stream", "image/jpeg"])
def test_heic_accepted_incl_10bit(bits, ctype):
    data = _heic(bits)
    img = avatar.decode(data, ctype, "IMG_0001.HEIC")
    assert img.mode == "RGB" and img.size == (400, 300)
    r, g, b = img.getpixel((350, 150))
    assert r > 150 and b < 60          # HDR range mapped to 8-bit, not clipped/black
    assert img.getpixel((10, 150))[2] > 200
    assert Image.open(io.BytesIO(avatar.process_image(data, ctype))).size == (256, 256)


def test_avif_accepted():
    from PIL import features
    if not features.check("avif"):
        pytest.skip("Pillow built without AVIF")
    buf = io.BytesIO()
    Image.open(io.BytesIO(_img("PNG"))).save(buf, format="AVIF")
    assert avatar.sniff(buf.getvalue()) == "AVIF"
    assert Image.open(io.BytesIO(avatar.process_image(buf.getvalue(), ""))).size == (256, 256)


def test_animated_gif_takes_first_frame():
    frames = [Image.new("RGB", (64, 64), c) for c in ((250, 0, 0), (0, 250, 0), (0, 0, 250))]
    buf = io.BytesIO()
    frames[0].save(buf, format="GIF", save_all=True, append_images=frames[1:], duration=50)
    r, g, b = avatar.decode(buf.getvalue()).getpixel((30, 30))
    assert r > 200 and g < 40 and b < 40


def test_16bit_grayscale_png_scaled_not_clipped():
    im = Image.new("I;16", (50, 50), 32768)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    v = avatar.decode(buf.getvalue()).getpixel((5, 5))
    assert 100 < v[0] < 160


def test_exif_rotation_applied():
    im = Image.new("RGB", (400, 200), (200, 30, 30))
    exif = im.getexif()
    exif[0x0112] = 6  # rotate 90 CW on display
    buf = io.BytesIO()
    im.save(buf, format="JPEG", exif=exif)
    assert avatar.decode(buf.getvalue()).size == (200, 400)


def test_eps_not_opened_even_if_pillow_could():
    with pytest.raises(ValueError) as e:
        avatar.decode(b"%!PS-Adobe-3.0 EPSF-3.0\n%%BoundingBox: 0 0 10 10\n", "image/png")
    assert e.value.args[1] == 415


def test_reject_logs_metadata_and_names_what_it_saw(caplog):
    caplog.set_level("WARNING", logger="alice-console.avatar")
    with pytest.raises(ValueError) as e:
        avatar.decode(b"\0\0\0\x14ftypqt  \0\0\0\0" + b"\0" * 64, "video/quicktime", "IMG_1.MOV")
    assert e.value.args[1] == 415 and "QuickTime" in e.value.args[0]
    rec = caplog.records[-1].getMessage()
    assert "ctype='video/quicktime'" in rec and "ext='.mov'" in rec and "bytes=" in rec
    assert "head=0000001466747970" in rec


def test_broken_jpeg_message_names_jpeg():
    with pytest.raises(ValueError) as e:
        avatar.decode(b"\xff\xd8\xff\xe0" + b"\0" * 50, "image/jpeg")
    assert "JPEG" in e.value.args[0]


def test_byte_cap_is_25mb():
    assert avatar.MAX_UPLOAD_BYTES == 25 * 1024 * 1024


# ---------- crop rect ----------

@pytest.mark.parametrize("crop,want", [
    ({"x": 0.1, "y": 0.2, "w": 0.5, "h": 0.5}, (0.1, 0.2, 0.5, 0.5)),
    ({"x": -0.2, "y": 0, "w": 0.5, "h": 2}, (0.0, 0.0, 0.5, 1.0)),
    ({"x": 0.8, "y": 0.8, "w": 0.5, "h": 0.5}, (0.8, 0.8, 0.2, 0.2)),
    ({"x": 0, "y": 0, "w": 1, "h": 1}, (0.0, 0.0, 1.0, 1.0)),
])
def test_parse_crop_clamps(crop, want):
    assert avatar.parse_crop(crop) == pytest.approx(want)


@pytest.mark.parametrize("crop", [
    None, [], {"x": 0, "y": 0, "w": 1}, {"x": "0", "y": 0, "w": 1, "h": 1},
    {"x": float("nan"), "y": 0, "w": 1, "h": 1}, {"x": 0, "y": 0, "w": float("inf"), "h": 1},
    {"x": True, "y": 0, "w": 1, "h": 1}, {"x": 0, "y": 0, "w": 0, "h": 1}, {"x": 1, "y": 0, "w": 0.5, "h": 0.5},
])
def test_parse_crop_rejects(crop):
    with pytest.raises(ValueError) as e:
        avatar.parse_crop(crop)
    assert e.value.args[1] == 400


def test_crop_to_avatar_uses_the_rect():
    prev, media, w, h = avatar.make_preview(_img("PNG", (900, 300)), "image/png")
    assert media == "image/jpeg" and (w, h) == (900, 300)
    # left third is blue: crop the left square → blue avatar
    out = Image.open(io.BytesIO(avatar.crop_to_avatar(prev, (0.0, 0.0, 300 / 900, 1.0))))
    r, g, b = out.convert("RGB").getpixel((128, 128))
    assert out.size == (256, 256) and b > 200 and r < 60


def test_preview_is_downscaled_and_browser_displayable():
    prev, media, w, h = avatar.make_preview(_heic(10) if avatar.heic_supported() else _img("JPEG"), "")
    assert media == "image/jpeg" and Image.open(io.BytesIO(prev)).format == "JPEG"
    big, _, bw, bh = avatar.make_preview(_img("JPEG", (4000, 3000)), "image/jpeg")
    assert max(bw, bh) <= avatar.PREVIEW_EDGE and Image.open(io.BytesIO(big)).size == (bw, bh)


def test_preview_keeps_transparency_as_png():
    _, media, _, _ = avatar.make_preview(_img("PNG", mode="RGBA", color=(0, 0, 0, 0)), "image/png")
    assert media == "image/png"


# ---------- preview → save flow ----------

@pytest.fixture(autouse=True)
def _clear_pending():
    avatar.PENDING.clear()
    yield
    avatar.PENDING.clear()


def _preview(c, data, name="p.png", ctype="image/png"):
    return c.post("/api/account/avatar/preview", files={"file": (name, data, ctype)})


def test_preview_then_save_roundtrip(client, tmp_path):
    r = _preview(client, _img("PNG", (900, 300)))
    assert r.status_code == 200, r.text
    j = r.json()
    assert (j["width"], j["height"]) == (900, 300)
    # nothing saved yet
    assert client.get("/api/me").json()["avatar_version"] is None
    got = client.get(f"/api/account/avatar/preview/{j['token']}")
    assert got.status_code == 200 and got.headers["content-type"] == "image/jpeg"
    assert "no-store" in got.headers["cache-control"]

    s = client.post("/api/account/avatar/save", json={"token": j["token"], "crop": {"x": 0, "y": 0, "w": 1 / 3, "h": 1}})
    assert s.status_code == 200, s.text
    v = s.json()["avatar_version"]
    assert client.get("/api/me").json()["avatar_version"] == v
    av = Image.open(io.BytesIO(client.get("/api/account/avatar").content)).convert("RGB")
    assert av.size == (256, 256) and av.getpixel((128, 128))[2] > 200  # the blue left strip
    # token is single-use
    assert client.post("/api/account/avatar/save", json={"token": j["token"], "crop": {"x": 0, "y": 0, "w": 1, "h": 1}}).status_code == 410


@pytest.mark.parametrize("ctype", ["", "application/octet-stream", "image/heic", "video/quicktime"])
def test_preview_accepts_any_declared_type(client, ctype):
    assert _preview(client, _mpo(), "IMG_0001.JPG", ctype or "application/octet-stream").status_code == 200


def test_preview_heic_10bit_over_http(client):
    r = _preview(client, _heic(10), "IMG_0001.HEIC", "image/heic")
    assert r.status_code == 200, r.text


def test_preview_rejects_non_image_with_detected_kind(client):
    r = _preview(client, b"%PDF-1.7\n" + b"x" * 100, "doc.pdf", "image/jpeg")
    assert r.status_code == 415 and "PDF" in r.json()["detail"]


def test_save_bad_crop_is_400_and_keeps_token(client):
    tok = _preview(client, _img("PNG")).json()["token"]
    assert client.post("/api/account/avatar/save", json={"token": tok, "crop": {"x": "a"}}).status_code == 400
    assert client.post("/api/account/avatar/save", json={"token": tok, "crop": {"x": 0, "y": 0, "w": 1, "h": 1}}).status_code == 200


def test_save_unknown_or_missing_token_410(client):
    assert client.post("/api/account/avatar/save", json={"token": "nope", "crop": {"x": 0, "y": 0, "w": 1, "h": 1}}).status_code == 410
    assert client.post("/api/account/avatar/save", json={"crop": {"x": 0, "y": 0, "w": 1, "h": 1}}).status_code == 410
    assert client.get("/api/me").json()["avatar_version"] is None


def test_token_expires(client, monkeypatch):
    t = [1000.0]
    monkeypatch.setattr(avatar.time, "monotonic", lambda: t[0])
    tok = _preview(client, _img("PNG")).json()["token"]
    t[0] += avatar.PENDING_TTL + 1
    assert client.get(f"/api/account/avatar/preview/{tok}").status_code == 404
    assert client.post("/api/account/avatar/save", json={"token": tok, "crop": {"x": 0, "y": 0, "w": 1, "h": 1}}).status_code == 410


def test_token_bound_to_user():
    tok = avatar.PENDING.put("jason", b"x", "image/jpeg")
    assert avatar.PENDING.get("katie", tok) is None
    avatar.PENDING.pop("katie", tok)
    assert avatar.PENDING.get("jason", tok) == (b"x", "image/jpeg")


def test_new_preview_replaces_old_for_same_user():
    a = avatar.PENDING.put("jason", b"a", "image/jpeg")
    b = avatar.PENDING.put("jason", b"b", "image/jpeg")
    assert avatar.PENDING.get("jason", a) is None and avatar.PENDING.get("jason", b) == (b"b", "image/jpeg")


def test_pending_store_is_bounded():
    toks = [avatar.PENDING.put(f"u{i}", b"x", "image/jpeg") for i in range(avatar.PENDING_MAX + 3)]
    live = [t for i, t in enumerate(toks) if avatar.PENDING.get(f"u{i}", t)]
    assert len(live) == avatar.PENDING_MAX and toks[-1] in live


def test_preview_routes_need_session(client):
    tok = _preview(client, _img("PNG")).json()["token"]
    anon = TestClient(main.app, base_url="http://testserver")
    assert anon.post("/api/account/avatar/preview", files={"file": ("p.png", _img("PNG"), "image/png")}).status_code == 401
    assert anon.get(f"/api/account/avatar/preview/{tok}").status_code == 401
    assert anon.post("/api/account/avatar/save", json={"token": tok, "crop": {"x": 0, "y": 0, "w": 1, "h": 1}}).status_code == 401
