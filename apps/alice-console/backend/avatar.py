"""Profile picture for the top-bar avatar (Account tab → Profile picture).

Stored per user as ``<auth dir>/avatars/<user>.webp`` — the console's
per-host data dir (aimax1 ``~/.config/alice-console``, Bazzite
``~/.config/alice-console-experimental``), never the deployed tree. Each
host keeps its own picture; nothing syncs them.

Uploads (jpg/png/webp, heic/heif when ``pillow-heif`` is importable) are
decoded with Pillow — the declared type must be an image type *and* the
bytes must decode as one of the allowed formats — EXIF-rotated,
center-cropped to a square, resized to 256 px and re-encoded as webp, so
the served file is always one we produced. Served only behind the
session gate; ``/api/me`` carries ``avatar_version`` (content hash) for
cache-busting ``?v=`` URLs.
"""
from __future__ import annotations

import hashlib
import io
import os
import re
from pathlib import Path
from types import ModuleType
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, Response

MAX_UPLOAD_BYTES = 15 * 1024 * 1024  # a full-res iPhone photo is ~3-8 MB
MAX_PIXELS = 50_000_000  # decompression-bomb guard (50 MP)
SIZE = 256
ALLOWED_TYPES = {
    "image/jpeg", "image/jpg", "image/pjpeg", "image/png", "image/webp",
    "image/heic", "image/heif", "image/heic-sequence", "image/heif-sequence",
}
ALLOWED_FORMATS = {"JPEG", "PNG", "WEBP", "HEIF"}
HEIC_TYPES = {"image/heic", "image/heif", "image/heic-sequence", "image/heif-sequence"}


def heic_supported() -> bool:
    try:
        import pillow_heif  # noqa: F401
    except Exception:
        return False
    return True


def _register_heif() -> None:
    try:
        import pillow_heif

        pillow_heif.register_heif_opener()
    except Exception:
        pass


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


def process_image(data: bytes, content_type: str = "") -> bytes:
    """Validate + normalise an upload → 256x256 webp bytes.

    Raises ``ValueError(msg, status)`` on anything we won't accept."""
    from PIL import Image, ImageOps, UnidentifiedImageError

    ctype = (content_type or "").split(";")[0].strip().lower()
    if ctype and ctype not in ALLOWED_TYPES and ctype != "application/octet-stream":
        raise ValueError("Pick a JPEG, PNG, WebP or HEIC image.", 415)
    if not data:
        raise ValueError("Empty file.", 400)
    if len(data) > MAX_UPLOAD_BYTES:
        raise ValueError(f"Image too large (max {MAX_UPLOAD_BYTES // (1024 * 1024)} MB).", 413)
    _register_heif()
    try:
        img = Image.open(io.BytesIO(data))
        fmt = (img.format or "").upper()
        if fmt not in ALLOWED_FORMATS:
            raise ValueError("Pick a JPEG, PNG, WebP or HEIC image.", 415)
        w, h = img.size
        if w * h > MAX_PIXELS:
            raise ValueError("Image has too many pixels.", 413)
        img.load()
    except ValueError:
        raise
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, SyntaxError):
        if ctype in HEIC_TYPES and not heic_supported():
            raise ValueError("HEIC isn't supported on this console — pick a JPEG or PNG.", 415)
        raise ValueError("That file isn't a readable image.", 415)
    img = ImageOps.exif_transpose(img)
    img = img.convert("RGBA" if ("A" in img.getbands() or "transparency" in img.info) else "RGB")
    img = ImageOps.fit(img, (SIZE, SIZE), method=Image.Resampling.LANCZOS, centering=(0.5, 0.5))
    out = io.BytesIO()
    img.save(out, format="WEBP", quality=86, method=4)
    return out.getvalue()


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as f:
        f.write(data)
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def register(app: FastAPI, m: ModuleType) -> None:
    require_session = m.require_session

    @app.get("/api/account/avatar")
    async def get_avatar(request: Request, s: dict[str, Any] = Depends(require_session)) -> Response:
        p = avatar_path(m, s["u"])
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
            webp = process_image(data, file.content_type or "")
        except ValueError as e:
            msg, status = e.args if len(e.args) == 2 else (str(e), 400)
            raise HTTPException(status_code=status, detail=msg)
        _write_atomic(avatar_path(m, s["u"]), webp)
        return JSONResponse({"ok": True, "avatar_version": hashlib.sha256(webp).hexdigest()[:12]})

    @app.post("/api/account/avatar/delete")
    async def delete_avatar(s: dict[str, Any] = Depends(require_session)) -> JSONResponse:
        avatar_path(m, s["u"]).unlink(missing_ok=True)
        return JSONResponse({"ok": True, "avatar_version": None})
