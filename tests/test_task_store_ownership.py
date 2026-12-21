"""Root-writer ownership for the shared task store.

The ``alice-status`` container runs as root but shares
``inner/tasks/`` (and ``inner/status/asks.jsonl``) with the uid-1000
``alice`` container. Every file or dir a root writer creates or
replaces must end up owned by the tasks dir's owner with its mode
unchanged — otherwise a single console "Done" click leaves a root-owned
0600 ``index.jsonl`` that locks speaking/forge out.

Tests fake root with a monkeypatched ``os.geteuid`` and a fake
ownership overlay (``os.chown`` records, ``os.stat``/``os.lstat``
report the recorded owner) so they run unprivileged.
"""

from __future__ import annotations

import os
import pathlib
import stat as stat_mod

import pytest

from alice_forge import task_store as ts_mod
from alice_forge.task_store import TaskStore

OWNER = (4242, 4343)  # the "uid 1000" dir owner; distinct from the test uid


class FakeOwnership:
    """Overlay of (uid, gid) on top of the real filesystem."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.owners: dict[str, tuple[int, int]] = {}
        self.chowns: list[str] = []
        real_stat, real_lstat = os.stat, os.lstat

        def _overlay(real):
            def _fn(path, *a, **kw):
                st = real(path, *a, **kw)
                key = os.path.abspath(os.fspath(path))
                if key in self.owners:
                    vals = list(st)
                    vals[stat_mod.ST_UID], vals[stat_mod.ST_GID] = self.owners[key]
                    return os.stat_result(vals)
                return st
            return _fn

        def _chown(path, uid, gid, *a, **kw):
            key = os.path.abspath(os.fspath(path))
            self.chowns.append(key)
            self.owners[key] = (uid, gid)

        real_rename = os.rename

        def _rename(src, dst, *a, **kw):
            # Ownership travels with the inode, so a fake owner on the
            # tmp file moves to the destination (and a stale one on the
            # replaced file is dropped).
            real_rename(src, dst, *a, **kw)
            s, d = os.path.abspath(os.fspath(src)), os.path.abspath(os.fspath(dst))
            self.owners.pop(d, None)
            if s in self.owners:
                self.owners[d] = self.owners.pop(s)

        monkeypatch.setattr(ts_mod.os, "rename", _rename)
        monkeypatch.setattr(ts_mod.os, "stat", _overlay(real_stat))
        monkeypatch.setattr(ts_mod.os, "lstat", _overlay(real_lstat))
        monkeypatch.setattr(ts_mod.os, "chown", _chown)
        monkeypatch.setattr(ts_mod.os, "geteuid", lambda: 0)

    def owner(self, path: pathlib.Path) -> tuple[int, int]:
        st = os.stat(path)
        return (st.st_uid, st.st_gid)

    def set_owner(self, path: pathlib.Path, owner: tuple[int, int]) -> None:
        self.owners[os.path.abspath(path)] = owner


def _all_paths(root: pathlib.Path) -> list[pathlib.Path]:
    return [root, *sorted(root.rglob("*"))]


@pytest.fixture
def seeded(tmp_path: pathlib.Path) -> tuple[pathlib.Path, str]:
    """A tasks dir with one open woy task written as the normal user."""
    root = tmp_path / "tasks"
    rec = TaskStore(root).create(
        title="Pull the dead drive", kind="woy", verb="Pull", target="dead drive",
        context="",
    )
    return root, rec.id


def _own_everything(fake: FakeOwnership, root: pathlib.Path) -> None:
    for p in _all_paths(root):
        fake.set_owner(p, OWNER)


@pytest.mark.parametrize("action", ["done", "rejected", "snooze"])
def test_root_task_actions_leave_no_root_owned_files(seeded, monkeypatch, action):
    root, task_id = seeded
    modes_before = {p: os.stat(p).st_mode & 0o7777 for p in _all_paths(root)}
    fake = FakeOwnership(monkeypatch)
    _own_everything(fake, root)

    store = TaskStore(root)
    if action == "snooze":
        store.snooze(task_id, until="2099-01-01T09:00:00-05:00", actor="jason")
    else:
        store.woy_close(task_id, outcome=action, actor="jason")

    assert store.load(task_id).status == ("draft" if action == "snooze" else action)
    for p in _all_paths(root):
        assert fake.owner(p) == OWNER, f"{p} left owned by {fake.owner(p)}"
    # Replaced files keep their mode (index.jsonl / task.yaml = 0600).
    for p, mode in modes_before.items():
        assert os.stat(p).st_mode & 0o7777 == mode, p
    assert not list(root.rglob("*.tmp"))


def test_root_create_chowns_new_dir_and_files(tmp_path, monkeypatch):
    root = tmp_path / "tasks"
    root.mkdir()
    fake = FakeOwnership(monkeypatch)
    fake.set_owner(root, OWNER)

    rec = TaskStore(root).create(title="x", kind="woy", verb="Do", target="y", context="")

    task_dir = root / rec.id
    for p in (root / "index.jsonl", task_dir, task_dir / "task.yaml",
              task_dir / "transitions.jsonl"):
        assert fake.owner(p) == OWNER, p


def test_root_mkdir_chowns_each_new_level(tmp_path, monkeypatch):
    base = tmp_path / "mind"
    base.mkdir()
    fake = FakeOwnership(monkeypatch)
    fake.set_owner(base, OWNER)

    root = base / "inner" / "tasks"
    TaskStore(root).create(title="x")

    assert fake.owner(base / "inner") == OWNER
    assert fake.owner(root) == OWNER
    assert fake.owner(root / "index.jsonl") == OWNER


def test_replace_preserves_non_default_mode(seeded, monkeypatch):
    root, task_id = seeded
    index = root / "index.jsonl"
    os.chmod(index, 0o640)
    TaskStore(root).snooze(task_id, until="2099-01-01T09:00:00Z")
    assert os.stat(index).st_mode & 0o7777 == 0o640


def test_non_root_never_chowns(seeded, monkeypatch):
    root, task_id = seeded
    calls: list = []
    monkeypatch.setattr(ts_mod.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(ts_mod.os, "chown", lambda *a, **k: calls.append(a))
    TaskStore(root).woy_close(task_id, outcome="done")
    assert calls == []


def test_status_site_asks_rewrite_keeps_owner_and_mode(tmp_path, monkeypatch):
    from status_site import server

    status = tmp_path / "status"
    status.mkdir()
    asks = status / "asks.jsonl"
    asks.write_text('{"id": "a1"}\n')
    os.chmod(asks, 0o644)
    chowns: list = []
    real_stat = os.stat

    def fake_stat(path, *a, **kw):
        st = real_stat(path, *a, **kw)
        if os.path.abspath(path) == str(status):
            vals = list(st)
            vals[stat_mod.ST_UID], vals[stat_mod.ST_GID] = OWNER
            return os.stat_result(vals)
        return st

    monkeypatch.setattr(server.os, "geteuid", lambda: 0)
    monkeypatch.setattr(server.os, "stat", fake_stat)
    monkeypatch.setattr(server.os, "chown", lambda p, u, g: chowns.append((str(p), u, g)))

    server._write_asks_atomic(asks, [{"id": "a1", "status": "resolved"}])

    assert chowns == [(str(asks) + ".tmp", *OWNER)]
    assert real_stat(asks).st_mode & 0o7777 == 0o644
    assert '"resolved"' in asks.read_text()
