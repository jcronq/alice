"""Profile picture for the top-bar avatar (Account tab → Profile picture).

Stored per user as ``<auth dir>/avatars/<principal id>.webp`` — the console's
per-host data dir (aimax1 ``~/.config/alice-console``, Bazzite
``~/.config/alice-console-experimental``), never the deployed tree. Each
host keeps its own picture; nothing syncs them.

Two-step flow (the frontend's crop dialog):

1. ``POST /api/account/avatar/preview`` (multipart ``file``) — the bytes
   are sniffed, never trusted by declared type: anything Pillow can decode
   from a fixed format list (JPEG incl. MPO/HDR-gain-map JPEGs, PNG, WebP,
   HEIC/HEIF via ``pillow-heif``, AVIF, GIF, BMP, TIFF, JPEG 2000) is
   decoded, first/primary frame, EXIF-rotated, HDR/16-bit → 8-bit sRGB,
   downscaled to ≤ ``PREVIEW_EDGE`` px and held in memory under a
   short-lived per-user token. Returns ``{token, width, height}``; the
   browser shows ``GET /api/account/avatar/preview/<token>`` (a JPEG/PNG
   every browser can render — HEIC isn't displayable outside Safari).
2. ``POST /api/account/avatar/save`` ``{token, crop: {x, y, w, h}}`` —
   crop rect in normalized 0-1 coords of that preview, clamped; the
   server crops, resizes to 256 px and re-encodes webp, so the served file
   is always one we produced. Nothing is saved before this call.

``POST /api/account/avatar`` (multipart, one shot, center crop) stays for
API clients. Served only behind the session gate; ``/api/me`` carries
``avatar_version`` (content hash) for cache-busting ``?v=`` URLs.
"""
from __future__ import annotations

import hashlib
import io
import logging
import math
import os
import re
import secrets
import threading
import time
from pathlib import Path
from types import ModuleType
from typing import Any

from fastapi import Body, Depends, FastAPI, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, Response

log = logging.getLogger("alice-console.avatar")

MAX_UPLOAD_BYTES = 25 * 1024 * 1024  # 48 MP iPhone HEIC / ProRAW-JPEG fits
MAX_PIXELS = 100_000_000  # decompression-bomb guard (100 MP)
SIZE = 256
PREVIEW_EDGE = 1600
PENDING_TTL = 15 * 60
PENDING_MAX = 6
# Pillow openers we let near user bytes. Deliberately not "anything Pillow
# can open": EPS shells out to ghostscript, and the long tail (FITS, PSD,
# WMF, ...) is attack surface no phone or desktop picker produces. MPO is
# returned by the JPEG opener (iPhone HDR JPEGs carry the gain map as an
# MPF second image), so it needs no entry here.
OPEN_FORMATS = ("JPEG", "PNG", "WEBP", "HEIF", "AVIF", "GIF", "BMP", "TIFF", "JPEG2000")
_KNOWN_IMAGE_KINDS = ("JPEG", "PNG", "GIF", "WebP", "BMP", "HEIC", "AVIF", "TIFF/DNG")


def heic_supported() -> bool:
    try:
        import pillow_heif  # noqa: F401
    except Exception:
        return False
    return True


def _register_heif() -> None:
    try:
        import pillow_heif

        # primary image only; 10/12-bit HDR → 8-bit (pillow-heif's default)
        pillow_heif.register_heif_opener(thumbnails=False, depth_images=False, aux_images=False)
    except Exception:
        pass


def sniff(data: bytes) -> str:
    """Best-effort human name for what the bytes look like (messages + logs
    only — the decode itself never trusts it)."""
    h = data[:64]
    if h.startswith(b"\xff\xd8\xff"):
        return "JPEG"
    if h.startswith(b"\x89PNG\r\n\x1a\n"):
        return "PNG"
    if h[:6] in (b"GIF87a", b"GIF89a"):
        return "GIF"
    if h[:4] == b"RIFF" and h[8:12] == b"WEBP":
        return "WebP"
    if h[:2] == b"BM":
        return "BMP"
    if h[:4] in (b"II*\0", b"MM\0*"):
        return "TIFF/DNG"
    if h[4:8] == b"ftyp":
        brand = h[8:12]
        if brand in (b"avif", b"avis"):
            return "AVIF"
        if brand in (b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"mif1", b"msf1", b"MiHE"):
            return "HEIC"
        if brand == b"qt  ":
            return "a QuickTime video (Live Photo?)"
        return "a video (%s)" % brand.decode("latin-1").strip()
    if h.startswith(b"%PDF"):
        return "a PDF"
    low = h.lstrip().lower()
    if low.startswith((b"<svg", b"<?xml")):
        return "an SVG/XML file"
    if low.startswith((b"<!doctype", b"<html")):
        return "a web page"
    return "unknown"


def _reject(data: bytes, content_type: str, filename: str, exc: BaseException | None,
            msg: str, status: int) -> ValueError:
    ext = os.path.splitext(filename or "")[1].lower()[:12]
    log.warning(
        "avatar rejected: status=%s ctype=%r ext=%r bytes=%d head=%s detected=%s exc=%r",
        status, content_type, ext, len(data), data[:16].hex(), sniff(data), exc,
    )
    return ValueError(msg, status)


def _to_srgb(img: Any) -> Any:
    """Convert an embedded ICC profile (iPhone: Display P3) to sRGB, best effort."""
    icc = img.info.get("icc_profile")
    if not icc or img.mode not in ("RGB", "RGBA"):
        return img
    try:
        from PIL import ImageCms

        src = ImageCms.ImageCmsProfile(io.BytesIO(icc))
        out = ImageCms.profileToProfile(img, src, ImageCms.createProfile("sRGB"), outputMode=img.mode)
        if out is not None:
            img = out
    except Exception:
        pass
    img.info.pop("icc_profile", None)
    return img


def _to_8bit(img: Any) -> Any:
    """Any Pillow mode → 8-bit RGB or RGBA (RGBA only if some pixel is see-through)."""
    if img.mode in ("I;16", "I;16B", "I;16L", "I;16N", "I"):
        hi = img.convert("I")
        scale = 255.0 / 65535.0 if hi.getextrema()[1] > 255 else 1.0
        img = hi.point(lambda v: v * scale).convert("L")
    elif img.mode == "F":
        img = img.convert("L")
    if img.mode not in ("RGB", "RGBA"):
        has_alpha = "A" in img.getbands() or "transparency" in img.info
        img = img.convert("RGBA" if has_alpha else "RGB")
    if img.mode == "RGBA" and img.getextrema()[3][0] == 255:
        img = img.convert("RGB")  # fully opaque → drop alpha
    return img


def decode(data: bytes, content_type: str = "", filename: str = "") -> Any:
    """Bytes → upright 8-bit sRGB RGB/RGBA ``PIL.Image`` (first/primary frame).

    The declared type and filename are advisory only (logged on reject).
    Raises ``ValueError(msg, status)`` on anything we won't accept."""
    from PIL import Image, ImageOps

    if not data:
        raise _reject(data, content_type, filename, None, "Empty file.", 400)
    if len(data) > MAX_UPLOAD_BYTES:
        raise _reject(data, content_type, filename, None,
                      f"Image too large (max {MAX_UPLOAD_BYTES // (1024 * 1024)} MB).", 413)
    _register_heif()
    kind = sniff(data)
    try:
        Image.init()  # unregistered names in formats= raise KeyError (no pillow-heif → no HEIF)
        img = Image.open(io.BytesIO(data), formats=[f for f in OPEN_FORMATS if f in Image.OPEN])
        w, h = img.size
        if w * h > MAX_PIXELS:
            raise _reject(data, content_type, filename, None, "Image has too many pixels.", 413)
        if getattr(img, "n_frames", 1) > 1:
            img.seek(0)
        if img.format in ("JPEG", "MPO"):
            img.draft("RGB", (PREVIEW_EDGE, PREVIEW_EDGE))  # DCT-scaled decode: fast on 48 MP
        img.load()
        img = ImageOps.exif_transpose(img)
        img = _to_srgb(_to_8bit(img))
    except ValueError:
        raise
    except Image.DecompressionBombError as e:
        raise _reject(data, content_type, filename, e, "Image has too many pixels.", 413)
    except Exception as e:  # noqa: BLE001 — any decoder failure is a 415
        if kind == "HEIC" and not heic_supported():
            raise _reject(data, content_type, filename, e,
                          "HEIC isn't supported on this console yet — pick a JPEG or PNG.", 415)
        if kind == "unknown":
            msg = "That file isn't a picture we can read."
        elif kind in _KNOWN_IMAGE_KINDS:
            art = "an" if kind[0] in "AEIOU" else "a"
            msg = f"That looks like {art} {kind} picture, but it couldn't be decoded — try another photo or a screenshot of it."
        else:
            msg = f"That looks like {kind}, not a picture."
        raise _reject(data, content_type, filename, e, msg, 415)
    return img


def _encode_webp(img: Any) -> bytes:
    out = io.BytesIO()
    img.save(out, format="WEBP", quality=86, method=4)
    return out.getvalue()


def process_image(data: bytes, content_type: str = "", filename: str = "") -> bytes:
    """One shot: upload → center-cropped 256x256 webp bytes."""
    from PIL import Image, ImageOps

    img = decode(data, content_type, filename)
    img = ImageOps.fit(img, (SIZE, SIZE), method=Image.Resampling.LANCZOS, centering=(0.5, 0.5))
    return _encode_webp(img)


def make_preview(data: bytes, content_type: str = "", filename: str = "") -> tuple[bytes, str, int, int]:
    """Upload → (preview bytes, media type, width, height), ≤ PREVIEW_EDGE px,
    in a format every browser displays (JPEG, or PNG when transparent)."""
    from PIL import Image

    img = decode(data, content_type, filename)
    img.thumbnail((PREVIEW_EDGE, PREVIEW_EDGE), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    if img.mode == "RGBA":
        img.save(out, format="PNG")
        media = "image/png"
    else:
        img.save(out, format="JPEG", quality=90)
        media = "image/jpeg"
    return out.getvalue(), media, img.width, img.height


def parse_crop(crop: Any) -> tuple[float, float, float, float]:
    """Validate + clamp a normalized crop rect. Raises ValueError(msg, 400)."""
    if not isinstance(crop, dict):
        raise ValueError("Missing crop.", 400)
    vals = []
    for k in ("x", "y", "w", "h"):
        v = crop.get(k)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
            raise ValueError(f"Bad crop value for {k}.", 400)
        vals.append(float(v))
    x, y, w, h = vals
    x = min(max(x, 0.0), 1.0)
    y = min(max(y, 0.0), 1.0)
    w = min(max(w, 0.0), 1.0 - x)
    h = min(max(h, 0.0), 1.0 - y)
    if w <= 0.0 or h <= 0.0:
        raise ValueError("Crop is empty.", 400)
    return x, y, w, h


def crop_to_avatar(preview: bytes, crop: tuple[float, float, float, float]) -> bytes:
    """Crop the stored preview to the normalized rect → 256x256 webp."""
    from PIL import Image, ImageOps

    img = Image.open(io.BytesIO(preview))
    img.load()
    W, H = img.size
    x, y, w, h = crop
    left, top = min(round(x * W), W - 1), min(round(y * H), H - 1)
    right = min(max(left + 1, round((x + w) * W)), W)
    bottom = min(max(top + 1, round((y + h) * H)), H)
    img = img.crop((left, top, right, bottom))
    # the dialog sends a square; anything else is center-fit, never stretched
    img = ImageOps.fit(img, (SIZE, SIZE), method=Image.Resampling.LANCZOS, centering=(0.5, 0.5))
    return _encode_webp(img)


class _Pending:
    """In-memory preview store: token → (user, expires, bytes, media).

    One uvicorn process per console, so memory is enough; a restart between
    preview and Save just means "pick the picture again"."""

    def __init__(self) -> None:
        self._d: dict[str, tuple[str, float, bytes, str]] = {}
        self._lock = threading.Lock()

    def _gc(self, now: float) -> None:
        for t in [t for t, v in self._d.items() if v[1] <= now]:
            del self._d[t]

    def put(self, user: str, data: bytes, media: str) -> str:
        now = time.monotonic()
        tok = secrets.token_urlsafe(18)
        with self._lock:
            self._gc(now)
            for t in [t for t, v in self._d.items() if v[0] == user]:
                del self._d[t]  # one pending picture per user
            while len(self._d) >= PENDING_MAX:
                del self._d[min(self._d, key=lambda t: self._d[t][1])]
            self._d[tok] = (user, now + PENDING_TTL, data, media)
        return tok

    def get(self, user: str, tok: str) -> tuple[bytes, str] | None:
        with self._lock:
            self._gc(time.monotonic())
            v = self._d.get(tok or "")
        if not v or v[0] != user:
            return None
        return v[2], v[3]

    def pop(self, user: str, tok: str) -> None:
        with self._lock:
            v = self._d.get(tok or "")
            if v and v[0] == user:
                del self._d[tok]

    def clear(self) -> None:
        with self._lock:
            self._d.clear()


PENDING = _Pending()


def _safe_user(u: str) -> str:
    s = re.sub(r"[^a-z0-9_-]", "_", (u or "").lower())[:64]
    return s or "_"


def avatar_path(m: ModuleType, user: str) -> Path:
    return Path(m.AUTH_FILE).parent / "avatars" / f"{_safe_user(user)}.webp"


def avatar_version(m: ModuleType, user: str) -> str | None:
    try:
        return hashlib.sha256(avatar_path(m, user).read_bytes()).hexdigest()[:12]
    except OSError:
        return None


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as f:
        f.write(data)
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def _http(e: ValueError) -> HTTPException:
    msg, status = e.args if len(e.args) == 2 else (str(e), 400)
    return HTTPException(status_code=status, detail=msg)


def register(app: FastAPI, m: ModuleType) -> None:
    from starlette.concurrency import run_in_threadpool

    require_session = m.require_session

    def _saved(user: str, webp: bytes) -> JSONResponse:
        _write_atomic(avatar_path(m, user), webp)
        return JSONResponse({"ok": True, "avatar_version": hashlib.sha256(webp).hexdigest()[:12]})

    @app.get("/api/account/avatar")
    async def get_avatar(request: Request, s: dict[str, Any] = Depends(require_session)) -> Response:
        p = avatar_path(m, m._session_principal(s).id)
        try:
            data = p.read_bytes()
        except OSError:
            raise HTTPException(status_code=404, detail="no avatar")
        cache = (
            "private, max-age=31536000, immutable"
            if request.query_params.get("v") == hashlib.sha256(data).hexdigest()[:12]
            else "private, no-cache"
        )
        return Response(data, media_type="image/webp", headers={"Cache-Control": cache})

    @app.post("/api/account/avatar")
    async def upload_avatar(file: UploadFile, s: dict[str, Any] = Depends(require_session)) -> JSONResponse:
        data = await file.read(MAX_UPLOAD_BYTES + 1)
        try:
            webp = await run_in_threadpool(process_image, data, file.content_type or "", file.filename or "")
        except ValueError as e:
            raise _http(e)
        return _saved(m._session_principal(s).id, webp)

    @app.post("/api/account/avatar/preview")
    async def preview_avatar(file: UploadFile, s: dict[str, Any] = Depends(require_session)) -> JSONResponse:
        data = await file.read(MAX_UPLOAD_BYTES + 1)
        try:
            prev, media, w, h = await run_in_threadpool(
                make_preview, data, file.content_type or "", file.filename or "")
        except ValueError as e:
            raise _http(e)
        return JSONResponse({"ok": True, "token": PENDING.put(m._session_principal(s).id, prev, media), "width": w, "height": h})

    @app.get("/api/account/avatar/preview/{token}")
    async def get_preview(token: str, s: dict[str, Any] = Depends(require_session)) -> Response:
        got = PENDING.get(m._session_principal(s).id, token)
        if not got:
            raise HTTPException(status_code=404, detail="Preview expired — pick the picture again.")
        return Response(got[0], media_type=got[1], headers={"Cache-Control": "private, no-store"})

    @app.post("/api/account/avatar/save")
    async def save_avatar(body: dict[str, Any] = Body(...),
                          s: dict[str, Any] = Depends(require_session)) -> JSONResponse:
        tok = body.get("token") if isinstance(body.get("token"), str) else ""
        got = PENDING.get(m._session_principal(s).id, tok)
        if not got:
            raise HTTPException(status_code=410, detail="Preview expired — pick the picture again.")
        try:
            crop = parse_crop(body.get("crop"))
        except ValueError as e:
            raise _http(e)
        webp = await run_in_threadpool(crop_to_avatar, got[0], crop)
        PENDING.pop(m._session_principal(s).id, tok)
        return _saved(m._session_principal(s).id, webp)

    @app.post("/api/account/avatar/delete")
    async def delete_avatar(s: dict[str, Any] = Depends(require_session)) -> JSONResponse:
        avatar_path(m, m._session_principal(s).id).unlink(missing_ok=True)
        return JSONResponse({"ok": True, "avatar_version": None})
