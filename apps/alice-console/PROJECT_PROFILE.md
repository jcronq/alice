# alice-console — project profile

## What this is

A runtime configuration + chat interface for **production Alice** on
`aimax1` (10.20.30.177). Jason uses it to inspect and tweak Alice's
operational knobs — harness/model/endpoint selection, s6 service
state, env credentials — plus a Chat tab that mirrors status-site's
chat UX.

## Layout

```
apps/alice-console/
├── backend/
│   └── main.py             # FastAPI app, single file
├── frontend/
│   ├── index.html
│   ├── login.html
│   ├── app.js
│   └── style.css
├── scripts/
│   ├── init_auth.py        # generate password + hash
│   └── verify_playwright.py
├── systemd/
│   └── alice-console.service
├── screenshots/            # populated by verify_playwright.py
├── venv/                   # Python venv (not in git)
└── PROJECT_PROFILE.md      # this file
```

## Running / testing

```bash
# From apps/alice-console/
./venv/bin/uvicorn backend.main:app --host 0.0.0.0 --port 8089 --reload

# Playwright smoke:
./venv/bin/python scripts/verify_playwright.py
```

systemd user unit: `~/.config/systemd/user/alice-console.service`
→ `systemctl --user {start,stop,restart,status} alice-console`

## Ports

- **8089** — alice-console (bind 0.0.0.0, LAN-reachable)
- 8095 — status-site (proxied by chat tab)
- 4000 — litellm (queried by models tab, read-only)

## Key host paths (aimax1)

- `${HOME}/.config/alice/alice.env` — env file edited by Credentials tab
- `${HOME}/.config/alice-console/auth.json` — scrypt hash + session key
- `${HOME}/dev/alice/mind/config/{model.yml,pi-models.json,principals.yaml}` — editable configs
- `${HOME}/dev/alice/mind/inner/status-server/key` — status-site shared key (read-only)

## Invariants

- **Never write plaintext credentials back to the UI.** Only masked values leave the server.
- **All /api/* paths require a valid session cookie.** `/login` is the only unauthenticated POST.
- **Diff before apply** on every config write. Parse errors block the write.
- **sudo docker exec** must stay passwordless — the Services tab assumes it.
- **Chat proxies to status-site** — alice-console never writes `.chat.jsonl` directly.

## Inference tab — request attribution

- Slot cards show per-task exact counters from `/slots` plus a **heuristic**
  client guess; the "Recent requests" table reads LiteLLM spend-log
  **metadata** via alice-hostinfo `GET :9621/api/v1/litellm/recent`
  (override with `ALICE_CONSOLE_SPENDLOG_URL`; empty string disables).
- Invariant: never select or render message/response/request-body
  columns. Both sides allowlist columns (`SPENDLOG_COLUMNS` in hostinfo,
  `_SPENDLOG_KEEP` here).
- Every slot tile with a task links to LiteLLM Logs (new tab). In-flight
  tasks have no request id yet (LiteLLM logs on completion); an idle slot
  shows its last finished task (≤15 min) and, once exactly matched, the
  link copies that request id (`task.litellm` / `last_task.litellm`).
  `scripts/verify_litellm_links.py` checks table + tile links.
- `scripts/verify_inference_attribution.py` — read-only Playwright pass
  (sends no inference requests).
