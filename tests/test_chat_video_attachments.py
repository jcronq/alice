"""Video attachments through <alice-chat>: allowlists, limits, streaming
upload, frame extraction, Range serving, and the text Speaking receives.

Covers every hop on the attach path:
  browser → alice-console (multipart) → status-site (multipart, streamed)
  → upload dir + extracted frames → ``status-chat`` surface for Speaking;
  and alice-console podman-exec mode (Bazzite) → frames + prompt.

ffmpeg-dependent tests build a tiny synthetic clip with ffmpeg and skip
when ffmpeg/ffprobe aren't on PATH (CI installs them).
"""

from __future__ import annotations

import importlib
import io
import json
import shutil
import subprocess
import sys
import threading
import urllib.request
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))  # web_components.*

from web_components.alice_chat import video_frames as vf  # noqa: E402
from status_site import multipart_stream as mp  # noqa: E402
from status_site import server as ss  # noqa: E402

HAVE_FFMPEG = vf.ffmpeg_available()
needs_ffmpeg = pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg/ffprobe not installed")

KEY = "vid-key"
ALIAS = "/home/alice/alice-mind/inner/status-uploads"


# ── synthetic clips ──────────────────────────────────────────────────


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", *args], check=True)


def _encoders() -> str:
    return subprocess.run(
        ["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True
    ).stdout


@pytest.fixture(scope="module")
def clip_dir(tmp_path_factory):
    return tmp_path_factory.mktemp("clips")


@pytest.fixture(scope="module")
def mp4(clip_dir):
    """2 s, 320x240, 10 fps H.264-or-mpeg4 test pattern."""
    if not HAVE_FFMPEG:
        pytest.skip("ffmpeg not installed")
    out = clip_dir / "tiny.mp4"
    codec = "libx264" if "libx264" in _encoders() else "mpeg4"
    _ffmpeg("-f", "lavfi", "-i", "testsrc=size=320x240:rate=10:duration=2",
            "-c:v", codec, "-pix_fmt", "yuv420p", str(out))
    return out


@pytest.fixture(scope="module")
def portrait_mov(clip_dir, mp4):
    """iPhone-style portrait .mov: landscape pixels + a 90° rotation tag."""
    out = clip_dir / "IMG_0001.MOV"
    try:  # ffmpeg >= 6: display matrix (what iPhones write)
        _ffmpeg("-display_rotation", "90", "-i", str(mp4), "-c", "copy", str(out))
    except subprocess.CalledProcessError:  # older ffmpeg: legacy rotate tag
        _ffmpeg("-i", str(mp4), "-c", "copy", "-metadata:s:v:0", "rotate=90", str(out))
    return out


# ── video_frames helper ──────────────────────────────────────────────


def test_frame_times_evenly_spaced_midpoints():
    assert vf.frame_times(8.0, 8) == [0.5, 1.5, 2.5, 3.5, 4.5, 5.5, 6.5, 7.5]
    assert vf.frame_times(0, 8) == [0.0]
    assert vf.frame_times(-1, 8) == [0.0]
    assert len(vf.frame_times(123.4)) == vf.FRAME_COUNT == 8


@pytest.mark.parametrize(
    "name,ctype,want",
    [
        ("IMG_1234.MOV", "", True),
        ("clip.mp4", None, True),
        ("clip.m4v", "", True),
        ("clip.webm", "", True),
        ("blob", "video/quicktime", True),
        ("blob", "video/mp4; codecs=avc1", True),
        ("photo.heic", "image/heic", False),
        ("a.avi", "", False),
        ("notes.txt", "text/plain", False),
    ],
)
def test_is_video(name, ctype, want):
    assert vf.is_video(name, ctype) is want


def test_frame_path_is_flat_next_to_video(tmp_path):
    p = vf.frame_path(tmp_path / "20261218-0-clip.mov", 3)
    assert p.parent == tmp_path
    assert p.name == "20261218-0-clip.mov.frame-03.jpg"


def test_process_video_without_ffmpeg_reports_error(monkeypatch, tmp_path):
    monkeypatch.setattr(vf.shutil, "which", lambda _n: None)
    meta = vf.process_video(tmp_path / "x.mp4")
    assert meta["frames"] == [] and "ffmpeg" in meta["error"]


def test_describe_for_prompt_lists_metadata_and_frames():
    att = {
        "path": "/m/clip.mov",
        "video": {
            "duration_s": 75.2, "width": 1080, "height": 1920, "fps": 29.97,
            "codec": "hevc",
            "frames": [{"path": "/m/clip.mov.frame-01.jpg", "t": 4.7},
                       {"path": "/m/clip.mov.frame-02.jpg", "t": 14.1}],
        },
    }
    lines = vf.describe_for_prompt(att, lambda p: p.replace("/m/", "/c/"))
    text = "\n".join(lines)
    assert "1:15" in text and "1080x1920" in text and "29.97 fps" in text and "hevc" in text
    assert "/c/clip.mov.frame-01.jpg  @ 4.7s" in text
    assert "Read these" in text


def test_describe_for_prompt_error_says_frames_unavailable():
    lines = vf.describe_for_prompt({"video": {"error": "no ffmpeg", "frames": []}})
    assert len(lines) == 1 and "frames unavailable" in lines[0]


@needs_ffmpeg
def test_process_video_extracts_frames_and_metadata(tmp_path, mp4):
    v = tmp_path / "clip.mp4"
    shutil.copy(mp4, v)
    meta = vf.process_video(v)
    assert "error" not in meta, meta
    assert meta["width"] == 320 and meta["height"] == 240
    assert meta["fps"] == pytest.approx(10, abs=0.01)
    assert meta["duration_s"] == pytest.approx(2.0, abs=0.15)
    assert len(meta["frames"]) == 8
    times = [f["t"] for f in meta["frames"]]
    assert times == sorted(times) and times[0] > 0 and times[-1] < 2.0
    for i, f in enumerate(meta["frames"], start=1):
        p = Path(f["path"])
        assert p == vf.frame_path(v, i) and p.parent == tmp_path
        assert p.read_bytes()[:2] == b"\xff\xd8"  # JPEG
    assert v.read_bytes() == mp4.read_bytes()  # original kept untouched


@needs_ffmpeg
def test_portrait_iphone_mov_reports_displayed_size(tmp_path, portrait_mov):
    v = tmp_path / "IMG_0001.MOV"
    shutil.copy(portrait_mov, v)
    meta = vf.process_video(v)
    assert "error" not in meta, meta
    assert (meta["width"], meta["height"]) == (240, 320)
    assert len(meta["frames"]) == 8


@needs_ffmpeg
def test_hevc_mov_like_an_iphone(tmp_path):
    if "libx265" not in _encoders():
        pytest.skip("no HEVC encoder in this ffmpeg")
    v = tmp_path / "IMG_0002.MOV"
    _ffmpeg("-f", "lavfi", "-i", "testsrc=size=320x240:rate=30:duration=1",
            "-c:v", "libx265", "-tag:v", "hvc1", "-x265-params", "log-level=error",
            "-pix_fmt", "yuv420p", str(v))
    meta = vf.process_video(v)
    assert meta["codec"] == "hevc" and len(meta["frames"]) == 8


@needs_ffmpeg
def test_corrupt_video_never_raises(tmp_path):
    v = tmp_path / "bad.mp4"
    v.write_bytes(b"not a video at all")
    meta = vf.process_video(v)
    assert meta["frames"] == [] and meta["error"]


# ── streaming multipart parser ───────────────────────────────────────


def _multipart(fields: dict, files: list[tuple[str, str, bytes, str]], boundary="XyZb0und"):
    out = io.BytesIO()
    for k, v in fields.items():
        out.write(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode())
    for field, name, data, ctype in files:
        out.write(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{field}\"; "
            f"filename=\"{name}\"\r\nContent-Type: {ctype}\r\n\r\n".encode()
        )
        out.write(data + b"\r\n")
    out.write(f"--{boundary}--\r\n".encode())
    return out.getvalue(), f"multipart/form-data; boundary={boundary}"


@pytest.mark.parametrize("chunk", [1, 7, 64, 4096])
def test_multipart_parse_across_chunk_boundaries(monkeypatch, tmp_path, chunk):
    monkeypatch.setattr(mp, "CHUNK", chunk)
    # Payload contains CRLFs and near-boundary bytes to stress the scanner.
    payload = (b"\r\n--XyZb0un" + bytes(range(256))) * 20
    body, ctype = _multipart(
        {"text": "hi ✓", "client_id": "c1"},
        [("attachments", "a.mov", payload, "video/quicktime"),
         ("attachments", "b.txt", b"", "text/plain")],
    )
    fields, files = mp.parse(io.BytesIO(body), ctype, len(body), tmp_path,
                             max_file_bytes=10**6, max_files=5)
    assert fields == {"text": "hi ✓", "client_id": "c1"}
    assert [(f.filename, f.content_type, f.size) for f in files] == [
        ("a.mov", "video/quicktime", len(payload)), ("b.txt", "text/plain", 0)]
    assert files[0].path.read_bytes() == payload


def test_multipart_too_big_is_413_and_cleans_up(tmp_path):
    body, ctype = _multipart({}, [("attachments", "big.mp4", b"x" * 5000, "video/mp4")])
    with pytest.raises(mp.MultipartError) as e:
        mp.parse(io.BytesIO(body), ctype, len(body), tmp_path, max_file_bytes=1000, max_files=5)
    assert e.value.code == 413 and "big.mp4" in e.value.msg
    assert list(tmp_path.iterdir()) == []


def test_multipart_truncated_and_too_many(tmp_path):
    body, ctype = _multipart({}, [("attachments", "a.mp4", b"x" * 100, "video/mp4")])
    with pytest.raises(mp.MultipartError) as e:
        mp.parse(io.BytesIO(body[:-30]), ctype, len(body), tmp_path, max_file_bytes=10**6, max_files=5)
    assert e.value.code == 400
    body, ctype = _multipart({}, [("attachments", f"{i}.mp4", b"x", "video/mp4") for i in range(3)])
    with pytest.raises(mp.MultipartError) as e:
        mp.parse(io.BytesIO(body), ctype, len(body), tmp_path, max_file_bytes=10**6, max_files=2)
    assert e.value.code == 413
    assert list(tmp_path.iterdir()) == []


# ── status-site: allowlist, limits, multipart ingest, Range ──────────


def test_status_site_limits():
    assert ss.MAX_PER_FILE == 500 * 1024 * 1024
    cfg = ss.Config(status_dir=Path("/x"), surface_dir=Path("/x"), upload_dir=Path("/x"), key="k")
    assert cfg.max_upload == ss.MAX_PER_FILE
    # JSON (base64, buffered) path keeps its 100 MB ceiling.
    assert cfg.max_body == ss.MAX_PER_FILE_JSON * 4 // 3 + 50_000
    assert cfg.max_multipart_body >= ss.MAX_FILES * ss.MAX_PER_FILE


@pytest.mark.parametrize(
    "name,ok",
    [("IMG_1.MOV", True), ("a.mp4", True), ("a.m4v", True), ("a.webm", True),
     ("p.heic", True), ("p.HEIF", True), ("x.tar.gz", True), ("x.tgz", True), ("x.gz", True),
     ("a.avi", False), ("a.mkv", False), ("run.exe", False)],
)
def test_status_site_mime_allowlist(name, ok):
    assert ss.mime_allowed(name) is ok


@pytest.fixture
def site(tmp_path):
    cfg = ss.Config(
        status_dir=tmp_path / "status", surface_dir=tmp_path / "surface",
        upload_dir=tmp_path / "uploads", key=KEY, upload_dir_alias=ALIAS,
        port=0, host="127.0.0.1",
    )
    srv = ss.make_server(cfg)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    cfg.base = f"http://127.0.0.1:{srv.server_address[1]}"  # type: ignore[attr-defined]
    yield cfg
    srv.shutdown()
    srv.server_close()


def _post(url, body, ctype):
    req = urllib.request.Request(url, data=body, method="POST", headers={"Content-Type": ctype})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"null")


def test_status_site_multipart_rejects_bad_key_without_reading(site):
    body, ctype = _multipart({"text": "x"}, [("attachments", "a.mp4", b"x" * 100, "video/mp4")])
    code, _ = _post(f"{site.base}/api/chat?k=nope", body, ctype)
    assert code == 403
    assert not (site.upload_dir / ".incoming").exists()


def test_status_site_multipart_413_names_the_file(site):
    site.max_upload = 1000
    body, ctype = _multipart({"text": "x"}, [("attachments", "clip.mov", b"x" * 1500, "video/quicktime")])
    code, data = _post(f"{site.base}/api/chat?k={KEY}", body, ctype)
    assert code == 413 and "clip.mov" in data["error"] and "MB" in data["error"]
    assert list((site.upload_dir / ".incoming").iterdir()) == []


def test_status_site_multipart_415_for_disallowed_type(site):
    body, ctype = _multipart({"text": "x"}, [("attachments", "a.avi", b"RIFF", "video/x-msvideo")])
    code, data = _post(f"{site.base}/api/chat?k={KEY}", body, ctype)
    assert code == 415
    assert list((site.upload_dir / ".incoming").iterdir()) == []


@needs_ffmpeg
@pytest.mark.parametrize("route", ["/api/chat", "/api/chat/send"])
def test_status_site_video_end_to_end(site, portrait_mov, route):
    data = portrait_mov.read_bytes()
    body, ctype = _multipart(
        {"text": "look at this", "client_id": "cid-v", "channel": "default"},
        [("attachments", "IMG_0001.MOV", data, "video/quicktime")],
    )
    code, resp = _post(f"{site.base}{route}?k={KEY}", body, ctype)
    assert code == 200, resp

    rows = ss.read_chat(site)
    att = rows[-1]["attachments"][0]
    assert rows[-1]["client_id"] == "cid-v"
    assert att["content_type"] == "video/quicktime"
    assert att["bytes"] == len(data)
    assert att["url"].startswith("/chat-upload/") and att["url"].endswith("-IMG_0001.MOV")
    assert att["poster_url"].endswith("-IMG_0001.MOV.frame-01.jpg")
    meta = att["video"]
    assert (meta["width"], meta["height"]) == (240, 320) and len(meta["frames"]) == 8
    # Original kept + frames stored flat next to it, all under the alias.
    real = ss._real_of(site, att["path"])
    assert real.read_bytes() == data
    for f in meta["frames"]:
        assert f["path"].startswith(ALIAS + "/chat/")
        assert ss._real_of(site, f["path"]).is_file()

    # Speaking's surface lists the video, its metadata and every frame.
    surf = next(site.surface_dir.glob("*-status-chat.md")).read_text()
    assert att["path"] in surf
    assert "240x320" in surf and "10 fps" in surf
    for f in meta["frames"]:
        assert f["path"] in surf

    # Range request → 206 with the right slice (iOS <video> needs this).
    req = urllib.request.Request(f"{site.base}{att['url']}?k={KEY}", headers={"Range": "bytes=10-19"})
    with urllib.request.urlopen(req) as r:
        assert r.status == 206
        assert r.headers["Content-Range"] == f"bytes 10-19/{len(data)}"
        assert r.headers["Accept-Ranges"] == "bytes"
        assert r.read() == data[10:20]
    with urllib.request.urlopen(f"{site.base}{att['url']}?k={KEY}") as r:
        assert r.status == 200 and r.read() == data
    with urllib.request.urlopen(f"{site.base}{att['poster_url']}?k={KEY}") as r:
        assert r.headers["Content-Type"] == "image/jpeg"


def test_status_site_range_unsatisfiable(site):
    d = site.upload_dir / "chat" / "2026-12-18"
    d.mkdir(parents=True)
    (d / "a.mp4").write_bytes(b"0123456789")
    req = urllib.request.Request(f"{site.base}/chat-upload/2026-12-18/a.mp4?k={KEY}",
                                 headers={"Range": "bytes=50-"})
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req)
    assert e.value.code == 416
    req = urllib.request.Request(f"{site.base}/chat-upload/2026-12-18/a.mp4?k={KEY}",
                                 headers={"Range": "bytes=-3"})
    with urllib.request.urlopen(req) as r:
        assert r.status == 206 and r.read() == b"789"


def test_status_site_video_without_extractor_still_lands(site, monkeypatch):
    monkeypatch.setattr(ss, "_video_frames", lambda: None)
    body, ctype = _multipart({"text": ""}, [("attachments", "c.webm", b"\x1aE\xdf\xa3", "video/webm")])
    code, _ = _post(f"{site.base}/api/chat?k={KEY}", body, ctype)
    assert code == 200
    att = ss.read_chat(site)[-1]["attachments"][0]
    assert att["video"]["frames"] == [] and att["video"]["error"]
    surf = next(site.surface_dir.glob("*-status-chat.md")).read_text()
    assert att["path"] in surf


# ── alice-console: allowlist, limits, forward, podman frames ─────────

_CONSOLE_DIR = REPO / "apps" / "alice-console"


@pytest.fixture
def console(monkeypatch, tmp_path):
    sys.path.insert(0, str(_CONSOLE_DIR))
    try:
        main = importlib.import_module("backend.main")
    except ImportError as e:  # pragma: no cover
        pytest.skip(f"alice-console deps missing: {e}")
    monkeypatch.setattr(main, "CHAT_ATTACH_DIR", tmp_path / "staged")
    main.app.dependency_overrides[main.require_session] = lambda: {"u": "t", "exp": 9999}
    yield main
    main.app.dependency_overrides.pop(main.require_session, None)


def test_console_limits_and_allowlist(console):
    m = console
    assert m.CHAT_MAX_FILE_BYTES == 500 * 1024 * 1024
    for t in ("video/mp4", "video/quicktime", "video/webm", "video/x-m4v",
              "image/heic", "application/zip", "application/gzip", "application/x-tar"):
        assert t in m.CHAT_MIME_ALLOW
    assert m._chat_mime("IMG_1.MOV", "video/quicktime") == "video/quicktime"
    # iOS / desktops often declare octet-stream: fall back to the name.
    assert m._chat_mime("IMG_1.MOV", "application/octet-stream") == "video/quicktime"
    assert m._chat_mime("clip.m4v", "") == "video/x-m4v"
    assert m._chat_mime("x.tgz", "application/octet-stream") == "application/x-tar"
    assert m._chat_mime("x.gz", "") == "application/gzip"
    assert m._chat_mime("p.heic", "") == "image/heic"
    assert m._chat_mime("run.sh", "application/x-sh") is None
    assert m._chat_mime("a.avi", "video/x-msvideo") is None


def test_console_component_accept_is_covered_by_server_allowlists(console):
    """Every concrete type / extension <alice-chat> offers in its picker is
    accepted by both servers (a picked file must never 415)."""
    src = (REPO / "web_components/alice_chat/src/chat-helpers.js").read_text()
    out = subprocess.run(
        ["node", "--input-type=module", "-e",
         "import('" + str(REPO / "web_components/alice_chat/src/chat-helpers.js")
         + "').then(m => console.log(m.ACCEPT))"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert "ACCEPT" in src
    entries = out.split(",")
    assert ".tar.gz" not in entries  # multi-dot extensions confuse iOS
    assert "image/*" in entries and "video/*" in entries
    for e in entries:
        if e.endswith("/*"):
            continue
        name = ("file" + e) if e.startswith(".") else ("file" + (
            __import__("mimetypes").guess_extension(e) or ".bin"))
        if e.startswith("."):
            assert console._chat_mime(name, "") is not None, e
            assert ss.mime_allowed(name), e
        else:
            assert e in console.CHAT_MIME_ALLOW, e


def test_console_rejects_oversized_body_up_front(console):
    from fastapi.testclient import TestClient

    with TestClient(console.app) as c:
        r = c.post(
            "/api/chat",
            content=b"--b\r\n",
            headers={
                "content-type": "multipart/form-data; boundary=b",
                "content-length": str(console.CHAT_MAX_FILES * console.CHAT_MAX_FILE_BYTES + 2_000_000),
            },
        )
    assert r.status_code == 413
    assert "500 MB" in r.json()["detail"]


def test_console_too_big_file_413_names_file(console, monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setattr(console, "CHAT_MAX_FILE_BYTES", 1000)
    with TestClient(console.app) as c:
        r = c.post("/api/chat", data={"text": "x"},
                   files={"attachments": ("clip.mov", b"x" * 2000, "video/quicktime")})
    assert r.status_code == 413
    assert "clip.mov" in r.json()["detail"]
    assert not any(console.CHAT_ATTACH_DIR.glob("*"))


@needs_ffmpeg
def test_console_statussite_mode_streams_to_real_status_site(console, site, monkeypatch, mp4):
    """Full statussite path against a real status-site server: multipart
    forward, frames extracted there, history URLs rewritten to the proxy,
    and the proxy passes Range through."""
    import httpx
    from fastapi.testclient import TestClient

    monkeypatch.setattr(console, "CHAT_MODE", "statussite")
    monkeypatch.setattr(console, "_status_key", lambda: KEY)
    clients: list = []

    async def _client():
        c = httpx.AsyncClient(base_url=site.base, timeout=httpx.Timeout(30.0, read=90.0))
        clients.append(c)
        return c

    monkeypatch.setattr(console, "_chat_client", _client)
    data = mp4.read_bytes()
    with TestClient(console.app) as c:
        r = c.post("/api/chat", data={"text": "vid", "client_id": "cid-1"},
                   files={"attachments": ("clip.mp4", data, "video/mp4")})
        assert r.status_code == 200, r.text
        assert not any(console.CHAT_ATTACH_DIR.glob("*"))  # staging cleared

        msgs = c.get("/api/chat").json()["messages"]
        att = msgs[-1]["attachments"][0]
        assert att["url"].startswith("/api/chat/attachments/")
        assert att["poster_url"].startswith("/api/chat/attachments/")
        assert att["poster_url"].endswith(".frame-01.jpg")
        assert len(att["video"]["frames"]) == 8

        r = c.get(att["url"], headers={"Range": "bytes=0-99"})
        assert r.status_code == 206
        assert r.headers["content-range"] == f"bytes 0-99/{len(data)}"
        assert r.content == data[:100]
        r = c.get(att["url"])
        assert r.status_code == 200 and r.content == data
        assert c.get(att["poster_url"]).headers["content-type"] == "image/jpeg"


@needs_ffmpeg
def test_console_podman_mode_extracts_frames_and_prompts_them(console, monkeypatch, tmp_path, mp4):
    from fastapi.testclient import TestClient

    monkeypatch.setattr(console, "CHAT_MODE", "podman-exec")
    monkeypatch.setattr(console, "CHAT_PODMAN_LOG", tmp_path / "chat.jsonl")
    monkeypatch.setattr(console, "CHAT_ATTACH_CONTAINER_DIR", "/state/alice-console-attachments")
    prompts: list[str] = []
    monkeypatch.setattr(console, "_start_podman_turn", lambda p, *a, **k: prompts.append(p))
    data = mp4.read_bytes()
    with TestClient(console.app) as c:
        r = c.post("/api/chat", data={"text": "what's this"},
                   files={"attachments": ("clip.mp4", data, "video/mp4")})
        assert r.status_code == 202, r.text
        att = r.json()["user"]["attachments"][0]
        assert att["content_type"] == "video/mp4"
        assert len(att["video"]["frames"]) == 8
        assert att["poster_url"].endswith(".frame-01.jpg")
        # Frames sit next to the staged original in the attach dir.
        staged = Path(att["path"])
        assert staged.read_bytes() == data
        for f in att["video"]["frames"]:
            assert Path(f["path"]).parent == staged.parent
        # The prompt Alice gets lists the video + container paths of frames.
        p = prompts[-1]
        assert "/state/alice-console-attachments/" + staged.name in p
        assert "320x240" in p
        for f in att["video"]["frames"]:
            assert "/state/alice-console-attachments/" + Path(f["path"]).name in p
        # Poster + video served (Range) by the podman-mode proxy.
        r = c.get(att["poster_url"])
        assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
        r = c.get(att["url"], headers={"Range": "bytes=0-9"})
        assert r.status_code == 206 and r.content == data[:10]
