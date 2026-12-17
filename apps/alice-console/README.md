# alice-console

Runtime configuration + chat for Alice — every host runs this code.

## Layout

See [`PROJECT_PROFILE.md`](./PROJECT_PROFILE.md).

## First-time bring-up

```bash
cd ~/dev/alice/runtime/apps/alice-console
python3 -m venv venv
./venv/bin/pip install --upgrade pip
./venv/bin/pip install -r requirements.txt

# Generate password + hash (prints plaintext ONCE)
./venv/bin/python scripts/init_auth.py

# Install systemd user unit
# Per-host config, then let deploy.sh install the unit + start it:
cp config/console.env.example ~/.config/alice-console/console.env   # edit
# from a checkout with ssh access: apps/alice-console/scripts/deploy.sh <host> <sha>
systemctl --user enable alice-console.service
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
| Chat         | Shared <alice-chat>; status-site proxy or podman-exec (per host)    |
| Config       | Edits model.yml / pi-models.json / principals.yaml; diff → apply    |
| Services     | s6 start/stop/restart on alice container via docker exec            |
| Models       | Read-only view of pi-models.json + live litellm /v1/models          |
| Inference    | Live llama-server slots, progress, cache, per-host GPU pills        |
| Credentials  | Masked env values + Change dialog; restart alice to pick up         |

## Hosts / deploy

Same code on every host; per-host config in `~/.config/alice-console/console.env`.
Bazzite is the test bed. See [`PROJECT_PROFILE.md`](./PROJECT_PROFILE.md) for
the host table, the workflow and `scripts/deploy.sh`.
