# alice-console

Runtime configuration + chat for production Alice (aimax1).

## Layout

See [`PROJECT_PROFILE.md`](./PROJECT_PROFILE.md).

## First-time bring-up

```bash
cd ~/dev/alice/runtime/apps/alice-console
python3 -m venv venv
./venv/bin/pip install --upgrade pip
./venv/bin/pip install fastapi uvicorn[standard] pyyaml httpx python-multipart

# Generate password + hash (prints plaintext ONCE)
./venv/bin/python scripts/init_auth.py

# Install systemd user unit
install -D systemd/alice-console.service ~/.config/systemd/user/alice-console.service
systemctl --user daemon-reload
systemctl --user enable --now alice-console.service
```

## Smoke

```bash
./venv/bin/python scripts/verify_playwright.py \
    --base http://127.0.0.1:8089 \
    --password '<the one from init_auth>' \
    --out screenshots/
```

## Tabs

| Tab          | What it does                                                        |
|--------------|---------------------------------------------------------------------|
| Chat         | Proxies to status-site :8095 — mirrors its chat UX                  |
| Config       | Edits model.yml / pi-models.json / principals.yaml; diff → apply    |
| Services     | s6 start/stop/restart on alice container via docker exec            |
| Models       | Read-only view of pi-models.json + live litellm /v1/models          |
| Credentials  | Masked env values + Change dialog; restart alice to pick up         |

## Scope note

Scoped to **production alice** (aimax1). The instance switcher in the
header is a placeholder for the forthcoming experimental-alice entry
on bazzite.
