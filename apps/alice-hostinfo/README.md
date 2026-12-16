# alice-hostinfo

Tiny FastAPI service that exposes the local host's GPU + RAM + load as
JSON. Called server-to-server from alice-console so the Inference tab's
GPU/VRAM/GTT pills reflect the host that runs each llama-server, not the
host that happens to run alice-console.

Endpoints (all GET, no auth — assume LAN/WG only):

- `/api/v1/gpu` — AMD (sysfs) then NVIDIA (nvidia-smi) then empty record.
  Shape: `{device, name, vram_bytes_used, vram_bytes_total, vram_used_pct,
  gtt_bytes_used, gtt_bytes_total, gtt_used_pct, busy_pct, temp_c, power_w}`.
- `/api/v1/host` — `{hostname, load_avg_{1m,5m,15m}, ram_bytes_*, swap_bytes_*}`.
- `/api/v1/snapshot` — one-shot `{"gpu": ..., "host": ...}`.
- `/healthz` — `{ok: true, service, version}`.

## Install (systemd --user on the host — NOT inside the alice container)

```bash
cd ~/dev/alice/runtime/apps/alice-hostinfo
python3 -m venv venv
./venv/bin/pip install -U pip
./venv/bin/pip install fastapi uvicorn[standard]
cp systemd/alice-hostinfo.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now alice-hostinfo
curl -s http://127.0.0.1:9621/api/v1/gpu | head
```

The service binds `0.0.0.0:9621` so WG/LAN peers can reach it (alice-console
on Bazzite queries `http://10.20.30.177:9621/api/v1/gpu` to show aimax's
Radeon stats on its Inference tab).

## Why on the host, not in the alice container

The AMD probe reads `/sys/class/drm/card*/device/` and the NVIDIA probe
shells `nvidia-smi` — both need direct access to host devices. Running
on the host (systemd --user) is simpler than threading /sys + GPU
devices into the alice container, and keeps the alice container's
dependency surface small.

## LiteLLM request metadata

`/api/v1/litellm/recent?limit=N` (N ≤ 200) returns the last N rows of
`LiteLLM_SpendLogs` via `docker exec alice-litellm-db psql`, restricted to
an explicit metadata column list (`request_id`, start/end/first-token
times, `model`, `model_group`, `api_base`, `requester_ip_address`,
`prompt_tokens`, `completion_tokens`, `status`). Message / response /
request-body / metadata-jsonb columns are never selected — that's a hard
privacy rule. The service user needs `docker` access. Rows only appear
once a request completes (LiteLLM writes spend logs on completion).
