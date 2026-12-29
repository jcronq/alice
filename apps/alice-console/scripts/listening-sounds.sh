#!/usr/bin/env bash
# Show or switch Alice's small listening sounds in conversation mode (backend/listening.py).
# No restart: it counts from the next conversation.
#
#   listening-sounds.sh <host>                    # print it
#   listening-sounds.sh <host> on jason           # for him, in his own console
#   listening-sounds.sh <host> off                # for nobody (default)
#   listening-sounds.sh <host> without mm-2 hm-3  # never these (no names: all are used)
#
# Run from anywhere `ssh aimax1` works (the alice container), like interrupt.sh.
# Writes ``listening_sounds`` into the host's voice.json, next to auth.json.
set -euo pipefail

HOST="${1:-}"; HOW="${2:-}"; shift $(( $# < 2 ? $# : 2 ))
case "$HOST" in
  aimax1)  RSH=(ssh aimax1) ;;
  bazzite) RSH=(ssh aimax1 ssh cronqj@10.20.30.199) ;;
  *) sed -n '2,13p' "$0" >&2; exit 2 ;;
esac
[[ "$HOW" =~ ^(on|off|without|)$ ]] || { echo "one of: on <person>, off, without <sound>..." >&2; exit 2; }
[[ "$HOW" != on || $# -ge 1 ]] || { echo "on: for whom?" >&2; exit 2; }
for x in "$@"; do [[ "$x" =~ ^[a-z0-9-]+$ ]] || { echo "not a name: $x" >&2; exit 2; }; done

MADE_IN="$(sed -n 's/.*"voice": "\([a-z_]*\)".*/\1/p' "$(dirname "$0")/../assets/listening/sounds.json")"
"${RSH[@]}" bash -s -- "$MADE_IN" "$HOST" "${HOW:-show}" "$@" <<'EOF'
set -euo pipefail
AUTH="$(sed -n 's/^ALICE_CONSOLE_AUTH=//p' "$HOME/.config/alice-console/console.env" 2>/dev/null | tail -1 || true)"
AUTH="${AUTH:-$HOME/.config/alice-console/auth.json}"
python3 - "$(dirname "$AUTH")/voice.json" "$@" <<'PY'
import json, os, sys
path, made_in, host, how, *names = sys.argv[1:]
try:
    data = json.load(open(path))
    data = data if isinstance(data, dict) else {}
except FileNotFoundError:
    data = {}
now = data.get("listening_sounds")
now = now if isinstance(now, dict) else {}
if how != "show":
    now = {**now, "without": names} if how == "without" else {**now, "for": names if how == "on" else []}
    data["listening_sounds"] = now
    fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(data, fh, indent=2)
    os.replace(path + ".tmp", path)
print(f"{host}: on for {', '.join(now.get('for') or []) or 'nobody'}; left out: {', '.join(now.get('without') or []) or 'none'}")
voice, lang = data.get("tts_voice"), data.get("stt_lang") or "en"
if voice != made_in or lang != "en":
    print(f"but there are none now: they are made in {made_in} and for English; here it is {voice or 'the default voice'}, {lang}")
PY
EOF
