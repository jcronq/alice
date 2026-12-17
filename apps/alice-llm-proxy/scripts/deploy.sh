#!/usr/bin/env bash
# Deploy apps/alice-llm-proxy to aimax1 as a systemd --user service.
# Run from a checkout of jcronq/alice (any branch); copies the app dir to
# ~/apps/alice-llm-proxy on the target so the live runtime checkout's
# branch is never touched.
set -euo pipefail
HOST="${1:-aimax1}"
SRC="$(cd "$(dirname "$0")/.." && pwd)"
ssh "$HOST" 'mkdir -p ~/apps/alice-llm-proxy && cd ~/apps/alice-llm-proxy && find . -mindepth 1 -maxdepth 1 ! -name venv -exec rm -rf {} +'
tar -C "$SRC" --exclude venv --exclude __pycache__ -cf - . | ssh "$HOST" 'tar -C ~/apps/alice-llm-proxy -xf -'
ssh "$HOST" bash -s <<'REMOTE'
set -euo pipefail
cd ~/apps/alice-llm-proxy
[ -x venv/bin/uvicorn ] || python3 -m venv venv
./venv/bin/pip install -q -U pip >/dev/null
./venv/bin/pip install -q -r requirements.txt
mkdir -p ~/.config/alice-llm-proxy ~/.local/state/alice-llm-proxy ~/.config/systemd/user
chmod 700 ~/.config/alice-llm-proxy ~/.local/state/alice-llm-proxy
if [ ! -f ~/.config/alice-llm-proxy/proxy.env ]; then
  cp systemd/proxy.env.example ~/.config/alice-llm-proxy/proxy.env
  chmod 600 ~/.config/alice-llm-proxy/proxy.env
fi
cp systemd/alice-llm-proxy.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable alice-llm-proxy >/dev/null
# Don't cut live requests: wait (up to 30 min) for the proxy to be idle.
for _ in $(seq 1 360); do
  n=$(curl -fsS -m 3 http://127.0.0.1:4100/healthz 2>/dev/null | python3 -c 'import sys,json; print(json.load(sys.stdin)["inflight"])' 2>/dev/null || echo 0)
  [ "$n" = "0" ] && break
  echo "waiting: $n request(s) in flight"; sleep 5
done
systemctl --user restart alice-llm-proxy
sleep 2
curl -fsS http://127.0.0.1:4100/healthz
REMOTE
