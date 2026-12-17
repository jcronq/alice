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
- `/api/v1/llama/progress` — llama-server prompt-processing progress +
  estimated prompt total / ETA (journal metadata; see below).
- `/api/v1/llama/cache` — KV slot occupancy, RAM prompt-cache events and
  per-task cached-vs-reprocessed tokens (journal metadata; see below).
- `/api/v1/litellm/recent` — LiteLLM spend-log metadata (see below).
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

## llama-server prompt progress

`/api/v1/llama/progress` — per `(port, slot, task)` prompt-processing
progress with an **estimated prompt total** and ETA. llama.cpp's `/slots`
only reports tokens queued so far while a prompt is being ingested; the
server's journal has `progress = 0.NN` on each `print_timing` line, which
pins the total down. `llama_progress.py` follows
`journalctl -u <unit> -f` for each unit in `ALICE_HOSTINFO_LLAMA_UNITS`
(default `8033=llama-server.service,8034=llama-server-q4base.service`)
and parses only the `select` / `launch_slot_` / `print_timing` /
`release` lines with strict anchored regexes. Every other line is dropped
unread, and no line text is stored. The service user needs journal read
access (the `adm` group). Set `ALICE_HOSTINFO_LLAMA_FOLLOW=0` to disable.

The `n_tokens` on the prompt-processing line excludes the cached prefix,
but `progress` includes it. So the total is solved jointly with the
unknown cache size from all samples (±0.005 rounding per sample). An LCP
select's `f_keep × previous slot size` is used as a cache hint when it is
consistent. Once the task is released, the exact total is the release
`n_tokens` minus the generated tokens. `est_approx` stays true until the
bounds are within 5% and progress ≥ 0.10. Backtest over 1,552 finished
tasks: firm estimates had a median error of 0.2% and a max of 2.1%. ETA
fits per-token time as linear in context position, giving a median
error of 0%, with p10/p90 at −16%/+53% (concurrent slots shift
throughput).

## llama-server KV / prompt cache

`/api/v1/llama/cache` (`llama_cache.py`) rides the same journal follower
and adds strict regexes for the cache lines this llama.cpp build prints at
INFO: RAM prompt-cache evictions (with MiB), oversize skips (which carry
the limit), failed restores, slot purges, checkpoint erasures, "no free KV
space" retries, `model loaded` (restart), and context-exceeded/cancel
errors. Per finished task the split is exact: total = release `n_tokens`
− generated + 1, reprocessed = `prompt eval … / N tokens`, cached =
total − reprocessed. Successful cache saves/loads, total cache size and
entry count are **not** logged by this build, so the snapshot sets
`ram_cache.totals_exposed = false`. `causes` on misses (restart, LRU
eviction, new prefix, failed restore, RAM-cache eviction) and
`cache_source` are heuristics. Journal backfill is 20k lines (≈6–8 h).

## LiteLLM request metadata

`/api/v1/litellm/recent?limit=N` (N ≤ 200) returns the last N rows of
`LiteLLM_SpendLogs` via `docker exec alice-litellm-db psql`, restricted to
an explicit metadata column list (`request_id`, start/end/first-token
times, `model`, `model_group`, `api_base`, `requester_ip_address`,
`prompt_tokens`, `completion_tokens`, `status`). Message / response /
request-body / metadata-jsonb columns are never selected — that's a hard
privacy rule. The service user needs `docker` access. Rows only appear
once a request completes (LiteLLM writes spend logs on completion).
