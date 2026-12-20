#!/usr/bin/env bash
# Install / update alice-voice-gpu on the grandparents' 3070 box. Run from a
# jcronq/alice checkout where `ssh aimax1` works:
#     apps/alice-console/gpu_voice/install.sh
# Creates the venv on first run (separation + SER deps), copies server.py +
# worker.py, installs the user unit, creates the token (mode 600) if missing,
# restarts only when no job is in flight, and hash-verifies what's on disk.
# Remote scripts go over stdin (bash -s) so nothing runs on the aimax1 hop.
set -euo pipefail
RSH=(ssh aimax1 ssh cronqj@10.200.0.2)
HERE="$(cd "$(dirname "$0")" && pwd)"

"${RSH[@]}" bash -s <<'EOF'
set -e
mkdir -p ~/alice-voice/app ~/.config/alice-voice ~/.config/systemd/user
chmod 700 ~/.config/alice-voice
[ -x ~/.local/bin/uv ] || curl -LsSf https://astral.sh/uv/install.sh | sh
[ -x ~/alice-voice/venv/bin/python ] || ~/.local/bin/uv venv -q -p 3.10 ~/alice-voice/venv
~/.local/bin/uv pip install -q -p ~/alice-voice/venv/bin/python "torch==2.8.*" "torchaudio==2.8.*" \
    speechbrain==1.1.2 "transformers>=4.40,<5" soundfile fastapi uvicorn python-multipart
[ -s ~/.config/alice-voice/token ] || (umask 077; python3 -c "import secrets; print(secrets.token_urlsafe(32))" > ~/.config/alice-voice/token)
chmod 600 ~/.config/alice-voice/token
EOF

for f in server.py worker.py; do
  "${RSH[@]}" "'cat > alice-voice/app/$f'" < "$HERE/$f"   # quoted twice: the > must run remotely
done
"${RSH[@]}" "'cat > .config/systemd/user/alice-voice-gpu.service'" < "$HERE/alice-voice-gpu.service"

# Restart only when idle: /health "jobs_running": 0 (a job takes seconds; wait ≤60 s).
"${RSH[@]}" bash -s <<'EOF'
systemctl --user daemon-reload
systemctl --user enable -q alice-voice-gpu
H="Authorization: Bearer $(cat ~/.config/alice-voice/token)"
for i in $(seq 60); do
  curl -s -m3 -H "$H" http://10.200.0.2:8790/health | grep -q '"jobs_running":[1-9]' || break
  sleep 1
done
systemctl --user restart alice-voice-gpu
EOF

want=$(cd "$HERE" && sha256sum server.py worker.py alice-voice-gpu.service | awk '{print $1}')
got=$("${RSH[@]}" "sha256sum alice-voice/app/server.py alice-voice/app/worker.py .config/systemd/user/alice-voice-gpu.service" | awk '{print $1}')
[ "$want" = "$got" ] || { echo "hash mismatch" >&2; exit 1; }
echo "hash-verify OK"

"${RSH[@]}" bash -s <<'EOF'
for i in $(seq 20); do
  r=$(curl -s -m3 -H "Authorization: Bearer $(cat ~/.config/alice-voice/token)" http://10.200.0.2:8790/health) && [ -n "$r" ] && { echo "$r"; exit 0; }
  sleep 1
done
echo "health check failed" >&2; journalctl --user -u alice-voice-gpu -n 20 --no-pager >&2; exit 1
EOF
