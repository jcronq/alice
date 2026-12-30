"""An ask that is ``for:`` somebody: on their list and the owner's. The lists themselves, on a real
console: test_alice_console_isolation_data.py."""
from __future__ import annotations

import json

import pytest

from status_site import cli, server


@pytest.fixture
def ask(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("STATUS_DIR", str(tmp_path))
    monkeypatch.setenv("ALICE_MIND", str(tmp_path / "mind"))     # and not this machine's tasks

    def run(*args: str) -> str:
        assert cli.main_waiting_ask(list(args)) == 0
        return capsys.readouterr().out.strip()

    return run


def test_the_mark_stays_all_the_way_to_the_card(ask, tmp_path):
    hers, his = ask("**Pick a colour**: for the shed", "--for", "Sam"), ask("**Call the bank**: today")
    cfg = server.Config(status_dir=tmp_path, surface_dir=tmp_path / "s", upload_dir=tmp_path / "u", key="k")
    section = server.section_renderers(cfg)["your_todo"]()
    assert {c["id"]: c.get("for") for c in section["your_todo_cards"]} == {hers: "sam", his: None}


def test_a_new_version_is_still_theirs(ask, tmp_path):
    new = ask("**Pick a colour**: for the barn", "--replace", ask("**Pick a colour**: x", "--for", "sam"))
    rows = {r["id"]: r for r in map(json.loads, (tmp_path / "asks.jsonl").read_text().splitlines())}
    assert rows[new]["for"] == "sam"


@pytest.mark.parametrize("name", ["", "Sam and Kim", "../x"])
def test_a_name_that_is_nobodys_is_refused(tmp_path, monkeypatch, name):
    monkeypatch.setenv("STATUS_DIR", str(tmp_path))
    assert cli.main_waiting_ask(["x", "--for", name]) == 2 and not (tmp_path / "asks.jsonl").exists()
