"""alice-console Services tab — containers with and without s6.

Bazzite's ``experimental-alice`` runs ``python -m alice_speaking`` as PID 1
with no s6-overlay (no /run/service). The Services tab must read speaking's
state from the process table there instead of reporting every service as
MISSING, and must refuse s6 actions. Production (s6) is unchanged.

The container-exec layer (``_docker_exec``) is faked for both modes.
"""

from __future__ import annotations

import asyncio
import importlib
import subprocess
import sys
from pathlib import Path

import pytest

_CONSOLE_DIR = Path(__file__).resolve().parents[1] / "apps" / "alice-console"
sys.path.insert(0, str(_CONSOLE_DIR))
try:
    main = importlib.import_module("backend.main")
    from fastapi import HTTPException
except ImportError as e:
    pytest.skip(f"alice-console deps missing: {e}", allow_module_level=True)


def _cp(args, rc=0, out="", err=""):
    return subprocess.CompletedProcess(list(args), rc, out, err)


PS_SPEAKING = (
    "      1    7269 /opt/alice-venv/bin/python -m alice_speaking\n"
    "    159       0 sh -c probe\n"
    "    162       0 ps -eo pid=,etimes=,args=\n"
)
PS_NO_SPEAKING = (
    "      1    7269 /usr/bin/sleep infinity\n"
    "     40      12 python -m alice_speaking_helper\n"
)


@pytest.fixture
def fake_exec(monkeypatch):
    """Install a fake container-exec; returns (calls, configure)."""
    calls: list[tuple[str, ...]] = []
    mode = {"kind": "s6", "ps": PS_SPEAKING}

    def fake(*args, timeout=10, check=False):
        calls.append(args)
        kind = mode["kind"]
        if kind == "exec-fails":  # container down / runtime error
            return _cp(args, 125, "", "Error: no such container")
        if args[0] == "sh":  # supervisor probe
            if kind == "s6":
                return _cp(args, 0, "s6\n")
            return _cp(args, 0, "no-s6\n" + mode["ps"])
        if args[0] == "/command/s6-svstat":
            if kind != "s6":
                return _cp(args, 127, "", "exec: /command/s6-svstat: not found")
            name = args[1].rsplit("/", 1)[-1]
            if name == "alice-speaking":
                return _cp(args, 0, "up (pid 84889 pgid 84889) 34412 seconds\n")
            if name == "alice-embedder":
                return _cp(args, 1, "", "s6-svstat: fatal: unable to read status")
            return _cp(args, 0, "down 0 seconds, ready 42 seconds\n")
        if args[0] == "/command/s6-svc":
            return _cp(args, 0 if kind == "s6" else 127)
        raise AssertionError(f"unexpected exec: {args}")

    monkeypatch.setattr(main, "_docker_exec", fake)

    def configure(kind, ps=PS_SPEAKING):
        mode["kind"] = kind
        mode["ps"] = ps

    return calls, configure


def _list():
    return asyncio.run(main.services_list(_s={}))


def _by_name(data):
    return {s["name"]: s for s in data["services"]}


# ---------- s6 (production) — unchanged ----------


def test_s6_container_reads_svstat(fake_exec):
    _, configure = fake_exec
    configure("s6")
    data = _list()
    assert data["supervisor"] == "s6"
    svc = _by_name(data)
    assert [s["name"] for s in data["services"]] == main.SERVICE_NAMES
    assert svc["alice-speaking"]["state"] == "up"
    assert svc["alice-speaking"]["pid"] == 84889
    assert svc["alice-speaking"]["seconds"] == 34412
    assert svc["alice-thinker"]["state"] == "down"
    assert svc["alice-embedder"]["state"] == "missing"


def test_s6_container_actions_still_call_s6_svc(fake_exec):
    calls, configure = fake_exec
    configure("s6")
    r = asyncio.run(main.services_action("alice-thinker", "restart", _s={}))
    assert r["ok"] is True
    assert ("/command/s6-svc", "-t", "/run/service/alice-thinker") in calls


def test_exec_failure_keeps_old_missing_behavior(fake_exec):
    # Container down: probe output is neither marker → treat as s6 (old path),
    # every row reads missing exactly as before.
    _, configure = fake_exec
    configure("exec-fails")
    data = _list()
    assert data["supervisor"] == "s6"
    assert {s["state"] for s in data["services"]} == {"missing"}


# ---------- no s6 (Bazzite experimental-alice) ----------


def test_no_s6_speaking_up_from_process_table(fake_exec):
    calls, configure = fake_exec
    configure("no-s6")
    data = _list()
    assert data["supervisor"] == "none"
    svc = _by_name(data)
    sp = svc["alice-speaking"]
    assert sp["state"] == "up"
    assert sp["pid"] == 1
    assert sp["seconds"] == 7269
    assert all(c[0] != "/command/s6-svstat" for c in calls)  # no doomed svstat calls


def test_no_s6_other_services_not_used(fake_exec):
    _, configure = fake_exec
    configure("no-s6")
    svc = _by_name(_list())
    others = [s for n, s in svc.items() if n != "alice-speaking"]
    assert others and all(s["state"] == "unused" for s in others)
    assert all(s["pid"] is None and s["seconds"] is None for s in others)
    assert "missing" not in {s["state"] for s in svc.values()}


def test_no_s6_speaking_down_when_process_absent(fake_exec):
    _, configure = fake_exec
    configure("no-s6", ps=PS_NO_SPEAKING)  # near-miss module name must not match
    sp = _by_name(_list())["alice-speaking"]
    assert sp["state"] == "down"
    assert sp["pid"] is None


def test_no_s6_actions_refused_without_exec(fake_exec):
    calls, configure = fake_exec
    configure("no-s6")
    with pytest.raises(HTTPException) as ei:
        asyncio.run(main.services_action("alice-speaking", "start", _s={}))
    assert ei.value.status_code == 409
    assert all(c[0] != "/command/s6-svc" for c in calls)
