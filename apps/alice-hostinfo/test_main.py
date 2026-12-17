"""Smoke tests for alice-hostinfo.

Lightweight — doesn't assert on the live GPU readings (the test host
may be AMD, NVIDIA, or neither), just that the endpoints respond with
the right JSON shape. Keep this cheap; a flaky GPU probe shouldn't
turn into CI red.
"""
from __future__ import annotations

from fastapi.testclient import TestClient

from main import app

client = TestClient(app)


def test_gpu_endpoint_shape() -> None:
    r = client.get("/api/v1/gpu")
    assert r.status_code == 200
    data = r.json()
    for k in (
        "device",
        "vram_bytes_used",
        "vram_bytes_total",
        "gtt_bytes_used",
        "gtt_bytes_total",
        "busy_pct",
    ):
        assert k in data, f"missing key: {k}"
    assert data["device"] in ("radeon", "nvidia", "intel", "none")


def test_host_endpoint_shape() -> None:
    r = client.get("/api/v1/host")
    assert r.status_code == 200
    data = r.json()
    for k in (
        "hostname",
        "load_avg_1m",
        "ram_bytes_used",
        "ram_bytes_total",
    ):
        assert k in data, f"missing key: {k}"
    # On Linux /proc exists → these must be populated
    assert data["ram_bytes_total"] > 0
    assert data["load_avg_1m"] is not None


def test_snapshot_combines_both() -> None:
    r = client.get("/api/v1/snapshot")
    assert r.status_code == 200
    data = r.json()
    assert "gpu" in data
    assert "host" in data


def test_healthz_reports_service_name() -> None:
    r = client.get("/healthz")
    assert r.status_code == 200
    data = r.json()
    assert data["ok"] is True
    assert data["service"] == "alice-hostinfo"


def test_spendlog_sql_is_metadata_only() -> None:
    from main import _spendlog_sql

    sql = _spendlog_sql(10_000)
    assert "*" not in sql.replace("'[]'::json", "")
    for forbidden in ("messages", "response", "proxy_server_request", "metadata"):
        assert f'"{forbidden}"' not in sql
    assert sql.rstrip().endswith("LIMIT 200) t")
    # UA is derived from request_tags inside SQL; the raw tags never leave.
    assert 'AS "user_agent"' in sql
    assert '"request_tags", ' not in sql
