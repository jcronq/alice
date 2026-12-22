"""status_site.server.drop_root_privileges — a root-started server must
become the status dir's owner so its rewrites (e.g. ``.chat.jsonl`` via
tmp + os.replace) don't leave root-owned files the uid-1000
``status-chat`` writer can't append to."""
from __future__ import annotations

import os
from types import SimpleNamespace

from status_site import server


def _fake_os(monkeypatch, euid: int, uid: int, gid: int):
    calls: list = []
    monkeypatch.setattr(server.os, "geteuid", lambda: euid)
    monkeypatch.setattr(server.os, "stat", lambda p: SimpleNamespace(st_uid=uid, st_gid=gid))
    monkeypatch.setattr(server.os, "setgroups", lambda g: calls.append(("setgroups", g)))
    monkeypatch.setattr(server.os, "setgid", lambda g: calls.append(("setgid", g)))
    monkeypatch.setattr(server.os, "setuid", lambda u: calls.append(("setuid", u)))
    return calls


def test_root_drops_to_status_dir_owner(monkeypatch, tmp_path):
    calls = _fake_os(monkeypatch, euid=0, uid=1000, gid=1000)
    monkeypatch.setenv("HOME", "/nonexistent-root-home")
    assert server.drop_root_privileges(tmp_path) == (1000, 1000)
    # gid before uid: once uid != 0 setgid would be refused.
    assert calls == [("setgroups", []), ("setgid", 1000), ("setuid", 1000)]
    assert os.environ["HOME"] == "/tmp"


def test_non_root_is_noop(monkeypatch, tmp_path):
    calls = _fake_os(monkeypatch, euid=1000, uid=1000, gid=1000)
    assert server.drop_root_privileges(tmp_path) is None
    assert calls == []


def test_root_owned_dir_stays_root(monkeypatch, tmp_path):
    calls = _fake_os(monkeypatch, euid=0, uid=0, gid=0)
    assert server.drop_root_privileges(tmp_path) is None
    assert calls == []

