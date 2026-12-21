#!/usr/bin/env bash
# Show or set the console's transcription language — no restart, no UI.
#
#   apps/alice-console/scripts/stt-lang.sh <host>            # print it
#   apps/alice-console/scripts/stt-lang.sh <host> es         # Spanish (multilingual model)
#   apps/alice-console/scripts/stt-lang.sh <host> en         # back to English-only
#   apps/alice-console/scripts/stt-lang.sh all <lang>        # every console host
#
# Run from anywhere `ssh aimax1` works (the alice container). Writes
# ``stt_lang`` into the host's voice.json (next to auth.json, mode 600);
# backend/voice.py re-reads it on the next clip. The first clip after
# switching to a new language loads that model (~5-25 s, once).
set -euo pipefail

HOST="${1:-}"; LANG_CODE="${2:-}"
if [[ "$HOST" == all ]]; then
  for h in aimax1 bazzite; do "$0" "$h" "$LANG_CODE"; done
  exit 0
fi
case "$HOST" in
  aimax1)  RSH=(ssh aimax1) ;;
  bazzite) RSH=(ssh aimax1 ssh cronqj@10.20.30.199) ;;
  *) echo "usage: $0 <aimax1|bazzite|all> [en|es|<iso-639-1>]" >&2; exit 2 ;;
esac
if [[ -n "$LANG_CODE" && ! "$LANG_CODE" =~ ^[a-z]{2}$ ]]; then
  echo "language must be a two-letter code (en, es, …), got: $LANG_CODE" >&2; exit 2
fi

# The settings file sits beside ALICE_CONSOLE_AUTH (console.env), as in voice.py.
"${RSH[@]}" bash -s -- "$LANG_CODE" "$HOST" <<'EOF'
set -euo pipefail
AUTH="$(sed -n 's/^ALICE_CONSOLE_AUTH=//p' "$HOME/.config/alice-console/console.env" 2>/dev/null | tail -1)"
AUTH="${AUTH:-$HOME/.config/alice-console/auth.json}"
python3 - "$(dirname "$AUTH")/voice.json" "$1" "$2" <<'PY'
import json, os, sys
path, lang, host = sys.argv[1:4]
try:
    data = json.load(open(path))
    data = data if isinstance(data, dict) else {}
except (OSError, ValueError):
    data = {}
if lang:
    data["stt_lang"] = lang
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(data, fh, indent=2)
    os.replace(tmp, path)
print(f"{host}: stt_lang={data.get('stt_lang') or 'en (default)'}")
PY
EOF
