"""The switches for thinking and memory: reading, changing one line, and saying how they are."""

from __future__ import annotations

import itertools
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

from core.config import model as model_config
from core.config import parts

REPO = Path(__file__).resolve().parents[1]
NOW = 1_800_000_000.0

# (file, what thinking.enabled is in it: True, False or None for "not said")
YAMLS = {
    "block": ("speaking:\n  model: a\nthinking:\n  harness: claude-code\n  model: b\nviewer:\n  model: c\n", None),
    "on": ("thinking:\n  enabled: true  # by hand, in May\n  model: b\n", True),
    "off": ("# mine\nthinking:\n    model: b\n\n    # why not\n    enabled: false\nviewer: {}\n", False),
    "yes and no": ("thinking:\n  enabled: no\n", False),
    "of a stage": ("thinking:\n  model: b\n  stages:\n    active:\n      enabled: false\n", None),
    "of another": ("speaking:\n  enabled: false\nthinking:\n  model: b\n", None),
    "missing": ("speaking:\n  model: a", None),
    "empty block": ("thinking:\nviewer:\n  model: c\n", None),
    "null": ("thinking: ~\nviewer:\n  model: c\n", None),
    "one line": ("thinking: {harness: pi, backend: pi, model: x/y}  # short\n", None),
    "one line, off": ("thinking: {harness: pi, enabled: false, backend: pi}\n", False),
    "one line, empty": ("thinking: {}\n", None),
    "several lines": ("thinking: {\n  harness: pi,\n  backend: pi\n}\nviewer:\n  model: c\n", None),
    "taken over": ("base: &b\n  model: x\n  enabled: false\nthinking:\n  <<: *b\n  model: y\n", False),
    "taken over whole": ("base: &b\n  model: x\nthinking: *b\n", None),
    "quoted": ('"thinking":\n  "model": b\n  "enabled": true\n', True),
    "windows": ("thinking:\r\n  model: b\r\nviewer:\r\n  model: c\r\n", None),
    "value without a word": ("thinking:\n  model: 'enabled: false'\n", None),
}


@pytest.fixture(params=["with PyYAML", "without"])
def either(request, monkeypatch):
    if request.param == "without":
        monkeypatch.setattr(parts, "yaml", None)


@pytest.mark.parametrize("name", YAMLS)
def test_reads_it_as_yaml_does(name, either) -> None:
    text, want = YAMLS[name]
    assert (yaml.safe_load(text).get("thinking") or {}).get("enabled") == want
    assert parts.yaml_get(text, "thinking", "enabled") is want


@pytest.mark.parametrize("name, on", itertools.product(YAMLS, [True, False]))
def test_changes_that_setting_and_nothing_else(name, on, either) -> None:
    text = YAMLS[name][0]
    new = parts.yaml_set(text, "thinking", "enabled", on)
    before, after = yaml.safe_load(text), yaml.safe_load(new)
    assert after["thinking"].pop("enabled") is on
    want = dict(before.pop("thinking", None) or {})
    want.pop("enabled", None)
    assert after.pop("thinking") == want and after == before
    for comment in ("# mine", "# by hand, in May", "# why not", "# short"):
        assert (comment in new) == (comment in text)
    assert ("\r\n" in text) == ("\r\n" in new) and "\n" not in new.replace("\r\n", "") or "\r\n" not in text
    assert parts.yaml_set(new, "thinking", "enabled", on) == new


def test_a_setting_tied_to_others_is_left_alone() -> None:
    text = "thinking: &t\n  model: b\nviewer:\n  <<: *t\n"
    with pytest.raises(parts.SettingsError, match="tied to other settings"):
        parts.yaml_set(text, "thinking", "enabled", False)


@pytest.mark.parametrize("text", ["thinking: [1]\n", "thinking: sometimes\n", "- a\n", "thinking:\n  a: [\n"])
def test_a_file_that_makes_no_sense_is_not_changed(text) -> None:
    with pytest.raises(parts.SettingsError):
        parts.yaml_set(text, "thinking", "enabled", True)


JSONS = [
    '{}', '{\n}\n', '{"a": 1}', '{\n  "speaking": {\n    "x": [1, 2],\n    "ü": "}\\"{"\n  }\n}\n',
    '{\n    "memory_worker": {\n        "stage_c": {"a": true}\n    },\n    "z": null\n}',
    '{"memory_worker": {}}', '{"memory_worker": {"enabled": false, "cadence_minutes": 5}}',
    '{\n  "memory_worker": {},\n  "x": 1\n}\n',
]


@pytest.mark.parametrize("text", JSONS)
@pytest.mark.parametrize("path, value", [(("memory_worker", "enabled"), True), (("memory_worker", "cadence_minutes"), 7)])
def test_json_keeps_its_looks(text, path, value) -> None:
    new = parts.json_set(text, path, value)
    want = json.loads(text)
    want.setdefault("memory_worker", {})[path[1]] = value
    assert json.loads(new) == want
    assert parts.json_get(new, *path) == value
    for piece in ('"x": [1, 2]', '"ü": "}\\"{"', '"stage_c": {"a": true}'):
        assert (piece in new) == (piece in text)


@pytest.mark.parametrize("text", ["", "[]", "{", '{"memory_worker": 3}'])
def test_json_that_makes_no_sense_is_not_changed(text) -> None:
    with pytest.raises(parts.SettingsError):
        parts.json_set(text, ("memory_worker", "enabled"), True)


# ---- the parts ----


@pytest.fixture
def mind(tmp_path: Path) -> Path:
    (tmp_path / "mind/config").mkdir(parents=True)
    (tmp_path / "state").mkdir()
    return tmp_path / "mind"


def test_what_nobody_has_said(mind: Path) -> None:
    assert not parts.is_on(mind, "thinking")
    assert parts.is_on(mind, "memory")


@pytest.mark.parametrize("name", [n for n in YAMLS if "pi" not in YAMLS[n][0]])
def test_thinking_goes_by_the_same_word(mind: Path, name) -> None:
    (mind / "config/model.yml").write_text(YAMLS[name][0])
    assert model_config.load(mind).thinking.enabled is parts.is_on(mind, "thinking")


def test_speaking_and_the_viewer_stay_on_without_a_word(mind: Path) -> None:
    for made in (model_config.load(mind), model_config.from_mapping({}), model_config.ModelConfig(),
                 model_config.from_mapping({"speaking": {}, "thinking": {}, "viewer": {}}),
                 model_config.ModelConfig.subscription_default(), model_config.ModelConfig.api_default()):
        assert (made.speaking.enabled, made.thinking.enabled, made.viewer.enabled) == (True, False, True)


def test_switching_keeps_rights_and_links(mind: Path, tmp_path: Path) -> None:
    real = tmp_path / "elsewhere.yml"
    real.write_text("thinking:\n  model: b\n")
    real.chmod(0o640)
    (mind / "config/model.yml").symlink_to(real)
    parts.switch(mind, "thinking", True)
    assert (mind / "config/model.yml").is_symlink() and real.stat().st_mode & 0o777 == 0o640
    assert parts.is_on(mind, "thinking")
    parts.switch(mind, "memory", False)                      # no such file yet
    assert not parts.is_on(mind, "memory")
    assert not list(mind.rglob("*.tmp"))


def test_thinking_needs_a_model_first(mind: Path) -> None:
    with pytest.raises(parts.SettingsError, match="which model"):
        parts.switch(mind, "thinking", True)


def log(mind: Path, part: str, *events: tuple[float, dict]) -> None:
    name = {"thinking": "thinking.log", "memory": "memory-worker.log"}[part]
    (mind.parent / "state" / name).write_text("".join(json.dumps({"ts": NOW - ago, **e}) + "\n" for ago, e in events))


def how(mind: Path, part: str, changed_ago: float) -> tuple[str, str]:
    for path in (mind / "config").iterdir():
        os.utime(path, (NOW - changed_ago,) * 2)
    got = parts.state(mind, mind.parent / "state", part, now=NOW)
    return got["state"], got["why"]


def test_how_thinking_is(mind: Path) -> None:
    (mind / "config/model.yml").write_text("thinking:\n  model: b\n")
    log(mind, "thinking", (60, {"event": "exception", "type": "X"}))
    assert how(mind, "thinking", 9e5) == ("off", "")         # and not "failed"
    parts.switch(mind, "thinking", True)
    log(mind, "thinking", (9e6, {"event": "wake_end"}))
    assert how(mind, "thinking", 60) == ("starting", "")
    assert how(mind, "thinking", 3600) == ("failed", "silent")
    log(mind, "thinking", (30, {"event": "wake_start"}))
    assert how(mind, "thinking", 60) == ("running", "")
    log(mind, "thinking", (99, {"event": "wake_end"}), (50, {"event": "exception", "type": "KernelError"}),
        (20, {"event": "wake_start"}))
    assert how(mind, "thinking", 60) == ("failed", "KernelError")
    log(mind, "thinking", (99, {"event": "exception"}), (50, {"event": "wake_end"}))
    assert how(mind, "thinking", 60) == ("running", "")


def test_how_memory_is(mind: Path) -> None:
    parts.switch(mind, "memory", True)
    assert how(mind, "memory", 60) == ("starting", "")
    beat = {"event": "memory_worker_heartbeat", "stage_b_error": None, "stage_b_errors": 0}
    log(mind, "memory", (1700, beat))
    assert how(mind, "memory", 9e5) == ("running", "")
    log(mind, "memory", (1700, {**beat, "stage_b_error": "OSError: /home/somebody/secret"}))
    assert how(mind, "memory", 9e5) == ("failed", "OSError")
    parts.switch(mind, "memory", False)
    assert how(mind, "memory", 9e5) == ("off", "")


def run(*args: str, mind: Path) -> subprocess.CompletedProcess:
    """As the loops and the owner run it: by its path, on its own."""
    return subprocess.run([sys.executable, "-I", str(REPO / "src/core/config/parts.py"), "--mind", str(mind),
                           "--state-dir", str(mind.parent / "state"), *args], capture_output=True, text=True)


def test_by_hand(mind: Path) -> None:
    (mind / "config/model.yml").write_text("thinking:\n  model: b\n")
    assert run(mind=mind).stdout == "thinking: off\nmemory: on, starting\n" or "failed" not in run(mind=mind).stdout
    assert run("--is-on", "thinking", mind=mind).returncode == 3
    assert "also when you aren't talking" in run("thinking", "on", mind=mind).stdout
    assert run("--is-on", "thinking", mind=mind).returncode == 0
    assert "aren't filed until you switch it on again" in run("memory", "off", mind=mind).stdout
    assert run("memory", mind=mind).stdout == "memory: off\n"
    (mind / "config/model.yml").unlink()
    done = run("thinking", "on", mind=mind)
    assert done.returncode == 1 and "Traceback" not in done.stderr


def test_reading_the_state_of_a_long_log_is_quick(mind: Path) -> None:
    (mind / "config/model.yml").write_text("thinking:\n  enabled: true\n")
    line = json.dumps({"ts": time.time(), "event": "tool_use", "x": "y" * 900}) + "\n"
    (mind.parent / "state/thinking.log").write_text(line * 60_000)
    begun = time.monotonic()
    assert parts.state(mind, mind.parent / "state", "thinking")["state"] == "running"
    assert time.monotonic() - begun < 1
