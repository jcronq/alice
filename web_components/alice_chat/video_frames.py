"""video_frames.py — make chat video attachments legible to a text+image model.

Alice's model can Read images but can't watch video. When a video lands
as a chat attachment, the uploading service keeps the original and calls
:func:`process_video`, which writes ``FRAME_COUNT`` evenly spaced JPEG
frames *next to* the video (``<video>.frame-01.jpg`` …) and returns its
duration / resolution / fps. :func:`describe_for_prompt` renders that
into the same "here is a path you can Read" listing image attachments
already use, so the speaking turn is backend-agnostic (Claude SDK on
aimax1, pi on Bazzite — both just see file paths).

Stdlib only (status-site runs on a bare python:alpine image). Needs
``ffmpeg`` + ``ffprobe`` on PATH where it runs; when they're missing or
fail, :func:`process_video` returns ``{"error": ...}`` instead of raising
so an upload never fails just because frames couldn't be made.

Where extraction runs (see web_components/alice_chat/PROJECT_PROFILE.md):
  * status-site (alice-status container, aimax1) — ffmpeg via ``apk add``
    in the container's boot command;
  * alice-console podman-exec mode (Bazzite host) — host ffmpeg.
"""

from __future__ import annotations

import json
import mimetypes
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable, Final

FRAME_COUNT: Final[int] = 8
FRAME_MAX_EDGE: Final[int] = 1280
FFMPEG_TIMEOUT_S: Final[float] = 60.0

# Video types every allowlist on the attach path accepts. ``.mov`` covers
# iPhone recordings (HEVC or H.264 in QuickTime); ``.m4v`` is what iOS
# "Save to Files" sometimes produces.
VIDEO_MIME_TYPES: Final[tuple[str, ...]] = (
    "video/mp4",
    "video/quicktime",
    "video/webm",
    "video/x-m4v",
)
VIDEO_EXTS: Final[tuple[str, ...]] = (".mp4", ".m4v", ".mov", ".webm")


def register_mimetypes() -> None:
    """Teach ``mimetypes`` the attachment types older Pythons miss.

    python:3.12-alpine has no ``/etc/mime.types``; HEIC/HEIF otherwise
    guess to ``None`` and fail every extension-based allowlist. Idempotent.
    """
    for ext, mime in (
        (".mov", "video/quicktime"),
        (".mp4", "video/mp4"),
        (".m4v", "video/x-m4v"),
        (".webm", "video/webm"),
        (".heic", "image/heic"),
        (".heif", "image/heif"),
    ):
        mimetypes.add_type(mime, ext)


register_mimetypes()


def is_video(name: str, content_type: str | None = None) -> bool:
    """True when ``name`` / ``content_type`` is a supported video type."""
    ctype = (content_type or "").split(";")[0].strip().lower()
    if ctype in VIDEO_MIME_TYPES:
        return True
    return os.path.splitext(str(name or ""))[1].lower() in VIDEO_EXTS


def ffmpeg_available() -> bool:
    return bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def _fraction(s: object) -> float:
    try:
        if isinstance(s, str) and "/" in s:
            n, d = s.split("/", 1)
            return float(n) / float(d) if float(d) else 0.0
        return float(s)  # type: ignore[arg-type]
    except (TypeError, ValueError, ZeroDivisionError):
        return 0.0


def _rotation(stream: dict[str, Any]) -> int:
    """Display rotation in degrees (iPhone portrait clips carry 90/-90)."""
    tags = stream.get("tags") or {}
    if "rotate" in tags:
        try:
            return int(float(tags["rotate"]))
        except (TypeError, ValueError):
            pass
    for sd in stream.get("side_data_list") or []:
        if "rotation" in sd:
            try:
                return int(float(sd["rotation"]))
            except (TypeError, ValueError):
                pass
    return 0


def probe(path: str | Path) -> dict[str, Any]:
    """``{duration_s, width, height, fps, codec}`` via ffprobe.

    ``width``/``height`` are the *displayed* size (rotation applied).
    Raises ``RuntimeError`` when ffprobe fails or finds no video stream.
    """
    proc = subprocess.run(
        [
            "ffprobe", "-v", "error", "-print_format", "json",
            "-show_format", "-show_streams", "-select_streams", "v:0",
            str(path),
        ],
        capture_output=True,
        timeout=FFMPEG_TIMEOUT_S,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            "ffprobe failed: " + proc.stderr.decode(errors="replace").strip()[-300:]
        )
    data = json.loads(proc.stdout or b"{}")
    streams = data.get("streams") or []
    if not streams:
        raise RuntimeError("no video stream")
    v = streams[0]
    width, height = int(v.get("width") or 0), int(v.get("height") or 0)
    if abs(_rotation(v)) % 180 == 90:
        width, height = height, width
    duration = _fraction((data.get("format") or {}).get("duration")) or _fraction(
        v.get("duration")
    )
    fps = _fraction(v.get("avg_frame_rate")) or _fraction(v.get("r_frame_rate"))
    return {
        "duration_s": round(duration, 3),
        "width": width,
        "height": height,
        "fps": round(fps, 3),
        "codec": str(v.get("codec_name") or ""),
    }


def frame_times(duration_s: float, count: int = FRAME_COUNT) -> list[float]:
    """``count`` evenly spaced timestamps — the midpoints of ``count``
    equal slices, so the first/last frames avoid black lead-in / fade-out.
    Unknown or zero duration → a single frame at 0."""
    if not duration_s or duration_s <= 0 or count <= 0:
        return [0.0]
    step = duration_s / count
    return [round(step * (i + 0.5), 3) for i in range(count)]


def frame_path(video: str | Path, index: int) -> Path:
    """``<video>.frame-NN.jpg`` — flat, next to the original (1-based)."""
    v = Path(video)
    return v.with_name(f"{v.name}.frame-{index:02d}.jpg")


def extract_frames(
    video: str | Path, times: list[float], max_edge: int = FRAME_MAX_EDGE
) -> list[dict[str, Any]]:
    """Write one JPEG per timestamp next to ``video``.

    Returns ``[{path, t}]`` for the frames that were actually written
    (a seek past the last decodable frame silently yields nothing).
    Frames are autorotated (ffmpeg default) and scaled so the long edge
    is at most ``max_edge``.
    """
    scale = (
        f"scale='if(gte(iw,ih),min({max_edge},iw),-2)':"
        f"'if(gte(iw,ih),-2,min({max_edge},ih))'"
    )
    out: list[dict[str, Any]] = []
    for i, t in enumerate(times, start=1):
        dest = frame_path(video, i)
        subprocess.run(
            [
                "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                "-ss", f"{t:.3f}", "-i", str(video),
                "-frames:v", "1", "-vf", scale, "-q:v", "3",
                str(dest),
            ],
            capture_output=True,
            timeout=FFMPEG_TIMEOUT_S,
            check=False,
        )
        if dest.is_file() and dest.stat().st_size > 0:
            try:
                dest.chmod(0o644)
            except OSError:
                pass
            out.append({"path": str(dest), "t": t})
    return out


def process_video(path: str | Path, count: int = FRAME_COUNT) -> dict[str, Any]:
    """Probe + extract frames for one stored video. Never raises.

    Success: ``{duration_s, width, height, fps, codec, frames: [{path, t}]}``
    (frame paths are real on-disk paths; callers alias them for the
    reader). Failure: ``{"error": "<why>", "frames": []}``.
    """
    if not ffmpeg_available():
        return {"error": "ffmpeg not installed where this upload was stored", "frames": []}
    try:
        meta = probe(path)
        meta["frames"] = extract_frames(path, frame_times(meta["duration_s"], count))
        if not meta["frames"]:
            meta["error"] = "no frames could be decoded"
        return meta
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as e:
        return {"error": str(e)[:300], "frames": []}


def _fmt_duration(s: float) -> str:
    s = float(s or 0)
    if s < 60:
        return f"{s:.1f} s"
    m, sec = divmod(int(round(s)), 60)
    return f"{m}:{sec:02d}"


def describe_for_prompt(
    att: dict[str, Any], path_map: Callable[[str], str] = lambda p: p
) -> list[str]:
    """Extra prompt lines for a video attachment (after its path line).

    ``att["video"]`` is :func:`process_video`'s result with frame paths
    already in the reader's namespace, or mapped via ``path_map``.
    """
    meta = att.get("video") or {}
    lines: list[str] = []
    if meta.get("error") and not meta.get("frames"):
        lines.append(
            f"    video — frames unavailable ({meta['error']}); you can't watch it, "
            "ask Jason what's in it if it matters."
        )
        return lines
    bits = []
    if meta.get("duration_s"):
        bits.append(_fmt_duration(meta["duration_s"]))
    if meta.get("width") and meta.get("height"):
        bits.append(f"{meta['width']}x{meta['height']}")
    if meta.get("fps"):
        bits.append(f"{meta['fps']:g} fps")
    if meta.get("codec"):
        bits.append(str(meta["codec"]))
    lines.append("    video: " + ", ".join(bits))
    frames = meta.get("frames") or []
    if frames:
        lines.append(
            f"    {len(frames)} evenly spaced frames (you can't play video — Read these to see it):"
        )
        for f in frames:
            lines.append(f"      {path_map(f['path'])}  @ {float(f.get('t') or 0):.1f}s")
    return lines
