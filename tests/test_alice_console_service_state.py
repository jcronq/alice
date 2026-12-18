"""alice-console Inference tab — service-state badge for local vs remote llama-servers.

A llama-server on another host (``host`` set to a non-loopback address) has no
unit in this host's systemd, so ``systemctl show`` can't see it. Its badge must
come from the /slots probe instead of reading "unknown".
"""

from __future__ import annotations

import importlib
import sys
import time
from pathlib import Path

import pytest

_CONSOLE_DIR = Path(__file__).resolve().parents[1] / "apps" / "alice-console"
sys.path.insert(0, str(_CONSOLE_DIR))
try:
    main = importlib.import_module("backend.main")
except ImportError as e:
    pytest.skip(f"alice-console deps missing: {e}", allow_module_level=True)

REMOTE = {"name": "swift", "host": "10.20.30.177", "port": 8033, "service": "llama-server.service"}
LOCAL = {"name": "swift", "port": 8033, "service": "llama-server.service"}


@pytest.fixture
def systemctl_calls(monkeypatch):
    calls: list[str] = []

    def fake(svc):
        calls.append(svc)
        return {"status": "unknown", "uptime_s": None}  # unit not on this host

    monkeypatch.setattr(main, "_systemctl_status", fake)
    monkeypatch.setattr(main, "_INFERENCE_SLOTS_SNAPSHOT", {})
    monkeypatch.setattr(main, "_SLOT_TASKS_ACTIVE", {})
    return calls


def _probe(unreachable):
    main._INFERENCE_SLOTS_SNAPSHOT["swift"] = {"ts": time.time(), "unreachable": unreachable, "slots": []}


def test_remote_server_reachable_reads_active(systemctl_calls):
    _probe(None)
    snap = main._server_snapshot(REMOTE, {"total_slots": 1})
    assert snap["service_status"] == "active"
    assert snap["uptime_s"] is None
    assert systemctl_calls == []  # never asks local systemd about a remote unit


def test_remote_server_unreachable_reads_unreachable(systemctl_calls):
    _probe("ConnectError: refused")
    snap = main._server_snapshot(REMOTE, {"total_slots": 1})
    assert snap["service_status"] == "unreachable"


def test_remote_server_not_yet_probed_reads_unknown(systemctl_calls):
    snap = main._server_snapshot(REMOTE, {"total_slots": 1})
    assert snap["service_status"] == "unknown"


@pytest.mark.parametrize("host", [None, "127.0.0.1", "localhost", "::1"])
def test_local_server_still_uses_systemctl(systemctl_calls, host):
    srv = dict(LOCAL, **({"host": host} if host else {}))
    _probe(None)
    main._server_snapshot(srv, {"total_slots": 1})
    assert systemctl_calls == ["llama-server.service"]
