"""She can say where the switches for thinking and memory are; her own tool doesn't use them."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from alice_speaking.tools import config_tools


@pytest.mark.parametrize("patch, done", [
    ({"memory_worker": {"enabled": False}}, False),
    ({"memory_worker": {"enabled": True, "cadence_minutes": 5}}, False),
    ({"memory_worker": None}, False),
    ({"thinking": {"enabled": True}}, False),
    ({"memory_worker": {"cadence_minutes": 60}}, True),
    ({"speaking": {"x": {"enabled": True}}}, True),
])
def test_write_config(tmp_path, patch, done) -> None:
    write = {t.name: t for t in config_tools.build(SimpleNamespace(mind_dir=tmp_path))}["write_config"]
    got = asyncio.run(write.handler({"patch": json.dumps(patch), "reason": "asked in chat"}))
    path = tmp_path / "config/alice.config.json"
    assert path.exists() is done and bool(got.get("isError")) is not done
    if not done:
        assert "Config → Background" in got["content"][0]["text"]
