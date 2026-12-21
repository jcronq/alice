"""status_site.sources.bg_workers — reads Speaking's workers.json."""
from __future__ import annotations

import json
from datetime import datetime

from status_site.sources import bg_workers


def _write(path, workers):
    path.write_text(json.dumps({"version": 1, "workers": workers}))


def test_default_path_next_to_state_db(monkeypatch, tmp_path):
    monkeypatch.delenv("ALICE_WORKERS_FILE", raising=False)
    monkeypatch.setenv("ALICE_STATE_DB_PATH", "/srv/state/alice-state.db")
    assert str(bg_workers.default_path()) == "/srv/state/workers.json"
    monkeypatch.delenv("ALICE_STATE_DB_PATH")
    monkeypatch.setenv("ALICE_MIND", str(tmp_path))
    assert bg_workers.default_path() == tmp_path / "inner/state/workers.json"
    monkeypatch.setenv("ALICE_WORKERS_FILE", "/x/w.json")
    assert str(bg_workers.default_path()) == "/x/w.json"


def test_missing_or_corrupt_file_is_empty(tmp_path):
    assert bg_workers.read(tmp_path / "nope.json") == []
    (tmp_path / "bad.json").write_text("{")
    assert bg_workers.read(tmp_path / "bad.json") == []


def test_running_and_finished_today_split(tmp_path):
    now = datetime(2026, 12, 21, 13, 0).astimezone().timestamp()
    yesterday = now - 86400
    p = tmp_path / "workers.json"
    _write(p, [
        {"handle": "bg-r2", "description": "second", "status": "running", "started_at": now - 60, "steers": 1},
        {"handle": "bg-r1", "description": "", "status": "running", "started_at": now - 600},
        {"handle": "bg-d", "description": "shipped", "status": "finished", "outcome": "done",
         "started_at": now - 900, "finished_at": now - 300,
         "pr_urls": ["https://github.com/jcronq/modern-mud/pull/12", "ftp://nope"], "commit_sha": "abc1234"},
        {"handle": "bg-y", "description": "yesterday", "status": "finished", "finished_at": yesterday},
        {"description": "no handle", "status": "running"},
    ])
    rows = bg_workers.read(p)
    run = bg_workers.running(rows)
    assert [r["handle"] for r in run] == ["bg-r1", "bg-r2"]
    assert run[0]["title"] == "Background task" and run[1]["steers"] == 1
    assert "age_seconds" not in run[0]  # tick-stable payload
    done = bg_workers.finished_today(rows, today=datetime.fromtimestamp(now).astimezone().date())
    assert [d["handle"] for d in done] == ["bg-d"]
    assert done[0]["duration_seconds"] == 600
    assert done[0]["prs"] == [{"url": "https://github.com/jcronq/modern-mud/pull/12",
                               "label": "modern-mud#12", "repo": "jcronq/modern-mud"}]
