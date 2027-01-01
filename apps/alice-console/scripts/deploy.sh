#!/usr/bin/env bash
# Deploy one git commit of alice-console to one host, then verify by hash.
#
#   apps/alice-console/scripts/deploy.sh <host> [<commit>]     # default origin/master
#   FORCE=1 ...      overwrite on-host drift (drifted files are tarballed first)
#   WAIT_IDLE=600    seconds to wait for in-flight chat sends before giving up
#   QUIET_S=60       …and for this long with no chat / voice activity (/healthz idle_s)
#
# Run from a checkout of jcronq/alice on a box where `ssh aimax1` works (the
# alice container, or anywhere with that ssh alias). What it does:
#   1. drift check — on-host files vs the commit last deployed there; any
#      local edit (e.g. uncommitted Bazzite test-bed work) aborts the deploy
#   2. ship the commit's apps/alice-console + web_components (git hosts:
#      ff-only merge; copy hosts: tar stream + delete files the commit dropped)
#   3. install the rendered systemd unit; per-host config in
#      ~/.config/alice-console/console.env is never touched
#   4. restart only when /healthz reports no chat send in flight
#   5. verify: sha256 of every deployed file on disk AND the bytes the running
#      service serves over HTTP must match the commit
set -euo pipefail

HOST="${1:?usage: deploy.sh <aimax1|bazzite> [commit]}"
REF="${2:-origin/master}"
WAIT_IDLE="${WAIT_IDLE:-600}"
FORCE="${FORCE:-0}"

# host → ssh route, install root, unit name, ship mode. Runtime config is
# NOT here — it lives on each host in ~/.config/alice-console/console.env.
case "$HOST" in
  aimax1)  RSH=(ssh aimax1);                            ROOT=/home/cronqj/dev/alice/runtime; UNIT=alice-console;              MODE=git ;;
  bazzite) RSH=(ssh aimax1 ssh cronqj@10.20.30.199);    ROOT=/home/cronqj/experimental-alice; UNIT=alice-console-experimental; MODE=copy ;;
  *) echo "unknown host: $HOST (known: aimax1 bazzite)" >&2; exit 2 ;;
esac
PATHS=(apps/alice-console web_components src/core/secret_net.py)
CONF='$HOME/.config/alice-console'
MARKER="$CONF/deployed-$UNIT.commit"

REPO="$(git rev-parse --show-toplevel)"
cd "$REPO"
git fetch -q origin
SHA="$(git rev-parse --verify "$REF^{commit}")"
echo "▸ deploy alice-console $SHA → $HOST ($ROOT, $UNIT)"

# Run a bash script on the host via stdin — no nested-ssh quoting.
remote() { "${RSH[@]}" bash -s -- "$@"; }

manifest() {  # <sha> → "sha256  path" for every tracked file under PATHS
  local tmp; tmp="$(mktemp -d)"
  local have=() p
  for p in "${PATHS[@]}"; do git cat-file -e "$1:$p" 2>/dev/null && have+=("$p"); done  # an older commit may lack one
  git archive "$1" "${have[@]}" | tar -x -C "$tmp"
  (cd "$tmp" && find . -type f | sed 's|^\./||' | LC_ALL=C sort | xargs -d '\n' sha256sum)
  rm -rf "$tmp"
}
on_host_xargs() {  # <cmd> <newline-separated paths> → run `xargs <cmd>` in $ROOT on host
  # The path list rides inside the stdin script (nested heredoc), so it
  # survives the double-ssh hop to Bazzite without any quoting.
  remote <<EOF
cd $ROOT
xargs -d '\n' $1 2>/dev/null <<'LIST_EOF'
$2
LIST_EOF
true
EOF
}
hash_on_host() {  # <manifest-file> → host's hashes for the same paths
  on_host_xargs sha256sum "$(awk '{print $2}' "$1")"
}

WORK="$(mktemp -d)"; trap 'rm -rf "$WORK"' EXIT
manifest "$SHA" >"$WORK/new"

# ── 0. preflight ─────────────────────────────────────────────────────────
remote <<EOF
set -e
test -f $CONF/console.env || { echo "✗ missing $CONF/console.env (per-host config; see config/console.env.example)"; exit 1; }
test -x $ROOT/apps/alice-console/venv/bin/uvicorn || { echo "✗ no venv at $ROOT/apps/alice-console/venv (see README first-time bring-up)"; exit 1; }
EOF
PREV="$(remote <<<"cat $MARKER 2>/dev/null || true")"
echo "  previously deployed: ${PREV:-<unknown>}"

# ── 1. drift check ───────────────────────────────────────────────────────
if [[ "$MODE" == git ]]; then
  DRIFT="$(remote <<<"git -C $ROOT status --porcelain --untracked-files=no -- ${PATHS[*]}")"
else
  if [[ -n "$PREV" ]] && git cat-file -e "$PREV^{commit}" 2>/dev/null; then
    manifest "$PREV" >"$WORK/base"
  else
    cp "$WORK/new" "$WORK/base"   # unknown baseline: anything ≠ target is drift
  fi
  hash_on_host "$WORK/base" >"$WORK/host"
  DRIFT="$(diff <(LC_ALL=C sort -k2 "$WORK/base") <(LC_ALL=C sort -k2 "$WORK/host") | grep '^[<>]' | awk '{print $3}' | LC_ALL=C sort -u || true)"
fi
if [[ -n "$DRIFT" ]]; then
  echo "⚠ on-host drift vs ${PREV:-target} — files edited on $HOST since the last deploy:"
  sed 's/^/    /' <<<"$DRIFT"
  if [[ "$FORCE" != 1 ]]; then
    echo "✗ aborting. Commit that work first (Bazzite is the test bed: change → commit → deploy), or FORCE=1 to overwrite (drifted files are tarballed to ~/backups first)."
    exit 1
  fi
  TS="$(date +%Y%m%d-%H%M%S)"
  remote <<EOF
mkdir -p ~/backups && cd $ROOT && tar czf ~/backups/alice-console-drift-$HOST-$TS.tgz --ignore-failed-read $(awk '{print $NF}' <<<"$DRIFT" | tr '\n' ' ') 2>/dev/null || true
echo "  drift saved: ~/backups/alice-console-drift-$HOST-$TS.tgz"
EOF
fi

# ── 2. ship ──────────────────────────────────────────────────────────────
if [[ "$MODE" == git ]]; then
  remote <<EOF
set -e
cd $ROOT
git fetch -q origin
if git merge-base --is-ancestor $SHA HEAD; then echo "  checkout already contains $SHA (HEAD \$(git rev-parse --short HEAD))"
else git merge --ff-only -q $SHA; echo "  fast-forwarded to $SHA"; fi
EOF
else
  git archive --format=tar "$SHA" "${PATHS[@]}" | "${RSH[@]}" tar -xf - -C "$ROOT"
  if [[ -s "$WORK/base" ]]; then
    GONE="$(comm -23 <(awk '{print $2}' "$WORK/base" | LC_ALL=C sort) <(awk '{print $2}' "$WORK/new" | LC_ALL=C sort))"
    if [[ -n "$GONE" ]]; then
      echo "  removing files dropped by $SHA:"; sed 's/^/    /' <<<"$GONE"
      on_host_xargs "rm -f" "$GONE" >/dev/null
    fi
  fi
  echo "  copied $(wc -l <"$WORK/new") files"
fi

# ── 3. unit + deps ───────────────────────────────────────────────────────
UNIT_TXT="$(git show "$SHA:apps/alice-console/systemd/alice-console.service" | sed "s|@ROOT@|$ROOT|g")"
remote <<EOF
set -e
mkdir -p ~/.config/systemd/user
f=~/.config/systemd/user/$UNIT.service
new=\$(cat <<'UNIT_EOF'
$UNIT_TXT
UNIT_EOF
)
if [ "\$(cat \$f 2>/dev/null)" != "\$new" ]; then
  [ -f \$f ] && mkdir -p ~/backups && cp \$f ~/backups/$UNIT.service.\$(date +%Y%m%d-%H%M%S)
  printf '%s\n' "\$new" > \$f && systemctl --user daemon-reload && echo "  unit updated"
fi
$ROOT/apps/alice-console/venv/bin/pip install -q --disable-pip-version-check -r $ROOT/apps/alice-console/requirements.txt
EOF

# ── 4. restart when idle ─────────────────────────────────────────────────
remote <<EOF
set -e
port=\$(sed -n 's/^ALICE_CONSOLE_PORT=//p' $CONF/console.env | tail -1); port=\${port:-8089}
deadline=\$((\$(date +%s) + $WAIT_IDLE))
while :; do
  read -r inflight idle < <(curl -s -m 3 http://127.0.0.1:\$port/healthz | python3 -c 'import json,sys
try: d = json.load(sys.stdin); print(d.get("chat_inflight", 0), int(d.get("idle_s", 999999)))
except Exception: print(0, 999999)')
  pid=\$(systemctl --user show -p MainPID --value $UNIT)
  # A child is a podman-exec send for the whole Alice turn. Python's
  # multiprocessing resource_tracker (started when the voice models load)
  # lives as long as the service and is not work in flight.
  kids=0; [ "\$pid" != 0 ] && kids=\$(pgrep -a -P "\$pid" | grep -Evc 'multiprocessing.resource_tracker|backend.reading.voice|backend.diarize' || true)
  [ "\$inflight" = 0 ] && [ "\$kids" = 0 ] && [ "\$idle" -ge ${QUIET_S:-60} ] && break
  [ \$(date +%s) -ge \$deadline ] && { echo "✗ chat still in flight after ${WAIT_IDLE}s — not restarting"; exit 1; }
  echo "  waiting: chat_inflight=\$inflight children=\$kids idle_s=\$idle"; sleep 5
done
systemctl --user restart $UNIT
for i in \$(seq 30); do curl -sf -m 2 http://127.0.0.1:\$port/healthz >/dev/null && break; sleep 1; done
curl -sf -m 2 http://127.0.0.1:\$port/healthz >/dev/null || { echo "✗ $UNIT not healthy after restart"; journalctl --user -u $UNIT -n 30 --no-pager; exit 1; }
echo "  restarted $UNIT (port \$port)"
EOF

# ── 5. verify ────────────────────────────────────────────────────────────
hash_on_host "$WORK/new" >"$WORK/after"
if ! diff -q <(LC_ALL=C sort -k2 "$WORK/new") <(LC_ALL=C sort -k2 "$WORK/after") >/dev/null; then
  echo "✗ on-disk hash mismatch after deploy:"
  diff <(LC_ALL=C sort -k2 "$WORK/new") <(LC_ALL=C sort -k2 "$WORK/after") | sed 's/^/    /' || true
  exit 1
fi
echo "  ✓ $(wc -l <"$WORK/new") files on disk match $SHA"

# Served bytes: unauthenticated static routes vs the commit's files.
declare -A SERVED=(
  [/app.js]=apps/alice-console/frontend/app.js
  [/in_app.js]=apps/alice-console/frontend/in_app.js
  [/nav.js]=apps/alice-console/frontend/nav.js
  [/review.js]=apps/alice-console/frontend/review.js
  [/page.js]=apps/alice-console/frontend/page.js
  [/page.css]=apps/alice-console/frontend/page.css
  [/pages.js]=apps/alice-console/frontend/pages.js
  [/read_aloud.js]=apps/alice-console/frontend/read_aloud.js
  [/model_notes.js]=apps/alice-console/frontend/model_notes.js
  [/connection.js]=apps/alice-console/frontend/connection.js
  [/style.css]=apps/alice-console/frontend/style.css
  [/pi_models_form.js]=apps/alice-console/frontend/pi_models_form.js
  [/login]=apps/alice-console/frontend/login.html
  [/login.js]=apps/alice-console/frontend/login.js
  [/passkey.js]=apps/alice-console/frontend/passkey.js
  [/account.js]=apps/alice-console/frontend/account.js
  [/secrets.js]=apps/alice-console/frontend/secrets.js
  [/push.js]=apps/alice-console/frontend/push.js
  [/sw.js]=apps/alice-console/frontend/sw.js
  [/voice_config.js]=apps/alice-console/frontend/voice_config.js
  [/inference_cache.js]=apps/alice-console/frontend/inference_cache.js
  [/inference_cache.css]=apps/alice-console/frontend/inference_cache.css
  [/shared/alice-chat/alice-chat.js]=web_components/alice_chat/src/alice-chat.js
  [/shared/alice-chat/chat-helpers.js]=web_components/alice_chat/src/chat-helpers.js
  [/shared/alice-chat/turn-machine.js]=web_components/alice_chat/src/turn-machine.js
  [/shared/alice-chat/listening-sounds.js]=web_components/alice_chat/src/listening-sounds.js
  [/shared/alice-chat/conversation-line.js]=web_components/alice_chat/src/conversation-line.js
  [/shared/alice-chat/as-said.js]=web_components/alice_chat/src/as-said.js
  [/shared/alice-chat/lightbox.js]=web_components/alice_chat/src/lightbox.js
  [/manifest.webmanifest]=apps/alice-console/frontend/manifest.webmanifest
  [/apple-touch-icon.png]=apps/alice-console/frontend/icons/apple-touch-icon.png
  [/icons/icon-192.png]=apps/alice-console/frontend/icons/icon-192.png
  [/icons/icon-512.png]=apps/alice-console/frontend/icons/icon-512.png
  [/icons/icon-maskable-512.png]=apps/alice-console/frontend/icons/icon-maskable-512.png
)
# Pages carry ?v=<sha256[:12]> on their asset URLs (cache busting): strip
# them for the byte compare; each version is checked against the commit below.
FAIL=0
for url in "${!SERVED[@]}"; do
  want="$(git show "$SHA:${SERVED[$url]}" | sha256sum | cut -c1-64)"
  got="$(remote <<EOF
port=\$(sed -n 's/^ALICE_CONSOLE_PORT=//p' $CONF/console.env | tail -1); port=\${port:-8089}
curl -sf -m 5 http://127.0.0.1:\$port$url | sed -E 's/\\?v=[0-9a-f]{12}"/"/g' | sha256sum | cut -c1-64
EOF
)"
  if [[ "$want" == "$got" ]]; then echo "  ✓ served $url ${want:0:12}"; else echo "  ✗ served $url want ${want:0:12} got ${got:0:12}"; FAIL=1; fi
done
# The ?v= the login page hands out must be the commit's bytes of each asset.
login_vers="$(remote <<EOF
port=\$(sed -n 's/^ALICE_CONSOLE_PORT=//p' $CONF/console.env | tail -1); port=\${port:-8089}
curl -sf -m 5 http://127.0.0.1:\$port/login | grep -oE '"/[A-Za-z0-9_./-]+\\.(js|css)\\?v=[0-9a-f]{12}"' | tr -d '"'
EOF
)"
[[ -n "$login_vers" ]] || { echo "  ✗ /login has no versioned asset URLs"; FAIL=1; }
for uv in $login_vers; do
  u="${uv%%\?v=*}"; v="${uv##*\?v=}"
  f="apps/alice-console/frontend/${u#/}"
  [[ "$u" == /shared/alice-chat/* ]] && f="web_components/alice_chat/src/${u#/shared/alice-chat/}"
  w="$(git show "$SHA:$f" | sha256sum | cut -c1-12)"
  if [[ "$w" == "$v" ]]; then echo "  ✓ /login → $u?v=$v"; else echo "  ✗ /login → $u?v=$v want $w"; FAIL=1; fi
done
[[ "$FAIL" == 0 ]] || exit 1
remote <<<"printf '%s\n' $SHA > $MARKER"
echo "✓ $HOST running alice-console @ $SHA"
