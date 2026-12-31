"""What a stranger's new install must not do: ask for the author's machines, or crash for want of a sign-in."""
from __future__ import annotations

import asyncio
import os
import pathlib
import re
import subprocess

import pytest
import yaml

from alice_speaking.infra import sign_in
from core.env_setting import env_setting

ROOT = pathlib.Path(__file__).resolve().parents[1]
HOME_NET = re.compile(r"\b10\.(?:20\.30|200\.0)\.\d+")


def _values_in_python(path: pathlib.Path) -> list[str]:
    """Strings the code works with: no comments, no docstrings, no help texts of more than a line."""
    import ast

    tree = ast.parse(path.read_text(encoding="utf-8"))
    docs = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant)}
    return [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)
            and id(n) not in docs and HOME_NET.search(n.value)]


def test_no_default_points_at_the_authors_network() -> None:
    # alice_mam runs only by hand, with a login nobody else has, and mam_fetch.py is pinned to the
    # version the author reviewed. signal_outbound only gives names to callers it sees.
    known = ("src/alice_mam/", "src/alice_speaking/signal_outbound.py")
    found = {str(p.relative_to(ROOT)): v for p in (ROOT / "src").rglob("*.py")
             if not str(p.relative_to(ROOT)).startswith(known) and (v := _values_in_python(p))}
    assert found == {}
    for name in ("docker-compose.yml", "docker-compose.app.yml", "litellm/config.yaml"):
        assert not HOME_NET.search(yaml.safe_dump(yaml.safe_load((ROOT / "sandbox" / name).read_text()))), name
    lines = (ROOT / "config/alice.env.example").read_text().splitlines()
    assert not [ln for ln in lines if HOME_NET.search(ln) and not ln.startswith("#")]


def test_a_setting_comes_from_the_environment_or_else_from_alice_env(tmp_path, monkeypatch) -> None:
    (tmp_path / "alice.env").write_text('# X_URL=no\nX_URL="http://face:1"\n')
    monkeypatch.setenv("ALICE_CONFIG", str(tmp_path / "alice.env"))
    monkeypatch.delenv("X_URL", raising=False)
    assert env_setting("X_URL") == "http://face:1"
    assert env_setting("Y_URL", "z") == "z"
    monkeypatch.setenv("X_URL", "")
    assert env_setting("X_URL") == ""


def test_the_face_is_found_through_alice_env_and_is_nowhere_without(tmp_path, monkeypatch) -> None:
    from alice_speaking.infra.face_presence import FacePresence

    monkeypatch.delenv("ALICE_FACE_URL", raising=False)
    monkeypatch.setenv("ALICE_CONFIG", str(tmp_path / "alice.env"))
    assert not FacePresence().enabled
    (tmp_path / "alice.env").write_text("ALICE_FACE_URL=http://face:8080\n")
    assert FacePresence().enabled


@pytest.fixture
def no_login(tmp_path, monkeypatch):
    for name in ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    env = tmp_path / "alice.env"
    env.write_text("CLAUDE_CODE_OAUTH_TOKEN=\n")
    monkeypatch.setenv("ALICE_CONFIG", str(env))
    monkeypatch.setattr(sign_in, "LOOK_EVERY_S", 0.01)
    (tmp_path / "mind/config").mkdir(parents=True)
    (tmp_path / "mind/config/model.yml").write_text("speaking:\n  harness: claude-code\n  backend: subscription\n")
    (tmp_path / "state").mkdir()
    return tmp_path


def test_she_waits_for_the_sign_in_and_goes_on_by_herself(no_login) -> None:
    note, alive = no_login / "state" / sign_in.WAITING_FILE, no_login / "alive"

    async def run() -> bool:
        waiting = asyncio.create_task(sign_in.wait_for_sign_in(no_login / "mind", no_login / "state", alive))
        await asyncio.sleep(0.1)
        assert not waiting.done() and note.exists() and alive.exists()
        (no_login / "alice.env").write_text("CLAUDE_CODE_OAUTH_TOKEN=made-up\n")
        return await asyncio.wait_for(waiting, 5)

    assert asyncio.run(run()) is True
    assert not note.exists()


def test_with_a_sign_in_nothing_waits(no_login) -> None:
    (no_login / "alice.env").write_text("ANTHROPIC_API_KEY=made-up\n")
    (no_login / "state" / sign_in.WAITING_FILE).touch()          # left over
    assert asyncio.run(sign_in.wait_for_sign_in(no_login / "mind", no_login / "state", no_login / "alive")) is False
    assert not (no_login / "state" / sign_in.WAITING_FILE).exists()


def test_a_branch_can_be_tried_before_it_is_released(tmp_path) -> None:
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]
    src = tmp_path / "src"
    src.mkdir()
    for cmd in (["init", "-q", "-b", "master"], ["commit", "-q", "--allow-empty", "-m", "a"], ["switch", "-q", "-c", "trial"]):
        subprocess.run([*git, *cmd], cwd=src, check=True)
    (src / "install.sh").write_text('#!/bin/sh\necho "installing $(git symbolic-ref -q HEAD || echo detached)"\n')
    (src / "install.sh").chmod(0o755)
    subprocess.run([*git, "add", "."], cwd=src, check=True)
    subprocess.run([*git, "commit", "-q", "-m", "b"], cwd=src, check=True)
    subprocess.run([*git, "switch", "-q", "master"], cwd=src, check=True)
    out = subprocess.run(["bash", "-c", (ROOT / "get-alice.sh").read_text()], capture_output=True, text=True,
                         env={**os.environ, "ALICE_DIR": str(tmp_path / "alice"), "ALICE_SOURCE": str(src), "ALICE_BRANCH": "trial"})
    assert out.returncode == 0, out.stderr
    assert "installing detached" in out.stdout
