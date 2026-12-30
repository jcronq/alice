"""A password or key written in the console chat: cut out before the row is written.

The console hands a message to the status site, which writes it down; on a host
without one it does that itself. Everything here is made up.
"""

from __future__ import annotations

import base64
import json
import logging

import pytest

from core import secret_net
from core.secret_net import MARK
from status_site import server
from status_site.server import Config, handle_chat, handle_chat_send_now, handle_reply

VALUE = "made-up-Zq7vT4nK9wX2bL5cR8"
SAID, LEFT = f"the nas password is {VALUE} thanks", f"the nas password is {MARK} thanks"
FILE = [{"name": "nas.txt", "data": base64.b64encode(f"DB_PASSWORD={VALUE}\n".encode()).decode()}]


@pytest.fixture
def site(tmp_path):
    status = tmp_path / "inner" / "status"
    (status / "threads").mkdir(parents=True)
    (tmp_path / "inner" / "status-server").mkdir()
    return Config(status_dir=status, surface_dir=tmp_path / "surface", upload_dir=tmp_path / "uploads", key="k",
                  upload_dir_alias="/up")


def places(root) -> list[str]:
    return [str(p) for p in root.rglob("*") if p.is_file() and VALUE.encode() in p.read_bytes()]


def surface(cfg) -> str:
    return max(cfg.surface_dir.glob("*.md"), key=lambda p: p.stat().st_mtime_ns).read_text()


@pytest.mark.parametrize("thread, says", [
    ("", "Tell Jason to enter it in the console instead"),
    ("kim", "only Jason has the Secrets page"),
])
def test_the_status_site_writes_none_of_it(site, tmp_path, thread, says):
    handle_chat(site, {
        "key": "k", "thread": thread, "text": SAID, "files": FILE, "reply_to": "x", "reply_quote": SAID, "input": "voice",
        "voice_mode": "conversation", "spoken_over": {"before": [SAID], "heard": ""},
    })
    (row,) = server.read_chat(site, thread=thread or None)
    assert row["text"] == row["reply_quote"] == LEFT
    stored = next((tmp_path / "uploads").rglob("*nas.txt"))
    assert stored.read_text() == f"DB_PASSWORD={MARK}\n" and row["attachments"][0]["bytes"] == stored.stat().st_size
    assert LEFT in surface(site) and says in surface(site)
    assert places(tmp_path) == []


def test_a_file_alone_is_said_too(site):
    handle_chat(site, {"key": "k", "text": "", "files": FILE})
    assert "then Secrets (/#secrets)" in surface(site)


def test_send_now(site):
    from status_site import chat_claim

    handle_chat(site, {"key": "k", "text": SAID, "client_id": "c"})
    row = server.read_chat(site)[0]
    handle_chat_send_now(site, {"key": "k", "target": {"client_id": "c"}})
    text = json.loads(chat_claim.inject_request_path(site.surface_dir, row["at"]).read_text())["text"]
    assert text.startswith(LEFT) and "then Secrets (/#secrets)" in text


def test_an_answer_to_a_todo(site, tmp_path):
    handle_reply(site, {"key": "k", "item": "nas", "text": SAID, "files": FILE})
    assert LEFT in surface(site) and "then Secrets (/#secrets)" in surface(site) and places(tmp_path) == []


def test_an_ordinary_message_is_as_it_was(site):
    handle_chat(site, {"key": "k", "text": "the password is wrong"})
    assert server.read_chat(site)[0]["text"] == "the password is wrong"
    assert "Secrets" not in surface(site)


def test_switched_off(site):
    (site.settings_dir / secret_net.SWITCH).write_text("off")
    handle_chat(site, {"key": "k", "text": SAID})
    assert server.read_chat(site)[0]["text"] == SAID


def test_when_the_net_fails_the_message_still_arrives(site, monkeypatch, caplog):
    def fail(text, **_k):
        raise RuntimeError(text)

    monkeypatch.setattr(secret_net, "cut", fail)
    with caplog.at_level(logging.DEBUG):
        handle_chat(site, {"key": "k", "text": SAID, "files": FILE})
    assert server.read_chat(site)[0]["text"] == SAID
    assert "RuntimeError" in caplog.text and VALUE not in caplog.text


# -- the console by itself (podman-exec) ------------------------------------

backends = pytest.importorskip("tests.test_alice_console_chat_backends", reason="alice-console deps missing", exc_type=ImportError)
podman, main = backends.podman, backends.main


@pytest.fixture
def folder(monkeypatch, tmp_path):
    monkeypatch.setattr(main, "STATUS_KEY_FILE", tmp_path / "status-server" / "key")
    (tmp_path / "status-server").mkdir()
    return tmp_path / "status-server"


def test_the_console_writes_none_of_it(podman, folder, tmp_path):
    seen = main._CHAT_HUB.subscribe()
    r = podman.post("/api/chat", json={
        "text": SAID, "client_id": "c", "reply_to": "x", "reply_quote": SAID, "spoken_over": {"before": [SAID]},
    })
    podman.settle()
    assert r.json()["user"]["text"] == LEFT
    prompt = podman.procs[0].stdin.data.decode()
    assert LEFT in prompt and "then Secrets (/#secrets)" in prompt and VALUE not in prompt
    events = [seen.get_nowait() for _ in range(seen.qsize())]
    assert events and VALUE not in json.dumps(events) and VALUE not in r.text and places(tmp_path) == []


def test_a_file_sent_to_the_console(podman, folder, tmp_path):
    r = podman.post("/api/chat", data={"text": "here"}, files={"attachments": ("n.txt", f"DB_PASSWORD={VALUE}", "text/plain")})
    podman.settle()
    assert r.status_code == 202 and "then Secrets" in podman.procs[0].stdin.data.decode() and places(tmp_path) == []


def test_the_console_switched_off_or_without_the_net(podman, folder, monkeypatch, caplog, tmp_path):
    (folder / "secret-net").write_text("off")
    assert podman.post("/api/chat", json={"text": SAID}).json()["user"]["text"] == SAID
    (folder / "secret-net").unlink()
    monkeypatch.setattr(main, "_SECRET_NET", None)
    monkeypatch.setattr(main, "SECRET_NET_PY", tmp_path / "nowhere.py")
    assert podman.post("/api/chat", json={"text": SAID}).json()["user"]["text"] == SAID
    podman.settle()
    assert "secret net not there" in caplog.text and VALUE not in caplog.text


def test_editing_a_message(podman, folder, monkeypatch):
    got = {}

    def run(**kw):
        got.update(kw["body"])
        return {"ok": True}

    from web_components.alice_chat import history_ops

    monkeypatch.setattr(history_ops, "run", run)
    assert podman.post("/api/chat/mutate", json={"action": "edit", "target": {}, "text": SAID}).status_code == 200
    assert got["text"] == LEFT
