"""Notes on AI models: the format, the page's view of them, and bin/model-note."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "apps/alice-console"))
from backend import model_notes as mn  # noqa: E402

CLAIM = {"text": "Clear speech", "source": "a test note", "date": "2026-01-02"}


def write(root: Path, nid: str, **over) -> None:
    note = {"id": nid, "name": nid.title(), "job": "chat", "status": "in use", "tested": "tested",
            "strengths": [CLAIM], **over}
    (root / f"{nid}.yaml").write_text(yaml.safe_dump(note))


@pytest.fixture
def root(tmp_path: Path) -> Path:
    d = tmp_path / "inner/models"
    d.mkdir(parents=True)
    return d


def run(tmp_path: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([str(REPO / "bin/model-note"), *args], capture_output=True, text=True,
                          env={**os.environ, "ALICE_MIND": str(tmp_path)})


def test_check_names_every_mistake():
    assert mn.check({"id": "a", "name": "A", "job": "chat", "status": "in use", "tested": "none"}) == []
    got = "\n".join(mn.check({
        "id": "a", "name": "A", "job": "juggling", "status": "in use", "tested": "tested", "colour": "red",
        "strengths": [{"text": "good"}], "compared": [{"text": "won", "source": "s", "date": "2026-01-01"}]}))
    for part in ("juggling", "colour", "strengths 1: needs a source", "strengths 1: needs the source's date",
                 "compared 1: needs 'against'"):
        assert part in got
    maker = [{"text": "best ever", "source": "model card", "basis": "maker"}]
    assert mn.check({"id": "a", "name": "A", "job": "chat", "status": "in use", "tested": "tested",
                     "strengths": maker}) == ["tested, but no claim of ours to show for it"]


@pytest.mark.parametrize("private", [True, "yes", "false", None, 1])
def test_private_models_leave_no_trace(root, private):
    write(root, "secretone", name="Secret One", aliases=["hushmodel"], private=private)
    write(root, "openone", also=["coding"], status_note="replaced secret_one last week",
          sources=["log of hushmodel", "plain log"],
          compared=[{"against": "HushModel", "text": "lost", "source": "x", "date": "2026-01-01"},
                    {"against": "Other", "text": "won", "source": "x", "date": "2026-01-01"}])
    (root / mn.PICKS).write_text(yaml.safe_dump({
        "chat": {"pick": "openone", "runner_up": "secretone", "reason": "r", "source": "s"},
        "coding": {"pick": "openone", "reason": "faster than hushmodel", "source": "s"},
        "music": {"pick": "gone", "reason": "r", "source": "s"},
        "video": {"pick": None, "reason": "nothing tested yet", "source": "s"}}))
    v = mn.page_view(root)
    text = json.dumps(v).lower()
    assert "secret" not in text and "hush" not in text and "private" not in text
    assert [m["id"] for m in v["models"]] == ["openone"]
    assert [c["against"] for c in v["models"][0]["compared"]] == ["Other"]
    assert v["models"][0]["sources"] == ["plain log"]
    assert [p["job"] for p in v["picks"]] == ["video"]


def test_a_broken_file_is_left_out_and_its_name_too(root):
    write(root, "openone", strengths=[CLAIM, {**CLAIM, "text": "beats brokenone"}])
    (root / "brokenone.yaml").write_text("private: true\nname: [oops")
    v = mn.page_view(root)
    assert [len(m["strengths"]) for m in v["models"]] == [1]
    assert "brokenone" not in json.dumps(v)
    assert mn.page_view(root / "missing")["models"] == []


def test_command_adds_updates_picks_and_refuses(tmp_path):
    assert run(tmp_path, "add", "voice-1", "--name", "Voice 1", "--job", "speech").returncode == 0
    path = tmp_path / "inner/models/voice-1.yaml"
    before = path.read_text()
    r = run(tmp_path, "update", "voice-1", "--good", "warm")
    assert r.returncode == 2 and "--source" in r.stderr and path.read_text() == before
    assert run(tmp_path, "update", "voice-1", "--tested", "tested").returncode == 2
    assert run(tmp_path, "add", "voice-1", "--name", "X", "--job", "speech").returncode == 2
    assert run(tmp_path, "add", "../x", "--name", "X", "--job", "speech").returncode == 2
    r = run(tmp_path, "update", "voice-1", "--status", "in use", "--tested", "tested", "--good", "warm",
            "--compared", "Voice 0", "won 7 of 10", "--source", "test log", "--date", "2026-01-02")
    assert r.returncode == 0, r.stderr
    note = yaml.safe_load(path.read_text())
    assert note["compared"] == [{"against": "Voice 0", "text": "won 7 of 10", "source": "test log",
                                 "date": "2026-01-02", "basis": "ours"}]
    assert run(tmp_path, "pick", "speech", "voice-1", "--reason", "warm", "--source", "test log").returncode == 0
    assert mn.page_view(path.parent)["picks"][0]["pick"] == {"id": "voice-1", "name": "Voice 1"}
    assert run(tmp_path, "add", "adult-1", "--name", "Adult 1", "--job", "chat", "--private").returncode == 0
    assert run(tmp_path, "pick", "chat", "adult-1", "--reason", "r", "--source", "s").returncode == 2
    assert run(tmp_path, "pick", "music", "none", "--reason", "nothing tried", "--source", "s").returncode == 0
    assert mn.page_view(path.parent)["picks"][-1]["pick"] is None
    assert run(tmp_path, "check").returncode == 0
    (path.parent / "bad.yaml").write_text("name: x")
    assert run(tmp_path, "check").returncode == 1


def test_endpoint_is_owner_only():
    from backend import principals
    assert principals.route_allowed({"role": "owner"}, "GET", "/api/nav/model-notes")
    assert not principals.route_allowed({"role": "household"}, "GET", "/api/nav/model-notes")
