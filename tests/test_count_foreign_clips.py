"""scripts/count_foreign_clips.py: whose recordings are in the owner's folder, by their ids. All made up."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "apps/alice-console/scripts/count_foreign_clips.py"
spec = importlib.util.spec_from_file_location("count_foreign_clips", SCRIPT)
counting = importlib.util.module_from_spec(spec)
spec.loader.exec_module(counting)

WORDS = "nobody may read this"


def _id(n: int, day: str = "20261201") -> str:
    return f"{day}T12000{n}-0000000{n}"


def test_it_counts_and_changes_nothing(tmp_path, monkeypatch, capsys):
    clips, status = tmp_path / "clips", tmp_path / "status"
    status.mkdir()
    for n in range(6):
        d = clips / "2026-12-01"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{_id(n)}.wav").write_text("not a sound: whoever opens it fails")
        (d / f"{_id(n)}.json").write_text(json.dumps({"text": WORDS}))

    def log(name: str, *ids: str) -> None:
        (status / name).write_text("".join(json.dumps({"text": f'{WORDS} "voice_clip": "{_id(5)}"', "voice_clip": i}) + "\n" for i in ids))

    log(".chat.jsonl", _id(0))
    log(".chat-sam.jsonl", _id(1), _id(2), _id(9))       # the last one has been deleted
    log(".chat-kim.jsonl", _id(3))
    log(".chat-trace.jsonl", _id(4))                     # nobody's chat
    (tmp_path / "clusters.json").write_text(json.dumps({"clusters": {"c1": {"best_clip": _id(2)}, "c2": {"best_clip": _id(0)}}}))
    before = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in tmp_path.rglob("*") if p.is_file()}

    opened, was = [], Path.open
    monkeypatch.setattr(Path, "open", lambda self, *a, **k: opened.append(self) or was(self, *a, **k))
    monkeypatch.setattr(sys, "argv", ["x", "--clips", str(clips), "--status", str(status), "--clusters", str(tmp_path / "clusters.json")])
    counting.main()
    out = capsys.readouterr().out
    assert json.loads(out) == {
        "recordings": 6, "owner": 1, "not_known": 2, "samples_of_others": 1,
        "others": {"kim": {"count": 1, "first": "20261201", "last": "20261201"},
                   "sam": {"count": 2, "first": "20261201", "last": "20261201"}}}
    assert WORDS not in out and not [p for p in opened if clips in p.parents]
    monkeypatch.undo()
    assert {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in tmp_path.rglob("*") if p.is_file()} == before
