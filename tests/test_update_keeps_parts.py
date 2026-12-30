"""An update switches nobody's thinking or memory on or off: alice-update as it is, forward and back,
from an install older than the command and from one of 0.43.0, whatever its settings say."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from alice_thinking.memory_worker import stage_d
from core.config import model as model_config
from core.config import parts
from tests.test_alice_update import REPO, World, git, ok, world  # noqa: F401

BLOCK = "speaking:\n  harness: claude-code\n  model: a\n{}viewer:\n  model: c\n"
THINK = "thinking:\n  harness: claude-code\n  backend: subscription\n  model: b\n"
#: One like the author's: comments, other models, settings of the owner's own in both files.
OWN_YML = """\
# 2026-11-05: which model does what
speaking:
  harness: claude-code
  backend: subscription
  model: opus-latest
thinking:
  enabled: {}   # background services off; free local slots
  harness: pi
  backend: pi
  # hermes CLI isn't installed in this container
  model: llm-proxy/some-model-q5
  stages:
    active: {{model: llm-proxy/some-model-q8}}
backends:
  pi:
    base_url: http://proxy.example:4000/v1
"""
OWN_JSON = """\
{{
  "speaking": {{"quiet_hours": {{"start": "23:00", "end": "08:00"}}, "allowed": ["a", "b"]}},
  "memory_worker": {{
    "stage_d": {{"pairs_dedup_lookback_days": 14}},
    "stage_c": {{"atomize_disambiguate_on_collision": true}}{}
  }},
  "thinking": {{"active_cadence_minutes": 2}}
}}
"""

# name: (model.yml, alice.config.json); None: there is no such file
MINDS = {
    "nothing said, both run": (BLOCK.format(THINK), '{\n  "speaking": {\n    "soul_pages": true\n  }\n}\n'),
    "no files": (None, None),
    "both off": (BLOCK.format(THINK + "  enabled: false\n"), '{"memory_worker": {"enabled": false}}'),
    "only thinking": (BLOCK.format(THINK + "  enabled: true\n"), '{"memory_worker": {"enabled": false}}'),
    "only thinking, unsaid": (BLOCK.format(THINK), '{"memory_worker": {"enabled": false}}'),
    "only memory": (BLOCK.format(THINK + "  enabled: false\n"), '{"memory_worker": {"enabled": true}}'),
    "only memory, unsaid": (BLOCK.format(THINK + "  enabled: false\n"), "{}"),
    "no block of thinking": (BLOCK.format(""), "{}"),
    "on one line": (BLOCK.format("thinking: {harness: claude-code, model: b}\n"), '{"memory_worker": {}}'),
    "taken over": ("speaking: &s\n  model: a\nthinking:\n  <<: *s\nviewer: *s\n", "{}"),
    "tied to the viewer": ("thinking: &t\n  model: a\nviewer:\n  <<: *t\n", "{}"),
    "the owner's own, on": (OWN_YML.format("true"), OWN_JSON.format("")),
    "the owner's own, off": (OWN_YML.format("false"), OWN_JSON.format(',\n    "enabled": false')),
}


def before(model: str | None, config: str | None) -> tuple[bool, bool]:
    """What ran in 0.43.0: both, unless switched off."""
    block = (yaml.safe_load(model or "") or {}).get("thinking") or {}
    return block.get("enabled", True), ((json.loads(config or "{}")).get("memory_worker") or {}).get("enabled", True)


def now(mind: Path) -> tuple[bool, bool]:
    assert model_config.load(mind).thinking.enabled is parts.is_on(mind, "thinking")
    return parts.is_on(mind, "thinking"), parts.is_on(mind, "memory")


def without_word(data: dict) -> dict:
    """The settings but for what the update writes down; a block with nothing else in it isn't there."""
    rest = {k: {a: b for a, b in v.items() if a != "enabled"} if isinstance(v, dict) else v
            for k, v in data.items()}
    return {k: v for k, v in rest.items() if v != {}}


@pytest.mark.parametrize("name", MINDS)
@pytest.mark.parametrize("old", ["0.42.1", "0.43.0"])
def test_what_ran_runs_and_what_did_not_does_not(world: World, old: str, name: str) -> None:  # noqa: F811
    def as_released(root: Path) -> None:
        (root / "migrations/0003_write_down_which_parts_run.py").unlink()
        shutil.rmtree(root / "src/core")

    if old == "0.43.0":
        world.publish("0.43.0", as_released)
    world.install()
    model, config = MINDS[name]
    for rel, text in (("model.yml", model), ("alice.config.json", config)):
        path = world.mind / "config" / rel
        path.unlink(missing_ok=True)
        if text is not None:
            path.write_text(text)
    if old == "0.43.0" and model is not None:       # it has had the first two
        (world.mind / ".alice").mkdir(exist_ok=True)
        (world.mind / ".alice/migrations.json").write_text(
            json.dumps({"applied": {"0002_write_down_the_models_in_use": {}}}))

    world.publish("0.43.1")
    said = ok(world.update_from_outside("--yes", "--switch-to-releases"))
    assert now(world.mind) == before(model, config)
    assert "couldn't be" not in said
    path = world.mind / "config/alice.config.json"
    assert (path.read_text() if path.exists() else None) == config           # memory's settings aren't touched
    assert stage_d._load_stage_d_config(world.mind).enabled                  # and it does as much as it did
    model_now = yaml.safe_load((world.mind / "config/model.yml").read_text())
    if model is not None:
        assert without_word(model_now) == without_word(yaml.safe_load(model))
        assert all(line in (world.mind / "config/model.yml").read_text() for line in model.splitlines() if "#" in line)
    if before(model, config)[0] is False or "enabled: true" in (model or ""):
        assert (world.mind / "config/model.yml").read_text() == model

    # The next update has nothing to add.
    kept = {"model.yml": (world.mind / "config/model.yml").read_bytes()}
    world.publish("0.43.2")
    ok(world.update_from_outside("--yes"))
    assert {p: (world.mind / "config" / p).read_bytes() for p in kept} == kept
    ok(world.update_from_outside("--rollback", "--yes"))
    assert {p: (world.mind / "config" / p).read_bytes() for p in kept} == kept


@pytest.mark.parametrize("name", MINDS)
@pytest.mark.parametrize("old", ["0.42.1", "0.43.0"])
def test_going_back_puts_the_files_back(world: World, old: str, name: str) -> None:  # noqa: F811
    if old == "0.43.0":
        def as_released(root: Path) -> None:
            (root / "migrations/0003_write_down_which_parts_run.py").unlink()
            shutil.rmtree(root / "src/core")
        world.publish("0.43.0", as_released)
    world.install()
    for rel, text in zip(("model.yml", "alice.config.json"), MINDS[name]):
        path = world.mind / "config" / rel
        path.unlink(missing_ok=True)
        if text is not None:
            path.write_text(text)
    was = world.snapshot()
    world.publish("0.43.1")
    ok(world.update_from_outside("--yes", "--switch-to-releases"))
    assert world.snapshot() != was
    ok(world.update_from_outside("--rollback", "--yes"))
    assert world.snapshot() == was


def test_a_switch_used_since_survives_going_back(world: World) -> None:  # noqa: F811
    world.install()
    (world.mind / "config/model.yml").write_text(BLOCK.format(THINK))
    world.publish("0.43.1")
    ok(world.update_from_outside("--yes", "--switch-to-releases"))
    parts.switch(world.mind, "thinking", False)
    ok(world.update_from_outside("--rollback", "--yes"))
    assert "enabled: false" in (world.mind / "config/model.yml").read_text()


def test_settings_nobody_can_read_are_told(world: World) -> None:  # noqa: F811
    world.install()
    (world.mind / "config/model.yml").write_text("thinking: [\n")
    (world.mind / "config/alice.config.json").write_text("{")
    world.publish("0.43.1")
    said = ok(world.update_from_outside("--yes", "--switch-to-releases"))
    assert said.count("couldn't be") == 1
    assert (world.mind / "config/model.yml").read_text() == "thinking: [\n"


# ---- a new install, and a mind brought along ----


def init(tmp: Path, *, brought: str | None = None, thought: bool = False) -> Path:
    home, mind = tmp / "home", tmp / "mind"
    home.mkdir()
    env = {"HOME": str(home), "PATH": f"{REPO / 'tests/fixtures/alice_update'}:{Path(sys.executable).parent}:/usr/bin:/bin",
           "FAKE_DOCKER": str(tmp), "GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@example.com"}
    if brought is not None:
        (mind / "config").mkdir(parents=True)
        (mind / "config/model.yml").write_text(brought)
        (mind / "config/alice.config.json").write_text("{}")
        git(mind, "init", "-q")
    if thought:
        (mind / "inner/thoughts/2026-01-01").mkdir(parents=True)
        (mind / "inner/thoughts/2026-01-01/a.md").write_text("hm")
    # The command alone, as install.sh calls it: nothing of this repo's data/ is touched.
    done = subprocess.run([str(REPO / "bin/alice-init"), "--target", str(mind), *([] if brought is not None else ["--yes"])],
                          input=f"2\n{mind}\nn\n" if brought is not None else "", env=env, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return mind


def test_a_new_alice_keeps_notes_and_does_not_think_by_herself(tmp_path: Path) -> None:
    mind = init(tmp_path)
    assert now(mind) == (False, True)
    config = json.loads((mind / "config/alice.config.json").read_text())
    assert not stage_d._load_stage_d_config(mind).enabled
    # Said, not only left out: a later update takes what is left out for an old install.
    assert yaml.safe_load((mind / "config/model.yml").read_text())["thinking"]["enabled"] is False
    assert config["memory_worker"]["enabled"] is True
    assert yaml.safe_load((mind / "config/model.yml.example").read_text())["thinking"]["enabled"] is False


@pytest.mark.parametrize("said, on", [("", True), ("  enabled: false\n", False), ("  enabled: true\n", True)])
def test_a_mind_brought_along_goes_on_as_it_was(tmp_path: Path, said: str, on: bool) -> None:
    mind = init(tmp_path, brought=BLOCK.format(THINK + said))
    assert now(mind) == (on, True)
    assert (mind / "config/alice.config.json").read_text() == "{}"


@pytest.mark.parametrize("thought", [False, True])
def test_where_she_has_thought_before_she_goes_on(tmp_path: Path, thought: bool) -> None:
    (tmp_path / "config").mkdir()
    if thought:
        (tmp_path / "inner/thoughts").mkdir(parents=True)
        (tmp_path / "inner/thoughts/a.md").write_text("hm")
    subprocess.run([str(REPO / "bin/_alice-model-yml.sh"), "subscription", str(tmp_path)], check=True)
    assert parts.is_on(tmp_path, "thinking") is thought


def test_the_installer_asks_nothing_about_it() -> None:
    asked = [line for line in (REPO / "install.sh").read_text().splitlines() if "confirm " in line or "ask " in line]
    assert asked and not [line for line in asked if "think" in line.lower() or "memory" in line.lower()]
