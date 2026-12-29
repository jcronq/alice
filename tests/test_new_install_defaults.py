"""What a new install does before its owner has set anything."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from alice_speaking.infra import config

REPO = Path(__file__).resolve().parent.parent


@pytest.mark.parametrize("line, url", [
    ("", ""),
    ("COZYHEM_EVENTS_URL=\n", ""),
    ("COZYHEM_EVENTS_URL=http://hub.example/events\n", "http://hub.example/events"),
])
def test_smart_home_events_only_with_an_address(tmp_path, monkeypatch, line, url) -> None:
    monkeypatch.delenv("COZYHEM_EVENTS_URL", raising=False)
    env = tmp_path / "alice.env"
    env.write_text(line)
    monkeypatch.setenv("ALICE_CONFIG", str(env))
    monkeypatch.setenv("ALICE_MIND", str(tmp_path))
    assert config.load().cozyhem_events_url == url


@pytest.mark.skipif(shutil.which("jq") is None, reason="needs jq")
@pytest.mark.parametrize("settings, enabled", [
    ({}, "true"),
    ({"memory_worker": {}}, "true"),
    ({"memory_worker": {"enabled": True}}, "true"),
    ({"memory_worker": {"enabled": False}}, "false"),
])
def test_the_memory_worker_can_be_switched_off(settings, enabled) -> None:
    """The service asked jq for `.enabled // true`, which is true for false."""
    script = (REPO / "sandbox/s6/alice-memory-worker/run").read_text()
    [query] = re.findall(r"jq -r '(\.memory_worker\.enabled[^']*)'", script)
    got = subprocess.run(["jq", "-r", query], input=json.dumps(settings),
                         capture_output=True, text=True, check=True)
    assert got.stdout.strip() == enabled
