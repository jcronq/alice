"""alice-hostinfo — tiny GPU/host JSON service.

One file. Endpoints:
  GET /api/v1/gpu    — AMD (sysfs) then NVIDIA (nvidia-smi), fallback none.
  GET /api/v1/host   — hostname, load avg, RAM used/total from /proc.
  GET /api/v1/llama/progress — llama-server prompt-processing progress +
      estimated prompt total, parsed from journal metadata lines.
  GET /api/v1/litellm/recent — last N LiteLLM spend-log rows, METADATA
      COLUMNS ONLY (ids, times, model, client IP, token counts). Used by
      the console's Inference tab to attribute slots to clients.

Binds 0.0.0.0, no auth. LAN/WG only. Called server-to-server from
alice-console (so the Inference tab pills reflect the GPU of whatever
host runs each llama-server, not the host that runs alice-console).

The AMD + NVIDIA probes are ports of the matching functions in
apps/alice-console/backend/main.py (`_gpu_snapshot_amd`,
`_gpu_snapshot_nvidia`); keep them in sync if the console-side probe
grows new fields.
"""

from __future__ import annotations

import asyncio
import glob
import json
import os
import socket
import subprocess
from typing import Any

from contextlib import asynccontextmanager

from fastapi import FastAPI

from llama_progress import LlamaProgress

APP_NAME = "alice-hostinfo"
APP_VERSION = "0.2.0"

# llama-server journal followers (see llama_progress.py). Started in the
# app lifespan so importing main (tests) doesn't spawn journalctl.
# Disable with ALICE_HOSTINFO_LLAMA_FOLLOW=0.
LLAMA_PROGRESS = LlamaProgress()


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    stop = None
    if os.environ.get("ALICE_HOSTINFO_LLAMA_FOLLOW", "1") != "0":
        stop = LLAMA_PROGRESS.start()
    yield
    if stop is not None:
        stop.set()


app = FastAPI(title=APP_NAME, version=APP_VERSION, docs_url=None, redoc_url=None,
              lifespan=_lifespan)


# ─── sysfs helpers ───


def _sysfs_read_int(path: str) -> int | None:
    try:
        with open(path) as f:
            return int(f.read().strip())
    except Exception:
        return None


def _sysfs_read_str(path: str) -> str | None:
    try:
        with open(path) as f:
            return f.read().strip()
    except Exception:
        return None


# ─── AMD probe (sysfs) ───


_AMD_PRETTY_NAMES: dict[str, str] = {
    # device_id (lowercase hex, 0x-prefixed) → marketing name. Non-exhaustive;
    # add rows as new GPUs show up. Falls back to "AMD Radeon (<id>)".
    "0x1586": "Radeon 8060S (gfx1151, Strix Halo iGPU)",  # aimax1
    "0x15bf": "Radeon 8060S (gfx1151)",
    "0x15c8": "Radeon 8060S (gfx1151)",
    "0x7480": "Radeon RX 7900 XTX",
    "0x744c": "Radeon RX 7900 XT",
    "0x73bf": "Radeon RX 6900 XT",
}


def _amd_pretty_name(base: str) -> str:
    device_id = _sysfs_read_str(f"{base}/device")
    if device_id:
        name = _AMD_PRETTY_NAMES.get(device_id.lower())
        if name:
            return name
        return f"AMD Radeon ({device_id})"
    return "AMD Radeon"


def _gpu_snapshot_amd() -> dict[str, Any] | None:
    """AMD-side read from /sys/class/drm/card*/device/. Returns None if absent."""
    cards = sorted(glob.glob("/sys/class/drm/card[0-9]*/device"))
    for base in cards:
        vram_total = _sysfs_read_int(f"{base}/mem_info_vram_total")
        if vram_total is None:
            continue
        vram_used = _sysfs_read_int(f"{base}/mem_info_vram_used") or 0
        gtt_total = _sysfs_read_int(f"{base}/mem_info_gtt_total") or 0
        gtt_used = _sysfs_read_int(f"{base}/mem_info_gtt_used") or 0
        busy = _sysfs_read_int(f"{base}/gpu_busy_percent")
        temp = _read_hwmon_temp(base)
        power = _read_hwmon_power(base)
        return {
            "device": "radeon",
            "name": _amd_pretty_name(base),
            "vram_bytes_used": vram_used,
            "vram_bytes_total": vram_total,
            "vram_used_pct": round(100.0 * vram_used / vram_total, 2) if vram_total else 0.0,
            "gtt_bytes_used": gtt_used,
            "gtt_bytes_total": gtt_total,
            "gtt_used_pct": round(100.0 * gtt_used / gtt_total, 2) if gtt_total else 0.0,
            "busy_pct": busy,
            "temp_c": temp,
            "power_w": power,
        }
    return None


def _read_hwmon_temp(base: str) -> float | None:
    """Best-effort GPU junction/edge temp via hwmon. None on failure."""
    for hw in sorted(glob.glob(f"{base}/hwmon/hwmon*")):
        # Prefer temp1_input (edge) — matches `sensors` / most tools.
        raw = _sysfs_read_int(f"{hw}/temp1_input")
        if raw is not None:
            return round(raw / 1000.0, 1)
    return None


def _read_hwmon_power(base: str) -> float | None:
    """Best-effort GPU power draw (W). None on failure."""
    for hw in sorted(glob.glob(f"{base}/hwmon/hwmon*")):
        raw = _sysfs_read_int(f"{hw}/power1_average")
        if raw is not None:
            # power1_average is in microwatts
            return round(raw / 1_000_000.0, 1)
    return None


# ─── NVIDIA probe (nvidia-smi) ───


def _gpu_snapshot_nvidia() -> dict[str, Any] | None:
    """NVIDIA fallback via nvidia-smi. Returns None if nvidia-smi is missing
    or returns a non-zero status. One shelled subprocess, 1.5s timeout."""
    try:
        r = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=name,memory.used,memory.total,utilization.gpu,temperature.gpu,power.draw",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=1.5,
        )
        if r.returncode != 0 or not r.stdout.strip():
            return None
        line = r.stdout.strip().splitlines()[0]
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 4:
            return None
        name = parts[0] or "NVIDIA GPU"
        vram_used_mib = int(float(parts[1]))
        vram_total_mib = int(float(parts[2]))
        busy = int(float(parts[3]))
        temp: float | None = None
        power: float | None = None
        if len(parts) >= 5 and parts[4] and parts[4] != "[N/A]":
            try:
                temp = float(parts[4])
            except ValueError:
                temp = None
        if len(parts) >= 6 and parts[5] and parts[5] != "[N/A]":
            try:
                power = float(parts[5])
            except ValueError:
                power = None
        vram_used_b = vram_used_mib * 1024 * 1024
        vram_total_b = vram_total_mib * 1024 * 1024
        return {
            "device": "nvidia",
            "name": name,
            "vram_bytes_used": vram_used_b,
            "vram_bytes_total": vram_total_b,
            "vram_used_pct": round(100.0 * vram_used_b / vram_total_b, 2) if vram_total_b else 0.0,
            # NVIDIA doesn't expose a GTT equivalent via nvidia-smi — leave
            # the fields present (0) so the frontend layout stays consistent.
            "gtt_bytes_used": 0,
            "gtt_bytes_total": 0,
            "gtt_used_pct": 0.0,
            "busy_pct": busy,
            "temp_c": temp,
            "power_w": power,
        }
    except Exception:
        return None


def _gpu_snapshot() -> dict[str, Any]:
    """AMD first, NVIDIA fallback, empty record otherwise."""
    amd = _gpu_snapshot_amd()
    if amd is not None:
        return amd
    nv = _gpu_snapshot_nvidia()
    if nv is not None:
        return nv
    return {
        "device": "none",
        "name": None,
        "vram_bytes_used": 0,
        "vram_bytes_total": 0,
        "vram_used_pct": 0.0,
        "gtt_bytes_used": 0,
        "gtt_bytes_total": 0,
        "gtt_used_pct": 0.0,
        "busy_pct": None,
        "temp_c": None,
        "power_w": None,
    }


# ─── host probe ───


def _host_snapshot() -> dict[str, Any]:
    out: dict[str, Any] = {
        "hostname": socket.gethostname(),
        "load_avg_1m": None,
        "load_avg_5m": None,
        "load_avg_15m": None,
        "ram_bytes_used": 0,
        "ram_bytes_total": 0,
        "ram_bytes_available": 0,
        "swap_bytes_used": 0,
        "swap_bytes_total": 0,
    }
    # /proc/meminfo (kB values)
    try:
        info: dict[str, int] = {}
        with open("/proc/meminfo") as f:
            for line in f:
                k, _, rest = line.partition(":")
                parts = rest.strip().split()
                if parts:
                    try:
                        info[k.strip()] = int(parts[0])
                    except ValueError:
                        pass
        total_kb = info.get("MemTotal", 0)
        avail_kb = info.get("MemAvailable", 0)
        swap_total_kb = info.get("SwapTotal", 0)
        swap_free_kb = info.get("SwapFree", 0)
        out["ram_bytes_total"] = total_kb * 1024
        out["ram_bytes_available"] = avail_kb * 1024
        out["ram_bytes_used"] = max(0, (total_kb - avail_kb) * 1024)
        out["swap_bytes_total"] = swap_total_kb * 1024
        out["swap_bytes_used"] = max(0, (swap_total_kb - swap_free_kb) * 1024)
    except Exception:
        pass
    # /proc/loadavg
    try:
        with open("/proc/loadavg") as f:
            parts = f.read().split()
        if len(parts) >= 3:
            out["load_avg_1m"] = float(parts[0])
            out["load_avg_5m"] = float(parts[1])
            out["load_avg_15m"] = float(parts[2])
    except Exception:
        pass
    return out


# ─── routes ───


@app.get("/api/v1/gpu")
async def gpu_endpoint() -> dict[str, Any]:
    return _gpu_snapshot()


@app.get("/api/v1/host")
async def host_endpoint() -> dict[str, Any]:
    return _host_snapshot()


@app.get("/api/v1/snapshot")
async def snapshot_endpoint() -> dict[str, Any]:
    """One-shot combined response — saves a round trip when the caller
    wants both. Shape is `{"gpu": {...}, "host": {...}}`."""
    return {"gpu": _gpu_snapshot(), "host": _host_snapshot()}


# ─── LiteLLM spend-log metadata (for alice-console request attribution) ───
#
# PRIVACY INVARIANT (hard, from Jason): metadata ONLY. The SQL below is a
# fixed string that SELECTs an explicit column allowlist — never `*`, never
# messages / response / proxy_server_request / metadata (jsonb that can
# carry request-derived strings). No caller input reaches the SQL except
# the integer LIMIT, which is clamped. Do not add content columns here.

LITELLM_DB_CONTAINER = os.environ.get(
    "ALICE_HOSTINFO_LITELLM_DB_CONTAINER", "alice-litellm-db"
)
LITELLM_DOCKER = os.environ.get("ALICE_HOSTINFO_DOCKER", "docker")
LITELLM_QUERY_TIMEOUT_S = 5.0

SPENDLOG_COLUMNS: tuple[str, ...] = (
    "request_id",
    "startTime",
    "endTime",
    "completionStartTime",
    "model",
    "model_group",
    "api_base",
    "requester_ip_address",
    "prompt_tokens",
    "completion_tokens",
    "status",
    "user_agent",
)

# user_agent is derived in SQL from LiteLLM's auto "User-Agent: <ua>"
# request tag, so only the UA string leaves Postgres (caller attribution:
# Bazzite runs Hermes (OpenAI/Python) and Bazzite Alice (OpenAI/JS) from
# one IP). Never message content.
_SPENDLOG_UA_SQL = (
    "(SELECT substr(max(x), 13) FROM jsonb_array_elements_text("
    "CASE WHEN jsonb_typeof(\"request_tags\"::jsonb) = 'array' "
    "THEN \"request_tags\"::jsonb ELSE '[]'::jsonb END) x "
    "WHERE x LIKE 'User-Agent: %/%') AS \"user_agent\""
)

_LITELLM_DB_ENV: dict[str, str] = {}


def _spendlog_sql(limit: int) -> str:
    limit = max(1, min(200, int(limit)))
    cols = ", ".join(
        _SPENDLOG_UA_SQL if c == "user_agent" else f'"{c}"' for c in SPENDLOG_COLUMNS
    )
    return (
        "SELECT coalesce(json_agg(t), '[]'::json) FROM ("
        f'SELECT {cols} FROM "LiteLLM_SpendLogs" '
        f'ORDER BY "startTime" DESC LIMIT {limit}'
        ") t"
    )


def _litellm_db_env() -> dict[str, str]:
    """POSTGRES_USER / POSTGRES_DB read from the db container's own env."""
    if not _LITELLM_DB_ENV:
        out = subprocess.run(
            [LITELLM_DOCKER, "exec", LITELLM_DB_CONTAINER,
             "printenv", "POSTGRES_USER", "POSTGRES_DB"],
            capture_output=True, text=True, timeout=LITELLM_QUERY_TIMEOUT_S,
            check=True,
        ).stdout.split()
        if len(out) != 2:
            raise RuntimeError("POSTGRES_USER/POSTGRES_DB not set in db container")
        _LITELLM_DB_ENV.update({"user": out[0], "db": out[1]})
    return _LITELLM_DB_ENV


def _spendlog_recent(limit: int) -> list[dict[str, Any]]:
    env = _litellm_db_env()
    proc = subprocess.run(
        [LITELLM_DOCKER, "exec", LITELLM_DB_CONTAINER,
         "psql", "-U", env["user"], "-d", env["db"], "-At", "-c",
         _spendlog_sql(limit)],
        capture_output=True, text=True, timeout=LITELLM_QUERY_TIMEOUT_S,
        check=True,
    )
    rows = json.loads(proc.stdout.strip() or "[]")
    allowed = set(SPENDLOG_COLUMNS)
    # Belt-and-braces: re-filter keys even though the SQL is fixed.
    return [{k: v for k, v in r.items() if k in allowed} for r in rows]


@app.get("/api/v1/litellm/recent")
async def litellm_recent(limit: int = 30) -> dict[str, Any]:
    """Last N LiteLLM spend-log rows — metadata columns only (see
    SPENDLOG_COLUMNS). Times are naive UTC strings from Postgres."""
    try:
        rows = await asyncio.to_thread(_spendlog_recent, limit)
        return {"ok": True, "tz": "UTC", "columns": list(SPENDLOG_COLUMNS), "rows": rows}
    except Exception as e:
        # Type name only — never echo psql stderr.
        return {"ok": False, "error": type(e).__name__, "rows": []}


# ─── llama-server prompt-processing progress (journal metadata) ───
#
# Numbers parsed by strict regexes from `journalctl -u <unit> -f`; no
# line text is stored. See llama_progress.py.


@app.get("/api/v1/llama/progress")
async def llama_progress() -> dict[str, Any]:
    """Per-(port, slot, task) prompt-processing progress with an estimated
    prompt total + ETA. Numbers only. `est_approx` = still converging."""
    return LLAMA_PROGRESS.snapshot()


@app.get("/api/v1/llama/cache")
async def llama_cache() -> dict[str, Any]:
    """Per-port KV slot occupancy (journal), RAM prompt-cache events, and
    the last ~40 tasks' cached-vs-reprocessed split. Numbers only; see
    llama_cache.py for exact-vs-heuristic."""
    return LLAMA_PROGRESS.cache_snapshot()


@app.get("/healthz")
async def healthz() -> dict[str, Any]:
    return {"ok": True, "service": APP_NAME, "version": APP_VERSION}


# ─── entrypoint for `python -m alice_hostinfo` / uvicorn-less dev ───


if __name__ == "__main__":  # pragma: no cover
    import uvicorn

    port = int(os.environ.get("ALICE_HOSTINFO_PORT", "9621"))
    uvicorn.run(app, host="0.0.0.0", port=port, log_level="info")
