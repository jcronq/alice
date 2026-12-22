"""sandbox/healthcheck.sh — the container HEALTHCHECK script.

The viewer leg must be skipped when model.yml sets ``viewer.enabled: false``
(the viewer exits 0 and nothing binds :7777; probing it pinned the container
``unhealthy`` forever). Missing file / key / bad YAML keep the probe on.
The heartbeat legs stay mandatory regardless.

Drives the real script with a fake ``curl`` on PATH that records whether it
was called and exits with a configurable code.
"""

from __future__ import annotations

import os
import pathlib
import shutil
import subprocess
import sys
import time

import pytest

REPO = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = REPO / "sandbox" / "healthcheck.sh"

pytestmark = pytest.mark.skipif(
    shutil.which("sh") is None or shutil.which("stat") is None,
    reason="needs POSIX sh + coreutils stat",
)


def _setup(tmp_path: pathlib.Path, *, model_yml: str | None, curl_rc: int) -> None:
    mind = tmp_path / "mind"
    state = tmp_path / "state"
    bin_dir = tmp_path / "bin"
    for d in (mind / "config", state, bin_dir):
        d.mkdir(parents=True, exist_ok=True)
    if model_yml is not None:
        (mind / "config" / "model.yml").write_text(model_yml)
    for name in ("speaking-alive", "thinking-alive"):
        (state / name).touch()
    curl = bin_dir / "curl"
    curl.write_text(f'#!/bin/sh\ntouch "{tmp_path / "curl-called"}"\nexit {curl_rc}\n')
    curl.chmod(0o755)


def _exec(tmp_path: pathlib.Path) -> tuple[int, bool]:
    env = {
        **os.environ,
        # fake curl first; the test interpreter (has pyyaml) as python3.
        "PATH": os.pathsep.join(
            [
                str(tmp_path / "bin"),
                str(pathlib.Path(sys.executable).parent),
                os.environ.get("PATH", ""),
            ]
        ),
        "ALICE_MIND": str(tmp_path / "mind"),
        "ALICE_STATE": str(tmp_path / "state"),
    }
    marker = tmp_path / "curl-called"
    marker.unlink(missing_ok=True)
    proc = subprocess.run(["sh", str(SCRIPT)], env=env, capture_output=True, timeout=30)
    return proc.returncode, marker.exists()


def _run(
    tmp_path: pathlib.Path, *, model_yml: str | None, curl_rc: int
) -> tuple[int, bool]:
    _setup(tmp_path, model_yml=model_yml, curl_rc=curl_rc)
    return _exec(tmp_path)


def test_viewer_disabled_skips_viewer_probe(tmp_path):
    rc, curled = _run(
        tmp_path,
        model_yml="viewer:\n  backend: subscription\n  enabled: false\n",
        curl_rc=7,
    )
    assert rc == 0
    assert not curled


@pytest.mark.parametrize(
    "model_yml",
    [
        None,  # missing file
        "speaking:\n  backend: subscription\n",  # missing viewer section
        "viewer:\n  backend: subscription\n",  # missing key
        "viewer:\n  enabled: true\n",
        "viewer:\n  enabled: 'false'\n",  # non-bool -> enabled, like the loader's fallthrough
        "viewer: [unclosed\n",  # unparseable
    ],
)
def test_viewer_probe_runs_by_default(tmp_path, model_yml):
    rc, curled = _run(tmp_path, model_yml=model_yml, curl_rc=7)
    assert curled
    assert rc == 1  # viewer down -> unhealthy


def test_viewer_enabled_and_up_is_healthy(tmp_path):
    rc, curled = _run(tmp_path, model_yml="viewer:\n  enabled: true\n", curl_rc=0)
    assert curled
    assert rc == 0


@pytest.mark.parametrize(
    "name,max_age", [("speaking-alive", 300), ("thinking-alive", 600)]
)
def test_stale_heartbeat_still_fails_with_viewer_disabled(tmp_path, name, max_age):
    _setup(tmp_path, model_yml="viewer:\n  enabled: false\n", curl_rc=0)
    old = time.time() - max_age - 60
    os.utime(tmp_path / "state" / name, (old, old))
    rc, _ = _exec(tmp_path)
    assert rc == 1


def test_missing_heartbeat_fails(tmp_path):
    _setup(tmp_path, model_yml="viewer:\n  enabled: false\n", curl_rc=0)
    (tmp_path / "state" / "thinking-alive").unlink()
    rc, _ = _exec(tmp_path)
    assert rc == 1


def test_dockerfile_uses_script():
    dockerfile = (REPO / "sandbox" / "Dockerfile").read_text()
    assert "COPY sandbox/healthcheck.sh /usr/local/bin/alice-healthcheck" in dockerfile
    assert "CMD /usr/local/bin/alice-healthcheck" in dockerfile
    assert "curl -sf http://127.0.0.1:7777/healthz" not in dockerfile
