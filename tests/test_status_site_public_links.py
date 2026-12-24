"""Links handed to the owner: the public console when the host has one, else
the status site; and a warning about addresses that only work at home."""

from __future__ import annotations

import json

import pytest

from status_site import public_links
from status_site.cli import main_chat, main_review, main_waiting_ask
from status_site.server import Config, handle_review_action, section_renderers

CONSOLE = "https://console.example.com"
ITEM = [
    "add", "voice", "--title", "Hear her", "--summary", "The shopkeeper has a new voice. Two of her lines.",
    "--ask", "Is this her?", "--approve-does", "She stays.",
]


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("STATUS_DIR", str(tmp_path / "status"))
    for name in ("PUBLIC_URL", "ALICE_STATUS_PUBLIC_URL", "ALICE_SPEAKING_TURN", "ALICE_REVIEW_TODOS_PATH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ALICE_MIND", str(tmp_path / "nomind"))
    (tmp_path / "status").mkdir()
    (tmp_path / "status-server").mkdir()
    return Config(status_dir=tmp_path / "status", surface_dir=tmp_path / "surface", upload_dir=tmp_path / "up", key="k")


def set_console(cfg: Config, text: str) -> None:
    (cfg.status_dir.parent / "status-server" / "console-url").write_text(text)


def test_page_url():
    f = public_links.page_url
    assert f("", "http://site:1/", "review-x") == "http://site:1/?p=review-x"
    assert f("", "http://site:1") == "http://site:1/"
    assert f(CONSOLE, "http://site:1", "review-x") == f"{CONSOLE}/review/x"
    assert f(CONSOLE, "http://site:1", "chat") == f"{CONSOLE}/#chat"
    assert f(CONSOLE, "http://site:1", "bugs") == f"{CONSOLE}/#page/bugs"
    assert f(CONSOLE, "http://site:1") == f"{CONSOLE}/#tasks"


@pytest.mark.parametrize("text, want", [
    (CONSOLE + "/\n", CONSOLE), ("http://localhost:8089", "http://localhost:8089"),
    ("", ""), ("console.example.com", ""), ("https://a.example/ <b>", ""), ("javascript:alert(1)", ""),
])
def test_console_url_file(cfg, text, want):
    assert public_links.console_url(cfg.status_dir.parent / "status-server") == ""
    set_console(cfg, text)
    assert public_links.console_url(cfg.status_dir.parent / "status-server") == want


def test_the_command_and_the_site_agree(cfg, tmp_path, monkeypatch, capsys):
    clip = tmp_path / "a.mp3"
    clip.write_bytes(b"ID3x")
    assert main_review([*ITEM, "--file", str(clip)]) == 0
    assert f"{cfg.public_url}/?p=review-voice" in capsys.readouterr().out
    monkeypatch.setenv("ALICE_STATUS_PUBLIC_URL", "http://alice.example:8095")
    assert main_review(["update", "voice"]) == 0
    assert "http://alice.example:8095/?p=review-voice" in capsys.readouterr().out

    set_console(cfg, CONSOLE)   # read on every use: nothing restarts
    assert main_review(["update", "voice"]) == 0
    assert capsys.readouterr().out.strip().endswith(f"{CONSOLE}/review/voice")
    (row,) = section_renderers(cfg)["your_todo"]()["reviews"]
    assert row["link"] == f"{CONSOLE}/review/voice"
    handle_review_action(cfg, {"key": "k", "slug": "voice", "action": "approve"})
    (surface,) = cfg.surface_dir.glob("*.md")
    assert f"{CONSOLE}/review/voice" in surface.read_text() and cfg.public_url not in surface.read_text()


@pytest.mark.parametrize("url, home", [
    ("http://10.1.2.3:8095/?p=review-x", True), ("http://192.168.1.2/", True), ("http://172.20.0.1", True),
    ("http://127.0.0.1:80", True), ("http://localhost:3000", True), ("http://nas.local/a", True),
    ("http://nas:8080/a", True), ("http://[fd00::1]:80/", True),
    ("https://example.com", False), ("http://172.32.0.1", False), ("http://8.8.8.8/x", False),
])
def test_home_only(url, home):
    assert public_links.home_only(f"Look: [here]({url}).") == ([url] if home else [])


def test_commands_warn_but_still_post(cfg, tmp_path, capsys):
    assert main_chat(["Ready: http://192.168.1.2:8095/?p=x."]) == 0
    got = capsys.readouterr()
    assert "posted to chat" in got.out and "home network: http://192.168.1.2:8095/?p=x." in got.err
    assert main_chat(["Ready: https://example.com"]) == 0 and capsys.readouterr().err == ""
    assert main_waiting_ask(["Open it", "--link", "http://nas.local/x"]) == 0
    assert "http://nas.local/x" in capsys.readouterr().err
    assert main_review([*ITEM, "--link", "http://192.168.1.2/game"]) == 0
    assert "http://192.168.1.2/game" in capsys.readouterr().err
    rows = (cfg.status_dir / ".chat.jsonl").read_text().splitlines()
    assert len(rows) == 2 and "home network" not in json.loads(rows[0])["text"]
