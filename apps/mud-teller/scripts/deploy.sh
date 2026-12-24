#!/bin/bash
# deploy.sh: put this folder on aimax1 (as cronqj) and restart the two units. Settings, key and models are made once by hand.
set -euo pipefail
HOST=${1:-cronqj@10.20.30.177}; HERE=$(cd "$(dirname "$0")/.." && pwd)
ssh "$HOST" 'mkdir -p ~/apps/mud-teller ~/.config/systemd/user; [ -f ~/.config/mud-teller/teller.env ] || { echo "no ~/.config/mud-teller/teller.env"; exit 1; }'
ssh "$HOST" 'cd ~/apps/mud-teller && [ ! -f main.py ] || cp -p main.py main.py.before'
scp -q "$HERE"/{main.py,requirements.txt,README.md} "$HOST":apps/mud-teller/
scp -q "$HERE"/systemd/*.service "$HOST":.config/systemd/user/
ssh "$HOST" 'cd ~/apps/mud-teller; [ -d venv ] || python3 -m venv venv; ./venv/bin/pip install -q -r requirements.txt
systemctl --user daemon-reload; systemctl --user enable -q mud-teller mud-teller-voice; systemctl --user restart mud-teller
[ -d voice ] && systemctl --user start mud-teller-voice; sleep 3
. ~/.config/mud-teller/teller.env; curl -s "http://$MUD_TELLER_HOST:8796/healthz"; echo; curl -s "http://$MUD_TELLER_HOST:8797/health"; echo'
