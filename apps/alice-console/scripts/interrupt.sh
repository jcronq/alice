#!/usr/bin/env bash
# Show or set what stops Alice when somebody speaks over her, on a call and in
# the browser's conversation mode. No restart: it counts from the next one.
#
#   interrupt.sh <host>            # print it
#   interrupt.sh <host> word       # the first real word (default)
#   interrupt.sh <host> words:2    # two of them
#   interrupt.sh <host> voice      # any voice, before a word is recognised
#
# Run from anywhere `ssh aimax1` works (the alice container), like stt-lang.sh.
# Writes ``interrupt`` into the host's voice.json, next to auth.json.
set -euo pipefail

HOST="${1:-}"; HOW="${2:-}"
case "$HOST" in
  aimax1)  RSH=(ssh aimax1) ;;
  bazzite) RSH=(ssh aimax1 ssh cronqj@10.20.30.199) ;;
  *) sed -n '2,12p' "$0" >&2; exit 2 ;;
esac
if [[ -n "$HOW" && ! "$HOW" =~ ^(word|words:[1-9]|voice)$ ]]; then
  echo "one of: word, words:2, voice; got: $HOW" >&2; exit 2
fi

"${RSH[@]}" bash -s -- "$HOST" "$HOW" <<'EOF'
set -euo pipefail
AUTH="$(sed -n 's/^ALICE_CONSOLE_AUTH=//p' "$HOME/.config/alice-console/console.env" 2>/dev/null | tail -1)"
AUTH="${AUTH:-$HOME/.config/alice-console/auth.json}"
python3 - "$(dirname "$AUTH")/voice.json" "${2:-}" "$1" <<'PY'
import json, os, sys
path, how, host = sys.argv[1:4]
try:
    data = json.load(open(path))
    data = data if isinstance(data, dict) else {}
except FileNotFoundError:
    data = {}
if how:
    data["interrupt"] = how
    fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(data, fh, indent=2)
    os.replace(path + ".tmp", path)
print(f"{host}: interrupt={data.get('interrupt') or 'word (default)'}")
PY
EOF
