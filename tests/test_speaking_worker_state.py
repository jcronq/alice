"""inner/state/workers.json writer (alice_speaking.internal.worker_state)."""
from __future__ import annotations

import json
import os

import pytest

from alice_speaking.internal import worker_state as ws


class Clock:
    def __init__(self, t: float = 1_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def store(tmp_path, clock):
    return ws.WorkerStateFile(tmp_path / "state" / "workers.json", now=clock)


def _rows(store):
    return {w["handle"]: w for w in json.loads(store.path.read_text())["workers"]}


def test_start_steer_finish_roundtrip(store, clock):
    store.start("bg-1", "Fix   the\nActivity tab")
    rows = _rows(store)
    assert rows["bg-1"]["status"] == "running"
    assert rows["bg-1"]["description"] == "Fix the Activity tab"
    assert rows["bg-1"]["started_at"] == clock.t and rows["bg-1"]["steers"] == 0
    store.steer("bg-1")
    store.steer("bg-1")
    assert _rows(store)["bg-1"]["steers"] == 2
    clock.t += 120
    report = ('done\n\n```json\n{"kind": "code", "commit_sha": "0123456789abcdef", '
              '"pr_url": "https://github.com/jcronq/modern-mud/pull/42"}\n```')
    store.finish("bg-1", outcome=ws.OUTCOME_DONE, result_text=report)
    w = _rows(store)["bg-1"]
    assert w["status"] == "finished" and w["outcome"] == "done"
    assert w["finished_at"] == clock.t
    assert w["pr_urls"] == ["https://github.com/jcronq/modern-mud/pull/42"]
    assert w["commit_sha"] == "0123456789abcdef"


def test_metadata_only_no_result_text(store):
    store.start("bg-1", "x")
    store.finish("bg-1", outcome="failed", result_text="SECRET body of the final message")
    assert "SECRET" not in store.path.read_text()


def test_pr_urls_fall_back_to_text_and_dedupe():
    got = ws.extract_pr_refs("see https://github.com/jcronq/alice/pull/9 and "
                             "https://github.com/jcronq/alice/pull/9 + https://github.com/jcronq/alice-tools/pull/3")
    assert got == {"pr_urls": ["https://github.com/jcronq/alice/pull/9",
                               "https://github.com/jcronq/alice-tools/pull/3"], "commit_sha": None}
    assert ws.extract_pr_refs("") == {"pr_urls": [], "commit_sha": None}
    assert ws.extract_pr_refs('```json\n{"pr_url": null, "commit_sha": "not a sha"}\n```')["commit_sha"] is None


def test_finish_without_start_still_records(store):
    store.finish("bg-x", outcome="cancelled", description="orphan", started_at=5.0)
    w = _rows(store)["bg-x"]
    assert w["outcome"] == "cancelled" and w["description"] == "orphan" and w["started_at"] == 5.0


def test_steer_unknown_handle_is_noop(store):
    store.steer("bg-missing")
    assert _rows(store) == {}


def test_prunes_finished_older_than_a_day(store, clock):
    store.start("bg-old", "old")
    store.finish("bg-old", outcome="done")
    clock.t += ws.RETAIN_FINISHED_SECONDS + 1
    store.start("bg-new", "new")
    assert set(_rows(store)) == {"bg-new"}


def test_startup_sweep_cancels_running(store):
    store.start("bg-1", "was running")
    store.start("bg-2", "also")
    store.finish("bg-2", outcome="done")
    store.mark_running_cancelled()
    rows = _rows(store)
    assert rows["bg-1"]["outcome"] == "cancelled" and rows["bg-1"]["status"] == "finished"
    assert rows["bg-2"]["outcome"] == "done"


def test_corrupt_file_is_replaced_not_fatal(store):
    store.path.parent.mkdir(parents=True)
    store.path.write_text("{not json")
    store.start("bg-1", "ok")
    assert set(_rows(store)) == {"bg-1"}


def test_write_failure_never_raises(tmp_path, monkeypatch):
    blocker = tmp_path / "file"
    blocker.write_text("")
    store = ws.WorkerStateFile(blocker / "workers.json")  # parent is a file
    store.start("bg-1", "x")
    store.steer("bg-1")
    store.finish("bg-1", outcome="done", result_text="y")
    store.mark_running_cancelled()


def test_atomic_replace_leaves_no_tmp_and_old_file_on_crash(store, monkeypatch):
    store.start("bg-1", "first")
    before = store.path.read_text()

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(ws.os, "replace", boom)
    store.start("bg-2", "second")  # swallowed
    assert store.path.read_text() == before
    assert [p.name for p in store.path.parent.iterdir()] == ["workers.json"]
