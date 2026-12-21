"""Alice's outbound attachments in console chat + download buttons.

Every hop, with fakes only (no live Alice, no live container, no LLM):

  speaking:  send_message(attachments) → daemon._finalize_draft → durable
             copy under <outbox>/chat/ → CLI ``reply`` event carries it
             (the tool's staged copy is deleted when the send returns —
             the race this guards).
  console (podman-exec / Bazzite): ``reply.attachments`` → copied out of
             the container (fake ``<runtime> cp``) into CHAT_ATTACH_DIR →
             stored on the reply row → served, ``?download=1`` → attachment.
  status-site (aimax1): ``status-chat --attach`` → ``uploads/alice/<date>/``
             (0755/0644) → ``/chat-upload/alice/...`` url → download header;
             console statussite proxy accepts the ``alice/`` prefix.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import stat
import sys
import threading
import time
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))  # web_components.*

from alice_speaking import daemon as daemon_module  # noqa: E402
from alice_speaking import tools as tools_module  # noqa: E402
from alice_speaking.pipeline import drafts as drafts_module  # noqa: E402
from alice_speaking.pipeline.drafts import DraftStreamer, persist_reply_attachments  # noqa: E402
from alice_speaking.tools import messaging  # noqa: E402
from alice_speaking.transports import ChannelRef  # noqa: E402
from status_site import cli as ss_cli  # noqa: E402
from status_site import server as ss  # noqa: E402

PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06"
    b"\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\rIDATx\x9cc\xf8\x0f\x00\x00\x01\x01"
    b"\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _mode(p: Path) -> int:
    return stat.S_IMODE(p.stat().st_mode)


# ── speaking: persist + reply event ──────────────────────────────────


def test_persist_strips_staged_prefix_and_is_world_readable(tmp_path):
    src = tmp_path / f"{'a' * 32}-chart.png"
    src.write_bytes(PNG)
    out = persist_reply_attachments([str(src)], tmp_path / "chat")
    assert len(out) == 1
    d = out[0]
    assert d["name"] == "chart.png" and d["bytes"] == len(PNG)
    assert d["content_type"] == "image/png"
    dest = Path(d["path"])
    assert dest.parent == tmp_path / "chat" and dest.read_bytes() == PNG
    assert _mode(dest) == 0o644 and _mode(dest.parent) == 0o755


def test_persist_skips_missing_and_sweeps_old(tmp_path):
    chat = tmp_path / "chat"
    chat.mkdir()
    old = chat / "old-x.png"
    old.write_bytes(b"x")
    t = time.time() - drafts_module.REPLY_ATTACHMENT_TTL_S - 60
    os.utime(old, (t, t))
    fresh = chat / "fresh-x.png"
    fresh.write_bytes(b"x")
    assert persist_reply_attachments([str(tmp_path / "nope.png")], chat) == []
    assert not old.exists() and fresh.exists()
    assert persist_reply_attachments(None, chat) == []


class _Push:
    def __init__(self) -> None:
        self.events: list[dict] = []

    async def __call__(self, _channel, event):
        self.events.append(event)


@pytest.mark.asyncio
async def test_finalize_event_shape_with_and_without_attachments():
    push = _Push()
    st = DraftStreamer(push=push, channel=ChannelRef(transport="cli", address="c1", durable=False), turn_id="t1")
    await st.finalize("plain")
    assert push.events[-1] == {"type": "reply", "turn_id": "t1", "reply_index": 0, "text": "plain"}
    att = {"path": "/state/outbox/chat/x-a.png", "name": "a.png", "bytes": 3, "content_type": "image/png"}
    await st.finalize("with file", attachments=[att])
    assert push.events[-1]["attachments"] == [att]


@pytest.mark.asyncio
async def test_send_message_attachment_survives_tool_cleanup(tmp_path, monkeypatch):
    """End to end through the real tool helper + daemon._finalize_draft:
    the staged outbox copy is gone when the tool returns, but the reply
    event points at a durable copy with the same bytes."""
    outbox = tmp_path / "outbox"
    monkeypatch.setattr(tools_module.messaging, "DEFAULT_OUTBOX_DIR", outbox)
    messaging._recent_sends.clear()
    channel = ChannelRef(transport="cli", address="conn1", durable=False)
    push = _Push()
    streamer = DraftStreamer(push=push, channel=channel, turn_id="t9")
    fake_daemon = SimpleNamespace(turn_runner=SimpleNamespace(draft_streamer=streamer))
    staged_seen: list[str] = []

    async def sender(_rec, text, atts):
        staged_seen.extend(atts or [])
        await daemon_module._finalize_draft(fake_daemon, channel, text, atts)

    src = tmp_path / "render.png"
    src.write_bytes(PNG)
    res = await messaging.send_message_from_args(
        {"recipient": "self", "message": "here you go", "attachments": [str(src)]},
        address_book=SimpleNamespace(preferred_channel=lambda _v: None),
        sender=sender,
        outbox_dir=outbox,
    )
    assert not res.get("isError"), res
    assert staged_seen and not Path(staged_seen[0]).exists()  # tool cleaned up
    ev = push.events[-1]
    assert ev["type"] == "reply" and ev["text"] == "here you go"
    (att,) = ev["attachments"]
    assert att["name"] == "render.png"
    assert Path(att["path"]).read_bytes() == PNG
    assert Path(att["path"]).parent == outbox / "chat"


@pytest.mark.asyncio
async def test_finalize_draft_other_channel_emits_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(tools_module.messaging, "DEFAULT_OUTBOX_DIR", tmp_path / "ob")
    push = _Push()
    streamer = DraftStreamer(push=push, channel=ChannelRef(transport="cli", address="a", durable=False), turn_id="t")
    fake = SimpleNamespace(turn_runner=SimpleNamespace(draft_streamer=streamer))
    src = tmp_path / "x.png"
    src.write_bytes(PNG)
    await daemon_module._finalize_draft(fake, ChannelRef(transport="signal", address="+1", durable=False), "hi", [str(src)])
    assert push.events == [] and not (tmp_path / "ob").exists()


def test_tool_descriptions_mention_console_attachments():
    schema = messaging._SEND_MESSAGE_SCHEMA["properties"]["attachments"]["description"]
    assert "console" in schema and "download" in schema
    pi_ext = (REPO / "src/kernels/pi/extensions/send-message.js").read_text()
    assert "attachments" in pi_ext and "download button" in pi_ext


def test_cli_capability_prompt_tells_alice_how_to_attach():
    from prompts import load
    from alice_speaking.transports.base import CLI_CAPS

    text = load("speaking.capability.cli", caps=CLI_CAPS)
    assert "attachments=[" in text and "download button" in text


def test_status_chat_footer_tells_alice_how_to_attach():
    assert "--attach" in ss.CHAT_SPEAKING_FOOTER


# ── console podman-exec (Bazzite): reply → copy out → row → serve ────

_CONSOLE_DIR = REPO / "apps" / "alice-console"


@pytest.fixture
def console(monkeypatch, tmp_path):
    sys.path.insert(0, str(_CONSOLE_DIR))
    try:
        main = importlib.import_module("backend.main")
    except ImportError as e:  # pragma: no cover
        pytest.skip(f"alice-console deps missing: {e}")
    monkeypatch.setattr(main, "CHAT_ATTACH_DIR", tmp_path / "staged")
    monkeypatch.setattr(main, "CHAT_PODMAN_LOG", tmp_path / "chat.jsonl")
    monkeypatch.setattr(main, "CHAT_MODE", "podman-exec")
    main.app.dependency_overrides[main.require_session] = lambda: {"u": "t", "exp": 9999}
    yield main
    main.app.dependency_overrides.pop(main.require_session, None)


def _fake_runtime(tmp_path: Path, container_root: Path) -> Path:
    """A ``<runtime>`` that implements only ``cp <ctr>:<path> <dest>``,
    resolving container paths under ``container_root``."""
    script = tmp_path / "fake-runtime"
    script.write_text(
        "#!" + sys.executable + "\n"
        "import shutil, sys\n"
        "assert sys.argv[1] == 'cp', sys.argv\n"
        "ctr, src = sys.argv[2].split(':', 1)\n"
        "assert ctr == 'fake-alice', ctr\n"
        f"shutil.copyfile({str(container_root)!r} + src, sys.argv[3])\n"
    )
    script.chmod(0o755)
    return script


def _fake_client(events: list[dict]) -> list[str]:
    """An ``alice-client --json`` stand-in: drain stdin, print the events."""
    lines = "".join(json.dumps(e) + "\n" for e in events)
    code = f"import sys\nsys.stdin.read()\nsys.stdout.write({lines!r})\n"
    return [sys.executable, "-c", code]


def test_console_podman_reply_attachments_land_on_row(console, monkeypatch, tmp_path):
    croot = tmp_path / "container"
    (croot / "state/outbox/chat").mkdir(parents=True)
    (croot / "state/outbox/chat/abc123def456-plot.png").write_bytes(PNG)
    (croot / "state/outbox/chat/abc123def456-notes.pdf").write_bytes(b"%PDF-1.4 fake")
    monkeypatch.setattr(console, "CONTAINER_CMD", [str(_fake_runtime(tmp_path, croot))])
    monkeypatch.setattr(console, "ALICE_CONTAINER", "fake-alice")
    events = [
        {"type": "turn_start", "turn_id": "T1"},
        {"type": "reply", "turn_id": "T1", "reply_index": 0, "text": "the plot + notes",
         "attachments": [
             {"path": "/state/outbox/chat/abc123def456-plot.png", "name": "plot.png",
              "bytes": len(PNG), "content_type": "image/png"},
             {"path": "/state/outbox/chat/abc123def456-notes.pdf", "name": "notes.pdf",
              "bytes": 13, "content_type": "application/pdf"},
             {"path": "/state/outbox/chat/gone.png", "name": "gone.png"},
         ]},
        {"type": "chunk", "text": "the plot + notes"},
        {"type": "done"},
    ]
    monkeypatch.setattr(console, "_podman_client_cmd", lambda: _fake_client(events))
    asyncio.run(console._podman_turn("hi"))
    rows = [json.loads(x) for x in (tmp_path / "chat.jsonl").read_text().splitlines()]
    (row,) = [r for r in rows if r["from"] == "alice"]
    assert row["text"] == "the plot + notes"
    names = [a["name"] for a in row["attachments"]]
    assert names == ["plot.png", "notes.pdf"]  # the missing one is skipped
    assert row["files"] == names
    for a in row["attachments"]:
        p = Path(a["path"])
        assert p.parent == tmp_path / "staged" and _mode(p) == 0o644
        assert a["url"] == console._CHAT_ATTACHMENT_PROXY_PREFIX + p.name

    from fastapi.testclient import TestClient

    with TestClient(console.app) as c:
        got = c.get("/api/chat").json()["messages"]
        img = next(m for m in got if m["from"] == "alice")["attachments"][0]
        r = c.get(img["url"])
        assert r.status_code == 200 and r.content == PNG
        assert r.headers["content-type"] == "image/png"
        assert r.headers["content-disposition"].startswith("inline;")
        assert r.headers["x-content-type-options"] == "nosniff"
        r = c.get(img["url"] + "?download=1")
        assert r.status_code == 200 and r.content == PNG
        cd = r.headers["content-disposition"]
        assert cd.startswith("attachment;") and 'filename="plot.png"' in cd
        assert "filename*=UTF-8''plot.png" in cd
        r = c.get(img["url"], headers={"Range": "bytes=0-3"})
        assert r.status_code == 206 and r.content == PNG[:4]


def test_console_podman_reply_attachment_via_attach_mount(console, monkeypatch, tmp_path):
    """A path under CHAT_ATTACH_CONTAINER_DIR is read through the mount —
    no ``<runtime> cp`` needed."""
    mount = tmp_path / "staged"
    mount.mkdir()
    (mount / "1-orig.txt").write_text("hello")
    monkeypatch.setattr(console, "CHAT_ATTACH_CONTAINER_DIR", "/state/alice-console-attachments")
    monkeypatch.setattr(console, "CONTAINER_CMD", ["/nonexistent-runtime"])
    out = asyncio.run(console._import_reply_attachments(
        [{"path": "/state/alice-console-attachments/1-orig.txt", "name": "orig.txt"}]
    ))
    assert [a["name"] for a in out] == ["orig.txt"]
    assert Path(out[0]["path"]).read_text() == "hello"


def test_console_podman_jason_upload_has_download_too(console, monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    monkeypatch.setattr(console, "_start_podman_turn", lambda p, *a, **k: None)
    with TestClient(console.app) as c:
        r = c.post("/api/chat", data={"text": "x"},
                   files={"attachments": ("IMG 1.png", PNG, "image/png")})
        assert r.status_code == 202, r.text
        att = r.json()["user"]["attachments"][0]
        r = c.get(att["url"] + "?download=1")
        cd = r.headers["content-disposition"]
        assert cd.startswith("attachment;") and 'filename="IMG 1.png"' in cd  # stored prefix stripped
    assert _mode(tmp_path / "staged") == 0o755


@pytest.mark.parametrize(
    "stored,want",
    [
        ("20261219-101500-0-plot.png", "plot.png"),
        ("1734600000000-a1b2c3-IMG_1.HEIC", "IMG_1.HEIC"),
        ("abc123def456-notes.pdf", "notes.pdf"),
        ("plain.png", "plain.png"),
    ],
)
def test_original_filename(console, stored, want):
    assert console._original_filename(stored) == want
    assert ss.original_filename(stored) == want


@pytest.mark.parametrize(
    "ctype,inline",
    [("image/png", True), ("video/mp4", True), ("application/pdf", True),
     ("text/plain", True), ("image/svg+xml", False), ("text/html", False),
     ("application/octet-stream", False)],
)
def test_unsafe_types_always_download(console, ctype, inline):
    assert console._inline_safe(ctype) is inline
    assert ss.inline_safe(ctype) is inline
    assert console._content_disposition(False, ctype, "x.bin").startswith(
        "inline;" if inline else "attachment;"
    )


def test_content_disposition_non_ascii_name(console):
    cd = console._content_disposition(True, "image/png", "café ü.png")
    assert 'filename="caf_ _.png"' in cd and "filename*=UTF-8''caf%C3%A9%20%C3%BC.png" in cd


def test_console_statussite_regex_accepts_alice_prefix(console):
    assert console._CHAT_ATTACHMENT_DATED_RE.match("alice/2026-12-19/20261219-1-0-x.png")
    assert console._CHAT_ATTACHMENT_DATED_RE.match("2026-12-19/x.png")
    assert not console._CHAT_ATTACHMENT_DATED_RE.match("bob/2026-12-19/x.png")
    assert not console._CHAT_ATTACHMENT_DATED_RE.match("alice/../x.png")


# ── status-site (aimax1): status-chat --attach → served ──────────────

KEY = "attach-key"


@pytest.fixture
def site(tmp_path):
    cfg = ss.Config(
        status_dir=tmp_path / "status", surface_dir=tmp_path / "surface",
        upload_dir=tmp_path / "uploads", key=KEY,
        upload_dir_alias=str(tmp_path / "uploads"), port=0, host="127.0.0.1",
    )
    srv = ss.make_server(cfg)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    cfg.base = f"http://127.0.0.1:{srv.server_address[1]}"  # type: ignore[attr-defined]
    yield cfg
    srv.shutdown()
    srv.server_close()


def _get(url):
    try:
        with urllib.request.urlopen(url, timeout=30) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def test_status_chat_attach_end_to_end(site, tmp_path, monkeypatch):
    monkeypatch.setenv("STATUS_DIR", str(site.status_dir))
    monkeypatch.setenv("STATUS_UPLOAD_DIR", str(site.upload_dir))
    img = tmp_path / "my render.png"
    img.write_bytes(PNG)
    page = tmp_path / "page.html"
    page.write_text("<script>alert(1)</script>")
    assert ss_cli.main_chat(["see attached", "--attach", str(img), "-a", str(page)]) == 0
    raw = json.loads(site.chat_log.read_text().splitlines()[-1])
    assert raw["from"] == "alice" and raw["text"] == "see attached"
    assert raw["files"] == ["my_render.png", "page.html"]
    for a in raw["attachments"]:
        p = Path(a["path"])
        assert p.parent.parent == site.upload_dir / "alice"
        assert _mode(p) == 0o644 and _mode(p.parent) == 0o755 and _mode(p.parent.parent) == 0o755
    msgs = ss.read_chat(site)
    a_img, a_html = msgs[-1]["attachments"]
    assert a_img["url"].startswith("/chat-upload/alice/") and a_img["content_type"] == "image/png"

    code, h, body = _get(f"{site.base}{a_img['url']}?k={KEY}")
    assert code == 200 and body == PNG and h["Content-Disposition"].startswith("inline;")
    code, h, body = _get(f"{site.base}{a_img['url']}?k={KEY}&download=1")
    assert code == 200 and body == PNG
    assert h["Content-Disposition"].startswith("attachment;")
    assert 'filename="my_render.png"' in h["Content-Disposition"]
    # Script-capable types are never rendered inline on this origin.
    code, h, _ = _get(f"{site.base}{a_html['url']}?k={KEY}")
    assert code == 200 and h["Content-Disposition"].startswith("attachment;")
    # Key + traversal still enforced on the new prefix.
    assert _get(f"{site.base}{a_img['url']}?k=nope")[0] == 403
    assert _get(f"{site.base}/chat-upload/alice/../status/.chat.jsonl?k={KEY}")[0] == 404
    assert _get(f"{site.base}/chat-upload/bob/2026-12-19/x.png?k={KEY}")[0] == 404


def test_status_chat_jason_upload_download_header(site):
    ddir = site.upload_dir / "chat" / "2026-12-19"
    ddir.mkdir(parents=True)
    (ddir / "20261219-101500-0-IMG_1.jpg").write_bytes(b"\xff\xd8\xff")
    code, h, _ = _get(f"{site.base}/chat-upload/2026-12-19/20261219-101500-0-IMG_1.jpg?k={KEY}&download=1")
    assert code == 200 and 'filename="IMG_1.jpg"' in h["Content-Disposition"]


@pytest.mark.parametrize(
    "argv,ok",
    [
        (["text only"], True),
        (["- a markdown bullet"], True),
        (["--attach"], False),
        ([], False),
        (["a", "b"], False),
        (["--", "--attach"], True),
        (["--help"], False),
        (["-h"], False),
        (["--verbose", "hi"], False),
        (["hi", "--bogus"], False),
        (["--", "--help"], True),
        (["-v is a fine bullet"], True),
        (["   "], False),
        (["--status"], False),
    ],
)
def test_status_chat_arg_parsing(argv, ok):
    assert (ss_cli._parse_chat_args(argv) is not None) is ok


def test_status_chat_attach_only_and_missing_file(site, tmp_path, monkeypatch):
    monkeypatch.setenv("STATUS_DIR", str(site.status_dir))
    monkeypatch.setenv("STATUS_UPLOAD_DIR", str(site.upload_dir))
    f = tmp_path / "a.pdf"
    f.write_bytes(b"%PDF")
    assert ss_cli.main_chat(["--attach", str(f)]) == 0
    assert json.loads(site.chat_log.read_text().splitlines()[-1])["text"] == ""
    n = len(site.chat_log.read_text().splitlines())
    assert ss_cli.main_chat(["x", "--attach", str(tmp_path / "missing.png")]) == 2
    assert len(site.chat_log.read_text().splitlines()) == n  # nothing written


@pytest.mark.parametrize("argv", [["--help"], ["-h"], ["--nope", "x"], [""], ["   "], []])
def test_status_chat_usage_never_posts(site, monkeypatch, capsys, argv):
    monkeypatch.setenv("STATUS_DIR", str(site.status_dir))
    before = site.chat_log.read_text() if site.chat_log.exists() else ""
    assert ss_cli.main_chat(argv) == 2
    after = site.chat_log.read_text() if site.chat_log.exists() else ""
    assert after == before
    assert "status-chat" in capsys.readouterr().err


def test_status_chat_wrapper_help_exits_nonzero(tmp_path):
    import subprocess

    repo = Path(__file__).resolve().parents[1]
    env = {**os.environ, "STATUS_DIR": str(tmp_path / "status"), "ALICE_SRC": str(repo / "src")}
    r = subprocess.run([str(repo / "bin" / "status-chat"), "--help"], env=env, capture_output=True, text=True)
    assert r.returncode == 2
    assert "--attach" in r.stderr
    assert not (tmp_path / "status" / ".chat.jsonl").exists()


# ── <alice-chat> pure helper: download href ──────────────────────────


@pytest.mark.skipif(__import__("shutil").which("node") is None, reason="node not installed")
def test_attachment_download_href():
    import subprocess

    mod = (REPO / "web_components/alice_chat/src/chat-helpers.js").as_uri()
    script = f"""
import * as ux from {json.dumps(mod)};
const f = ux.attachmentDownloadHref;
console.log(JSON.stringify([
  f({{}}, "/api/chat/attachments/1-a.png"),
  f({{}}, "/chat-upload/2026-12-19/x.png?k=K"),
  f({{}}, "/api/chat/attachments/v.mp4#t=0.1"),
  f({{}}, "/x?download=1"),
  f({{}}, "blob:http://h/abc"),
  f({{download_url: "/dl/me"}}, "/x"),
  f({{}}, ""),
]));
"""
    out = subprocess.run(["node", "--input-type=module", "-e", script],
                         capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == [
        "/api/chat/attachments/1-a.png?download=1",
        "/chat-upload/2026-12-19/x.png?k=K&download=1",
        "/api/chat/attachments/v.mp4?download=1",
        "/x?download=1",
        "blob:http://h/abc",
        "/dl/me",
        "",
    ]
