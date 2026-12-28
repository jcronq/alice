#!/usr/bin/env bash
# Show or set what stops Alice when somebody speaks over her, on a call and in
# the browser's conversation mode, and how soon she takes her turn on a call.
# No restart: it counts from the next one.
#
#   interrupt.sh <host>            # print it
#   interrupt.sh <host> word       # the first real word (default)
#   interrupt.sh <host> words:2    # two of them
#   interrupt.sh <host> voice      # any voice, before a word is recognised
#   interrupt.sh <host> wait 400   # calls: her turn so many ms after the last word (200 to 3000)
#
# Run from anywhere `ssh aimax1` works (the alice container), like stt-lang.sh.
# Writes ``interrupt`` / ``call_wait_ms`` into the host's voice.json, next to auth.json.
set -euo pipefail

HOST="${1:-}"; HOW="${2:-}"; MS="${3:-}"
case "$HOST" in
  aimax1)  RSH=(ssh aimax1) ;;
  bazzite) RSH=(ssh aimax1 ssh cronqj@10.20.30.199) ;;
  *) sed -n '2,14p' "$0" >&2; exit 2 ;;
esac
if [[ "$HOW" == wait ]]; then
  if [[ ! "$MS" =~ ^[0-9]{3,4}$ ]] || (( MS < 200 || MS > 3000 )); then
    echo "wait: 200 to 3000 ms; got: $MS" >&2; exit 2
  fi
elif [[ -n "$HOW" && ! "$HOW" =~ ^(word|words:[1-9]|voice)$ ]]; then
  echo "one of: word, words:2, voice, wait <ms>; got: $HOW" >&2; exit 2
fi

"${RSH[@]}" bash -s -- "$HOST" "$HOW" "$MS" <<'EOF'
set -euo pipefail
AUTH="$(sed -n 's/^ALICE_CONSOLE_AUTH=//p' "$HOME/.config/alice-console/console.env" 2>/dev/null | tail -1)"
AUTH="${AUTH:-$HOME/.config/alice-console/auth.json}"
python3 - "$(dirname "$AUTH")/voice.json" "${2:-}" "$1" "${3:-}" <<'PY'
import json, os, sys
path, how, host, ms = sys.argv[1:5]
try:
    data = json.load(open(path))
    data = data if isinstance(data, dict) else {}
except FileNotFoundError:
    data = {}
if how:
    data.update({"call_wait_ms": int(ms)} if how == "wait" else {"interrupt": how})
    fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(data, fh, indent=2)
    os.replace(path + ".tmp", path)
print(f"{host}: interrupt={data.get('interrupt') or 'word (default)'}, call_wait_ms={data.get('call_wait_ms') or 'default'}")
PY
EOF
