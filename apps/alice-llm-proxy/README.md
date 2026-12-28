# alice-llm-proxy

Thin OpenAI-compatible proxy in front of the local llama-servers on
aimax1. It replaces LiteLLM for Alice's local models. FastAPI + httpx, one
process, SQLite.

| | |
|---|---|
| Listen | `0.0.0.0:4100` on aimax1 (`http://10.20.30.177:4100`) |
| Service | `systemctl --user {status,restart} alice-llm-proxy` (cronqj, linger on → survives reboot) |
| Code | `~/apps/alice-llm-proxy` on aimax1 (copied by `scripts/deploy.sh`, NOT the live runtime checkout) |
| Config | `config.yaml` (alias map, backends, client names — IP + optional User-Agent rules; an `X-Alice-Client` header overrides) |
| Secrets | `~/.config/alice-llm-proxy/proxy.env` (`ALICE_LLM_PROXY_MASTER_KEY`, 0600) |
| Viewer login | hash: `~/.config/alice-llm-proxy/auth.json`; plaintext: `~/.alice-secrets/alice-llm-proxy.yaml` (both 0600) |
| Data | `~/.local/state/alice-llm-proxy/{meta.db,bodies.db}` (dir 0700) |

## Endpoints

OpenAI passthrough (with or without the `/v1` prefix, same as LiteLLM):
`POST /v1/chat/completions`, `/v1/completions`, `/v1/embeddings`,
`/v1/rerank`, `GET /v1/models`. Auth works like LiteLLM's master key:
`Authorization: Bearer <key>` (or `x-api-key` / `api-key`). Each response
carries an `X-Request-ID` header.

* SSE is streamed chunk-for-chunk (`aiter_raw`), not buffered.
* If the client disconnects (streaming or not, including while waiting
  for the first byte), the upstream request is closed, so llama-server
  cancels the task and frees the slot.
* `/v1/models` lists only `listed: true` models: the explicit swift
  entry (the abliterated :8034 backend was retired 2026-12-21), as
  Hermes' dropdown expects. Hidden aliases such as
  `qwen-local` still route.

Metadata (no auth, no content, same posture as alice-hostinfo):

* `GET /api/v1/requests/inflight` returns live phase (`queued` / `prompt`
  / `generating`), backend port, slot, and the llama `/slots` numeric
  fields for that slot.
* `GET /api/v1/requests/recent?limit=N`
* `GET /api/v1/requests/<id>/meta`
* `GET /api/v1/slots` returns per backend slot the request ids on it,
  llama `/slots` numbers, and the affinity state.
* `GET /healthz`

Viewer (login required): `/requests` (list) and `/requests/<id>` (that
request's metadata, prompt, and response), plus `/requests/<id>/raw/{request,response}`.

## Privacy

`meta.db` holds metadata only. Request and response bodies go to a
separate `bodies.db`, which only the authenticated viewer reads. Bodies
are pruned after 14 days, metadata after 90. A client that sends
`x-alice-store: off` gets neither body stored, only the metadata. Upstream error strings keep
only `error.message`, truncated. The conversation key used for affinity
is a SHA-256 prefix held in memory and never written anywhere.

## Slot affinity

The swift (:8033) backend runs `--parallel 2`.
For chat/completions the proxy derives a conversation key from the system
prompt plus the first user message and sets `id_slot`:

* `hit`: the conversation's own slot is free.
* `new`: a free slot whose cache is cheap to lose. Small requests may only
  evict caches up to ~2× their own size, or anything ≤ 8k tokens.
* `moved`: the sticky slot stayed busy for more than 3 s, so the request
  took another cheap free slot.
* `evict`: only slots with expensive caches were free. After 3 s the
  request takes the cheapest one that has sat idle for 3 s (so not between
  two turns of a running conversation), after 10 s any free one. Clients
  give up after about 30 s, so a free slot is never held back for longer.
* `queued`: everything was busy for 120 s, so the request is queued in
  llama on the cheapest slot.

The proxy forgets owners, cache sizes and running requests when the
backend has restarted: it refuses connections, says it is loading its
model, breaks off a response, or its task ids start again from the
beginning. That logs one line (`slot state reset for swift: …`). A slot the
server reports idle for 3 s without a break counts as free, whatever the
proxy's own count says. `wait_s` in the metadata is the time a request spent
in the proxy before llama got it.

Send the `X-Alice-Affinity: off` header to let llama pick the slot (used
by `scripts/measure_affinity.py` for the baseline). Because the proxy
pins every affinity request, the console knows each in-flight request's
exact slot.

## Scripts

* `scripts/deploy.sh [host]` copies the app to `~/apps/alice-llm-proxy`,
  updates the venv, installs the unit, and restarts after waiting for
  in-flight requests to finish.
* `scripts/init_auth.py` creates the viewer login. It never prints the
  password.
* `scripts/verify_synthetic.py` runs a synthetic smoke test (prints
  metadata only).
* `scripts/measure_affinity.py` compares synthetic cache hit rates with
  affinity off and on.

## Not yet cut over

Alice container services still use `http://alice-litellm:4000/v1`. Hermes
(Bazzite) points at this proxy.
