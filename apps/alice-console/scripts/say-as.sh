#!/usr/bin/env bash
# How Alice's voice says a word that it gets wrong (backend/say_as.py). No restart: it counts
# from the next sentence, and only for the sound; what is written stays.
#
#   say-as.sh <host>                          # this machine's own words
#   say-as.sh <host> hitchhiker hitch-hiker   # another spelling that sounds right
#   say-as.sh <host> mm '/[m14m]/'            # or phonemes, see backend/say_as.py
#   say-as.sh <host> - hitchhiker             # take it out again
#   say-as.sh all ...                         # every console host
#
# It shows the phonemes before and after, and puts a sample next to where you are:
# say-as-<host>.wav. Run from anywhere `ssh aimax1` works (the alice container). Names of
# people belong here and never into the repo's own list, assets/say-as.json.
set -euo pipefail

HOST="${1:-}"; shift $(( $# ? 1 : 0 ))
case "$HOST" in
  all)     for h in aimax1 bazzite; do "$0" "$h" "$@"; done; exit 0 ;;
  aimax1)  RSH=(ssh aimax1);                         ROOT=/home/cronqj/dev/alice/runtime ;;
  bazzite) RSH=(ssh aimax1 ssh cronqj@10.20.30.199); ROOT=/home/cronqj/experimental-alice ;;
  *) sed -n '2,14p' "$0" >&2; exit 2 ;;
esac
[[ $# -eq 0 || $# -eq 2 ]] || { echo "a word, and how it is said (in quotes if it is more than one)" >&2; exit 2; }
ROOT="${SAY_AS_ROOT:-$ROOT}"
ARGS="$(python3 -c 'import base64, json, sys; print(base64.b64encode(json.dumps(sys.argv[1:]).encode()).decode())' "$@")"

OUT="say-as-$HOST.wav"
echo "$HOST:" >&2
"${RSH[@]}" bash -s -- "$ROOT/apps/alice-console" "$ARGS" > "$OUT.part" <<'EOF' || { rm -f "$OUT.part"; exit 1; }
set -euo pipefail
for k in ALICE_CONSOLE_AUTH ALICE_CONSOLE_VOICE ALICE_CONSOLE_VOICE_DIR; do
  v="$(sed -n "s/^$k=//p" "$HOME/.config/alice-console/console.env" 2>/dev/null | tail -1 || true)"
  [[ -z "$v" ]] || export "$k=$v"
done
PY="$1/venv/bin/python"; [[ -x "$PY" ]] || PY=python3
exec "$PY" "$1/scripts/say_as.py" "$2" </dev/null
EOF
if [[ -s "$OUT.part" ]]; then mv "$OUT.part" "$OUT"; echo "sample: $PWD/$OUT" >&2; else rm -f "$OUT.part"; fi
