#!/bin/bash
# Take household-ha away again. Run as root. The lines in configuration.yaml and the assistant's files go, too,
# which counts from Home Assistant's next restart. Pages and integrations that were changed stay as they are
# ("household-ha overview undo" and "integrations undo" before this take them back).
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "run with sudo" >&2; exit 1; }
read -r BASE USER_NAME < <(python3 -I - <<'P'
import json
try: s = json.load(open("/etc/household-ha.json"))
except FileNotFoundError: s = {}
print(s.get("base", "/opt/household"), s.get("assistant_user", ""))
P
)
[ -n "$USER_NAME" ] || { echo "/etc/household-ha.json doesn't say whose command it is; take /etc/sudoers.d/*-ha away by hand" >&2; exit 1; }
rm -f "/etc/sudoers.d/$USER_NAME-ha"
C=$BASE/data/homeassistant/config
python3 -I - "$C/configuration.yaml" <<'P'
import os, re, shutil, sys
p = sys.argv[1]; s = open(p).read()
new = re.sub(r"\n# [^\n]*own files\. She may change only what is in that folder\.\nhomeassistant:\n  packages: !include_dir_named packages/alice\n", "", s)
if new != s:
    shutil.copy2(p, p + ".new"); open(p + ".new", "w").write(new); os.replace(p + ".new", p)
    print("configuration.yaml is as it was")
elif "packages/alice" in s:
    sys.exit("the lines in configuration.yaml were changed by hand; take them out by hand, then run this again")
P
rm -rf /usr/local/sbin/household-ha /usr/local/lib/household-ha /usr/local/lib/household-ha.before /etc/household-ha.json "$BASE/ha-alice/token"
[ ! -d "$BASE/ha-alice/good" ] || mv "$BASE/ha-alice/good" "$BASE/ha-alice/history/uninstalled-$(date +%s)"
rm -rf "$C/packages/alice" "$BASE/staging/ha-config"; rmdir "$C/packages" 2>/dev/null || true
echo "Gone. Old files and the log are still in $BASE/ha-alice (root only). Delete the token in Home Assistant, too:"
echo "sign in as its user, then profile > Security > Long-lived access tokens."
