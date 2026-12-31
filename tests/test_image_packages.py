"""What the image's build takes from PyPI. It takes the newest version each time, so what works
today can fail in the next build, on somebody else's computer."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

from packaging.requirements import Requirement

REPO = Path(__file__).resolve().parents[1]


def _of_the_image() -> dict[str, Requirement]:
    """The packages of Alice's own Python, /opt/alice-venv."""
    text = (REPO / "sandbox/Dockerfile").read_text()
    [block] = re.findall(r"/opt/alice-venv/bin/pip install --no-cache-dir \\\n((?:\s+'[^']+' ?\\?\n)+)", text)
    return {r.name: r for r in map(Requirement, re.findall(r"'([^']+)'", block))}


def test_mcp_stays_below_2() -> None:
    """mcp 2 has no ``request_handlers``: every turn on pi (ChatGPT, own models) failed in kernels/tool_bridge.py.
    Lift the limit in both places only together with the bridge."""
    ours = tomllib.loads((REPO / "pyproject.toml").read_text())["project"]["dependencies"]
    [here] = [r for r in map(Requirement, ours) if r.name == "mcp"]
    image = _of_the_image()["mcp"]
    [tested] = [p["version"] for p in tomllib.loads((REPO / "uv.lock").read_text())["package"] if p["name"] == "mcp"]
    assert "2.0.0" not in image.specifier and "2.4.1" not in image.specifier
    assert image.specifier == here.specifier and tested in image.specifier
