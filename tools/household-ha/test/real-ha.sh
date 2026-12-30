#!/bin/bash
# A throwaway Home Assistant with made-up devices, and beside it a machine laid out like a real one, to try
# household-ha on. Run where Docker is. The network is internal: nothing gets in or out.
#
#   bash real-ha.sh up [IMAGE]      then: bash real-ha.sh as-alice 'sudo household-ha overview show'
#   bash real-ha.sh copy            the present files again, after a change here
#   bash real-ha.sh check           goes through everything (live_check.py)
#   bash real-ha.sh down            removes all of it
set -euo pipefail
cd "$(dirname "$0")/.."
HA=hhtest-ha HOST=hhtest-host NET=hhtest-net VOL=hhtest-config
IMAGE=${2:-ghcr.io/home-assistant/home-assistant:stable}
C=/opt/household/data/homeassistant/config
case "${1:-}" in
down)
  docker rm -f $HA $HOST >/dev/null 2>&1 || true
  docker volume rm $VOL >/dev/null 2>&1 || true; docker network rm $NET >/dev/null 2>&1 || true
  docker image rm hhtest-host >/dev/null 2>&1 || true; echo gone;;
as-alice)
  docker exec -i -u helper $HOST bash -c "$2";;
check)
  docker exec -i -u helper $HOST python3 - < test/live_check.py;;
copy)     # the present files, installed the way install.sh does it
  tar c household-ha household_ha_ui.py install.sh uninstall.sh test/onboard.py | docker exec -i $HOST tar x --no-same-owner -C /root/i
  docker exec $HOST bash /root/i/install.sh helper Kim Robin
  docker exec $HOST bash -c 'household-ha login < /root/token 2>/dev/null';;
up)
  docker build -q -t hhtest-host - <<'D' >/dev/null
FROM ubuntu:22.04
RUN apt-get update -qq && apt-get install -y -qq python3 python3-yaml sudo >/dev/null && useradd -m helper \
 && printf "#!/bin/sh\necho no docker in here\n" > /usr/bin/docker && chmod 755 /usr/bin/docker
D
  docker network create --internal $NET >/dev/null; docker volume create $VOL >/dev/null
  docker run --rm -i --network none -v $VOL:/config --entrypoint sh "$IMAGE" -c 'cat > /config/configuration.yaml; touch /config/automations.yaml /config/scenes.yaml /config/scripts.yaml; mkdir -p /config/themes /config/packages/alice' <<'Y'
default_config:
frontend:
  themes: !include_dir_merge_named themes
automation: !include automations.yaml
script: !include scripts.yaml
scene: !include scenes.yaml
lovelace:
  dashboards:
    file-page: {mode: yaml, title: In a file, filename: file-page.yaml}
demo:
kitchen_sink:
homeassistant:
  packages: !include_dir_named packages/alice
Y
  tar c -C test made_up | docker run --rm -i --network none -v $VOL:/config --entrypoint sh "$IMAGE" -c \
    'mkdir -p /config/custom_components && tar x -C /config/custom_components
     printf "views:\n- title: From a file\n  cards: []\n" > /config/file-page.yaml'
  docker run -d --name $HA --network $NET --memory 2g -v $VOL:/config "$IMAGE" >/dev/null
  docker run -d --name $HOST --network container:$HA -v $VOL:$C hhtest-host sleep infinity >/dev/null
  docker exec $HOST bash -c 'mkdir -p /root/i /opt/household/staging; chown helper: /opt/household/staging'
  docker exec $HOST python3 -c '
import time, urllib.request
for _ in range(180):
    try: urllib.request.urlopen("http://127.0.0.1:8123/manifest.json", timeout=3); break
    except OSError: time.sleep(1)
else: raise SystemExit("Home Assistant did not come up")'
  tar c household_ha_ui.py test/onboard.py | docker exec -i $HOST tar x --no-same-owner -C /root/i
  docker exec $HOST python3 /root/i/test/onboard.py; echo "up";;
*) sed -n '2,10p' "$0"; exit 1;;
esac
