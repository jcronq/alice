#!/bin/bash
# Give an assistant's user the command household-ha. Run as root on the machine Home Assistant runs on.
#
#   sudo bash install.sh USER [PERSON ...]     USER: whom the assistant comes in as; PERSON: who may ask for changes
#   sudo bash install.sh --back                the version from before the last install again
#
# Restarts nothing. The first time, two lines are added to configuration.yaml; they count from the next
# restart. Afterwards: household-ha login, for the pages, integrations and repairs. Undo: uninstall.sh
set -euo pipefail
cd "$(dirname "$0")"
BIN=/usr/local/sbin/household-ha LIB=/usr/local/lib/household-ha CONF=/etc/household-ha.json BEFORE=/usr/local/lib/household-ha.before
[ "$(id -u)" = 0 ] || { echo "run with sudo" >&2; exit 1; }

if [ "${1:-}" = --back ]; then
  [ -f "$BEFORE/household-ha" ] || { echo "there is no version from before" >&2; exit 1; }
  rm -rf "$LIB"; [ ! -d "$BEFORE/lib" ] || cp -a "$BEFORE/lib" "$LIB"
  rm -f "$CONF"; [ ! -f "$BEFORE/household-ha.json" ] || cp -a "$BEFORE/household-ha.json" "$CONF"
  install -o root -g root -m 0755 "$BEFORE/household-ha" "$BIN"
  if [ ! -d "$LIB" ]; then      # that one doesn't use the login
    T=$(python3 -I -c 'import json,os; p="/etc/household-ha.json"; print(json.load(open(p)).get("base","/opt/household") if os.path.exists(p) else "/opt/household")')/ha-alice/token
    [ ! -f "$T" ] || { rm -f "$T"; echo "The token is gone from here. Also delete it in Home Assistant (profile > Security)."; }
  fi
  echo "The version from before is back. What was changed in Home Assistant with the newer one stays."
  exec "$BIN" status
fi

USER_NAME=${1:?whom does the assistant come in as?}; shift
id "$USER_NAME" >/dev/null
python3 -I -c 'import yaml' || { echo "needs python3-yaml" >&2; exit 1; }
BASE=$(python3 -I - "$CONF" <<'P'
import json, sys
try: print(json.load(open(sys.argv[1])).get("base", "/opt/household"))
except FileNotFoundError: print("/opt/household")
P
)
[ -d "$BASE/data/homeassistant/config" ] || { echo "no Home Assistant in $BASE/data/homeassistant/config" >&2; exit 1; }

if [ -f "$BIN" ] && ! cmp -s household-ha "$BIN"; then       # installing the same twice keeps the older one
  rm -rf "$BEFORE"; install -d -m 0755 "$BEFORE"; cp -a "$BIN" "$BEFORE/household-ha"
  [ ! -d "$LIB" ] || cp -a "$LIB" "$BEFORE/lib"
  [ ! -f "$CONF" ] || cp -a "$CONF" "$BEFORE/household-ha.json"
fi
install -d -o root -g root -m 0755 "$LIB"
install -o root -g root -m 0644 household_ha_ui.py "$LIB/household_ha_ui.py"
python3 -I - "$CONF" "$USER_NAME" "$@" <<'P'
import json, os, sys
path, user, *people = sys.argv[1:]
try: known = json.load(open(path))
except FileNotFoundError: known = {}
known["assistant_user"] = user
if people: known["people"] = people
with open(path + ".new", "w") as f: json.dump(known, f, indent=1, ensure_ascii=False); f.write("\n")
os.chmod(path + ".new", 0o644); os.replace(path + ".new", path)
P
install -o root -g root -m 0755 household-ha "$BIN"
RULE=$(mktemp); trap 'rm -f "$RULE"' EXIT
printf '%s\n' "# Home Assistant for the assistant. See $BIN." "$USER_NAME ALL=(root) NOPASSWD: $BIN" > "$RULE"
visudo -qcf "$RULE"
install -o root -g root -m 0440 "$RULE" "/etc/sudoers.d/$USER_NAME-ha"
install -d -o "$USER_NAME" -g "$USER_NAME" -m 0755 "$BASE/staging/ha-config"
"$BIN" setup
"$BIN" status
