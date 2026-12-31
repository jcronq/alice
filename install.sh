#!/usr/bin/env bash
# Alice — interactive installer.
#
# Walks a fresh clone to a working CLI session in one pass. Idempotent:
# safe to re-run; skips steps that are already done. Read each section's
# header to know what's about to change on your machine.
#
# Usage:
#     ./install.sh                  the few questions everybody has to answer
#     ./install.sh --all-options    also those for other agents (A2A)
#
# On a computer with nothing on it, get-alice.sh fetches this and starts it.

set -euo pipefail

ALICE_ROOT="$(cd "$(dirname "$0")" && pwd)"
ENV_FILE="$HOME/.config/alice/alice.env"

# ---- output helpers --------------------------------------------------------

if [ -t 1 ]; then
    BOLD=$'\033[1m'; DIM=$'\033[2m'; RESET=$'\033[0m'
    GREEN=$'\033[32m'; YELLOW=$'\033[33m'; RED=$'\033[31m'
else
    BOLD=""; DIM=""; RESET=""; GREEN=""; YELLOW=""; RED=""
fi

step()   { printf "\n%s==> %s%s\n" "$BOLD" "$*" "$RESET"; }
info()   { printf "    %s\n" "$*"; }
ok()     { printf "    %s✓%s %s\n" "$GREEN" "$RESET" "$*"; }
warn()   { printf "    %s!%s %s\n" "$YELLOW" "$RESET" "$*"; }
fail()   { printf "\n%s✗ %s%s\n" "$RED" "$*" "$RESET"; exit 1; }
ask()    {
    # ask PROMPT [DEFAULT]
    local reply default="${2:-}"
    if [ -n "$default" ]; then
        read -r -p "    $1 [$default]: " reply
    else
        read -r -p "    $1: " reply
    fi
    printf '%s' "${reply:-$default}"
}
confirm() {
    # confirm PROMPT [DEFAULT y|n]
    local default="${2:-y}"
    local reply
    read -r -p "    $1 [$default]: " reply
    reply="${reply:-$default}"
    case "$reply" in y|Y|yes|YES) return 0 ;; *) return 1 ;; esac
}

ALL_OPTIONS=0
[ "${1:-}" != --all-options ] || ALL_OPTIONS=1

# ---- 1. prerequisites ------------------------------------------------------

step "Checking prerequisites"

# Ubuntu and Debian: get Docker from the system's own packages, and carry on in
# the same window. Elsewhere we say what is missing.
install_docker() {
    local packages=(docker.io docker-compose-v2 docker-buildx git curl python3)
    # shellcheck disable=SC1091
    [ "$(. /etc/os-release && echo "$ID")" = ubuntu ] || packages=(docker.io docker-compose docker-buildx git curl python3)
    info "Alice runs in Docker, which isn't installed yet. It comes from your"
    info "system's own packages. Your computer asks for your password for this"
    info "(you don't see it while you type)."
    confirm "Install Docker now?" "y" || fail "Alice needs Docker. Re-run ./install.sh when you want to go on."
    sudo apt-get update -qq || fail "The package list could not be loaded. Is this computer online?"
    sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "${packages[@]}" >/dev/null \
        || fail "Docker could not be installed. See https://docs.docker.com/engine/install/"
    sudo systemctl enable --now docker >/dev/null 2>&1 || true
    ok "Docker installed"
}

have_compose() { docker compose version >/dev/null 2>&1; }

if [ "$(uname -s)" = Linux ] && command -v apt-get >/dev/null 2>&1 && command -v sudo >/dev/null 2>&1 \
   && { ! command -v docker >/dev/null 2>&1 || ! have_compose; }; then
    install_docker
fi
# Being allowed to use Docker counts from the next login. Until then, go on in a
# shell that already has it.
if command -v docker >/dev/null 2>&1 && ! docker info >/dev/null 2>&1 && [ "$(uname -s)" = Linux ] \
   && getent group docker >/dev/null && [ -z "${ALICE_INSTALL_IN_GROUP:-}" ] \
   && ! id -nG | tr ' ' '\n' | grep -qx docker; then
    me="$(id -un)"
    if ! id -nG "$me" | tr ' ' '\n' | grep -qx docker; then
        info "Your user isn't allowed to use Docker yet. Whoever may use it can do"
        info "anything on this computer, so this is for the computer's owner."
        confirm "Allow it for $me?" "y" || fail "Alice needs it. Re-run ./install.sh when you want to go on."
        sudo usermod -aG docker "$me" || fail "That didn't work. Ask whoever looks after this computer."
    fi
    # Ubuntu's desktop has no sg since 26.04: it is in a package of its own there.
    if ! command -v sg >/dev/null 2>&1 && command -v apt-get >/dev/null 2>&1; then
        sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq util-linux-extra >/dev/null 2>&1 || true
        hash -r
    fi
    command -v sg >/dev/null 2>&1 \
        || fail "You may use Docker from your next login on. Restart this computer, then run this again: $ALICE_ROOT/install.sh"
    # In single quotes, which every shell reads alike. %q writes $'...' for a line
    # break, a tab or an accent, and sg hands the line to a plain sh.
    for_sh() { local a q="'\\''"; for a in "$@"; do printf "'%s' " "${a//\'/$q}"; done; }
    export ALICE_INSTALL_IN_GROUP=1
    exec sg docker -c "$(for_sh "$ALICE_ROOT/install.sh" "$@")"
fi

missing=()
for tool in docker git python3; do
    command -v "$tool" >/dev/null 2>&1 || missing+=("$tool")
done
if [ ${#missing[@]} -gt 0 ]; then
    fail "Missing required tools: ${missing[*]}. Install them and re-run."
fi
ok "docker, git, python3 on PATH"

if ! docker info >/dev/null 2>&1; then
    [ "$(uname -s)" != Linux ] || fail "Docker doesn't answer. Try: sudo systemctl start docker   Then run this again: $ALICE_ROOT/install.sh"
    fail "Docker daemon isn't reachable. Start Docker Desktop / Rancher Desktop and re-run."
fi
ok "Docker daemon reachable"

if ! docker compose version >/dev/null 2>&1; then
    fail "The Docker Compose plugin is missing. Install it (https://docs.docker.com/compose/install/) and re-run."
fi
ok "Docker Compose available"
if command -v claude >/dev/null 2>&1; then
    ok "claude CLI on PATH"
else
    info "Claude Code isn't installed here. That's fine: Alice brings her own."
fi

# ---- 1b. follow releases ---------------------------------------------------

# A fresh clone sits on master, which changes at any time. Offer the newest
# release instead; alice-update moves between releases from there.
if [ -z "${ALICE_INSTALL_CHOSE_VERSION:-}" ] && git -C "$ALICE_ROOT" symbolic-ref -q HEAD >/dev/null; then
    release="$(git -C "$ALICE_ROOT" tag --list 'v[0-9]*' --sort=-v:refname | grep -E '^v[0-9]+\.[0-9]+\.[0-9]+$' | head -n1 || true)"
    if [ -n "$release" ] && git -C "$ALICE_ROOT" cat-file -e "$release:bin/alice-update" 2>/dev/null \
       && [ "$(git -C "$ALICE_ROOT" rev-parse "$release^{commit}")" != "$(git -C "$ALICE_ROOT" rev-parse HEAD)" ] \
       && [ -z "$(git -C "$ALICE_ROOT" status --porcelain --untracked-files=no)" ]; then
        info "You have the development version, which can change at any time."
        if confirm "Use the newest release ($release) instead? Recommended." "y"; then
            git -C "$ALICE_ROOT" checkout --quiet --detach "$release"
            ok "Using $release"
            export ALICE_INSTALL_CHOSE_VERSION=1
            exec "$ALICE_ROOT/install.sh" "$@"
        fi
    elif [ -n "$release" ] && [ "$(git -C "$ALICE_ROOT" rev-parse "$release^{commit}")" = "$(git -C "$ALICE_ROOT" rev-parse HEAD)" ]; then
        git -C "$ALICE_ROOT" checkout --quiet --detach "$release"
        ok "Following releases, starting at $release"
    fi
fi

# ---- 2. mind scaffold ------------------------------------------------------

step "Setting up Alice's mind"

# A new install stays one until section 4c is through, also when it is broken off before (at the
# sign-in, say) and started again. Otherwise the second run would leave out the app.
UNFINISHED="$(dirname "$ENV_FILE")/.install-unfinished"
NEW_INSTALL=0
[ ! -e "$UNFINISHED" ] || NEW_INSTALL=1
if [ -f "$ENV_FILE" ]; then
    ok "$ENV_FILE already exists; skipping alice-init"
else
    NEW_INSTALL=1
    mkdir -p "$(dirname "$ENV_FILE")"
    touch "$UNFINISHED"
    info "Running alice-init (Signal off; CLI-only by default)..."
    ALICE_INSTALLER=1 "$ALICE_ROOT/bin/alice-init" --yes
fi

ALICE_MIND_DIR="$(. "$ALICE_ROOT/bin/_alice-env.sh" >/dev/null 2>&1; printf '%s' "$ALICE_MIND")"

# Source whatever's in alice.env so we can branch on it. Don't fail if a
# blank line / comment confuses set -a; just read what we need.
set -a
# shellcheck disable=SC1090
source "$ENV_FILE" 2>/dev/null || true
set +a

# ---- 3. Claude authentication ---------------------------------------------

step "Setting up Claude authentication"

oauth_in_env="${CLAUDE_CODE_OAUTH_TOKEN:-}"
api_base_in_env="${ANTHROPIC_BASE_URL:-}"
api_key_in_env="${ANTHROPIC_API_KEY:-}"
pi_mode_in_env="${ALICE_AUTH_MODE:-}"

write_var_to_env() {
    # write_var_to_env KEY VALUE — upsert KEY=VALUE in alice.env (line-replace,
    # appending if absent). Used for the auth vars in either mode.
    local key="$1" value="$2"
    python3 - "$ENV_FILE" "$key" "$value" <<'PY'
import sys, pathlib
path, key, value = sys.argv[1], sys.argv[2], sys.argv[3]
p = pathlib.Path(path)
text = p.read_text() if p.exists() else ""
prefix = f"{key}="
out, replaced = [], False
for line in text.splitlines():
    if line.startswith(prefix):
        out.append(f"{prefix}{value}")
        replaced = True
    else:
        out.append(line)
if not replaced:
    out.append(f"{prefix}{value}")
p.write_text("\n".join(out).rstrip("\n") + "\n")
PY
    chmod 600 "$ENV_FILE"
}

mint_token() {
    # Print a freshly-minted long-lived OAuth token to stdout.
    # Returns non-zero if capture fails (caller falls back to manual paste).

    # 1. Prefer a non-interactive output flag if claude setup-token grows one.
    if claude setup-token --help 2>&1 | grep -qE -- '--print|--json|--output'; then
        local out
        out=$(claude setup-token --print 2>&1 || true)
        local tok
        tok=$(printf '%s' "$out" | grep -oE 'sk-ant-oat01-[A-Za-z0-9_-]+' | tail -1)
        if [ -n "$tok" ]; then
            printf '%s' "$tok"
            return 0
        fi
    fi

    # 2. Fall back to PTY capture: setup-token wants a real terminal
    #    (browser launch + interactive wait), so we can't just pipe stdout.
    local logfile
    logfile=$(mktemp -t alice-tok.XXXXXX) || return 1
    chmod 600 "$logfile"
    # shellcheck disable=SC2064
    trap "shred -u '$logfile' 2>/dev/null || rm -f '$logfile'" EXIT

    # Redirect script's display output to the terminal, not to mint_token's
    # stdout — otherwise command substitution would slurp the whole session
    # and the user would see nothing. `|| true` is critical: if claude
    # setup-token (or script itself) exits non-zero, set -e would otherwise
    # abort mint_token before the python extractor runs.
    printf '%s\n' "    Opening browser. Sign in, then come back here." >/dev/tty
    if [ "$(uname -s)" = "Darwin" ]; then
        script -q "$logfile" claude setup-token >/dev/tty 2>&1 || true
    else
        script -q -c "claude setup-token" "$logfile" >/dev/tty 2>&1 || true
    fi

    # Tokens can be longer than the terminal width; claude setup-token
    # emits a real \n at the wrap point. A naive grep stops there and
    # gives back half a token (silent corruption — Anthropic later
    # rejects it as "Invalid bearer token"). Read the raw stream, strip
    # ANSI, find the last sk-ant-oat01- occurrence, then walk forward
    # joining whitespace-separated continuations until a blank line.
    # set -e would abort mint_token if python exits non-zero, killing the
    # diagnostic block below. Force-tolerate failure here.
    local tok
    tok=$(python3 - "$logfile" <<'PY' || true
import re, sys, pathlib
# read_text() does universal-newline translation (\r → \n) which would
# turn the PTY's \r\x1b[1B wrap into \n\x1b[1B, and after our cursor-down
# substitution that becomes \n\n — a false blank line that truncates
# the token at the wrap. Read bytes, decode manually.
data = pathlib.Path(sys.argv[1]).read_bytes().decode("utf-8", errors="replace")
# claude setup-token uses ANSI cursor-down (CSI N B) for visual line
# breaks instead of real newlines. Convert those to newlines first so
# our blank-line stop heuristic actually has something to match.
def _cud(m):
    n = int(m.group(1) or "1")
    return "\n" * n
data = re.sub(r"\x1b\[(\d*)B", _cud, data)
# Strip remaining ANSI / CSI sequences (color, cursor-right padding, etc).
data = re.sub(r"\x1b\[[0-9;?]*[a-zA-Z]", "", data)
# CR is just column-zeroing within a line; drop it.
data = data.replace("\r", "")
i = data.rfind("sk-ant-oat01-")
if i < 0:
    sys.exit(1)
tail = data[i:]
m = re.search(r"\n[ \t]*\n", tail)                    # stop at blank line
if m:
    tail = tail[: m.start()]
candidate = re.sub(r"\s+", "", tail)                  # join wraps
m = re.match(r"sk-ant-oat01-[A-Za-z0-9_-]+", candidate)
if not m:
    sys.exit(1)
print(m.group(), end="")
PY
)

    local logsize=0
    [ -f "$logfile" ] && logsize=$(wc -c <"$logfile" | tr -d ' ')

    shred -u "$logfile" 2>/dev/null || rm -f "$logfile"
    trap - EXIT

    if [ -z "$tok" ]; then
        if [ "$logsize" = "0" ]; then
            printf '%s\n' "    auto-capture: script produced no output (browser flow may have been cancelled)" >/dev/tty
        else
            printf '%s\n' "    auto-capture: ${logsize}B captured but no sk-ant-oat01- token found" >/dev/tty
        fi
        return 1
    fi
    printf '%s' "$tok"
}

build_image() {
    docker image inspect alice:latest >/dev/null 2>&1 && return 0
    info "First Alice's image has to be built. This takes 10 to 20 minutes on a PC"
    info "and needs nothing from you."
    ( . "$ALICE_ROOT/bin/_alice-env.sh"; cd "$ALICE_ROOT/sandbox"; docker compose build alice )
}

mint_token_in_image() {
    # Without Claude Code on this computer: the one in Alice's image. It prints an
    # address to open on any device and takes the code from there. mint_token wants
    # a program called claude, so this is one.
    local bin rc=0
    bin="$(mktemp -d)"
    printf '%s\n' '#!/usr/bin/env bash' \
        'exec docker run --rm -it --user "$(id -u):$(id -g)" -e HOME=/tmp -e TERM="${TERM:-xterm}" --entrypoint claude alice:latest "$@"' \
        > "$bin/claude"
    chmod +x "$bin/claude"
    PATH="$bin:$PATH" mint_token || rc=$?
    rm -rf "$bin"
    return $rc
}

# One function per answer to "how do you pay for the model?". Each gets the
# credentials in place; config/model.yml is written afterwards if still missing.

auth_subscription() {
    local token
    token=""
    if ! command -v claude >/dev/null 2>&1; then
        info "You sign in to Claude once. A long address appears: open it on any device,"
        info "sign in there, and copy the code it shows you back to this window."
        info "If you have a token already (sk-ant-oat01-…), paste it here instead."
        token=$(ask "Token, or just Enter to sign in")
        if [ -z "$token" ]; then
            build_image
            token=$(mint_token_in_image) || token=""
        fi
        if [ -z "$token" ]; then
            info "That gave no token. On a computer with Claude Code, 'claude setup-token' prints one."
            token=$(ask "Token, or empty to stop")
        fi
        [ -z "$token" ] && fail "No token entered. Re-run ./install.sh when you have one."
        ok "Got a token: ${#token} characters"
    elif info "A browser will open. Sign in; we'll capture the token automatically." \
            && token=$(mint_token); then
        ok "Token captured: ${#token} chars, ends …${token: -8}"
        info "Compare to the token printed above — the last 8 chars should match."
    else
        info "Auto-capture didn't produce a token. Paste it manually:"
        token=$(ask "Token (sk-ant-oat01-…) or empty to abort")
        [ -z "$token" ] && fail "No token entered."
    fi
    write_var_to_env "CLAUDE_CODE_OAUTH_TOKEN" "$token"
    ok "Token written to $ENV_FILE"
    unset token
}

auth_api() {
    local api_base api_key api_auth
    info "API mode. ANTHROPIC_BASE_URL is optional — leave blank to talk to"
    info "api.anthropic.com directly; set it to your LiteLLM (or other"
    info "Anthropic-compatible) proxy URL to route through there."
    echo
    api_base="$(ask "ANTHROPIC_BASE_URL (blank = direct anthropic)" "")"
    api_key=""
    while [ -z "$api_key" ]; do
        api_key="$(ask "ANTHROPIC_API_KEY (required)")"
        [ -z "$api_key" ] && warn "Required."
    done
    api_auth="$(ask "ANTHROPIC_AUTH_TOKEN (optional bearer for proxy)" "")"

    write_var_to_env "ANTHROPIC_BASE_URL" "$api_base"
    write_var_to_env "ANTHROPIC_API_KEY" "$api_key"
    write_var_to_env "ANTHROPIC_AUTH_TOKEN" "$api_auth"
    ok "API auth written to $ENV_FILE"
    [ -n "$api_base" ] && info "Endpoint: $api_base" || info "Endpoint: (default Anthropic API)"
    unset api_base api_key api_auth
}

codex_login_or_stop() {
    # Without it the long build would end with an Alice who can't answer.
    if [ -s "$HOME/.codex/auth.json" ]; then
        ok "ChatGPT sign-in found (~/.codex/auth.json)"
        return 0
    fi
    warn "The ChatGPT sign-in is missing on this computer. Without it Alice can't answer,"
    info "so nothing is built yet. It is made with Codex, a program from OpenAI:"
    info "  1. Install it:       curl -fsSL https://chatgpt.com/codex/install.sh | sh"
    info "  2. Open a new Terminal window and sign in there:   codex login --device-auth"
    info "  3. Then start this again:   $ALICE_ROOT/install.sh"
    info "More about it: https://github.com/openai/codex"
    fail "Stopped: no ChatGPT sign-in yet. To use Claude instead, start this again and choose 1."
}

auth_pi() {
    # pi-mono: pi-coding-agent routes LLM calls to codex using the
    # user's ChatGPT subscription. Codex owns the auth (minted via
    # `codex login --device-auth` on this host); nothing goes into
    # alice.env. We just confirm the codex creds are in place and
    # point the user at config/model.yml for the harness selection.
    codex_login_or_stop
    info "No Anthropic auth written — pi-mono uses your ChatGPT subscription."
    info "The models are listed in your mind's config/model.yml."
    # Marker so re-runs short-circuit instead of re-prompting the
    # auth menu every time. Nothing in the runtime reads
    # ALICE_AUTH_MODE today; it is an installer cookie.
    write_var_to_env "ALICE_AUTH_MODE" "pi"
    ok "Marked ALICE_AUTH_MODE=pi so reruns stay idempotent."
}

if [ -n "$oauth_in_env" ]; then
    ok "Subscription auth already configured (CLAUDE_CODE_OAUTH_TOKEN in alice.env)"
elif [ -n "$api_base_in_env" ] || [ -n "$api_key_in_env" ]; then
    ok "API auth already configured (ANTHROPIC_* in alice.env)"
elif [ "$pi_mode_in_env" = "pi" ]; then
    ok "Pi-mono auth already configured (ALICE_AUTH_MODE=pi in alice.env)"
    # Chosen before, but never got through: the sign-in may still be missing.
    [ "$NEW_INSTALL" = 0 ] || codex_login_or_stop
else
    cat <<EOF

    Alice's worker can authenticate to Claude three ways:

      [1] Claude subscription (default).
          A browser opens; sign in once; we capture a long-lived OAuth
          token (sk-ant-oat01-…) and write it to alice.env. Billing
          uses your Claude subscription. We do NOT use 'claude /login'
          — that token lives in the macOS Keychain (the container
          can't reach it) and refreshes don't propagate cleanly.

      [2] API key (direct or via LiteLLM proxy).
          Use a raw Anthropic API key, optionally routed through a
          LiteLLM proxy that maps to any backend. Billing follows
          whichever service the key/proxy points at.

      [3] pi (ChatGPT / Codex subscription, no Anthropic auth).
          Alice routes LLM calls through pi-coding-agent which forwards
          to codex using your ChatGPT subscription. You must have run
          'codex login --device-auth' on this host separately — the
          auth lives in ~/.codex/auth.json. Nothing is written to
          alice.env; config/model.yml selects the pi-mono harness.

EOF
    auth_mode=""
    while [ -z "$auth_mode" ]; do
        choice="$(ask "Choose [1] subscription, [2] api, or [3] pi" "1")"
        case "$choice" in
            1|sub|subscription) auth_mode="subscription" ;;
            2|api|key)          auth_mode="api" ;;
            3|pi|codex)         auth_mode="pi" ;;
            *)                  warn "Pick 1, 2, or 3." ;;
        esac
    done

    "auth_$auth_mode"

    # Only credential-writing branches need to bounce the worker. Pi
    # mode wrote no secrets, so skipping the restart avoids tearing
    # down a healthy container (and any in-flight work) for nothing.
    did_write_credentials=0
    [ "$auth_mode" = "subscription" ] && did_write_credentials=1
    [ "$auth_mode" = "api" ] && did_write_credentials=1

    # The worker daemon caches the resolved auth into os.environ at
    # startup (daemon.run() → ensure_auth_env). If the container is
    # already running with a stale value, restart it so the fresh
    # config takes effect. Only runs when credentials actually changed —
    # pi mode wrote no secrets, so skipping the restart avoids bouncing
    # a healthy container for nothing.
    if [ "$did_write_credentials" = "1" ] && \
       docker ps --format '{{.Names}}' 2>/dev/null | grep -qx alice; then
        info "Restarting Alice so she picks up the new auth…"
        docker restart alice >/dev/null
    fi
    # Re-source so the rest of the script sees the new vars.
    set -a
    # shellcheck disable=SC1090
    source "$ENV_FILE"
    set +a
fi

if [ "${ALICE_AUTH_MODE:-}" = "pi" ]; then
    model_mode=pi
elif [ -n "${ANTHROPIC_BASE_URL:-}${ANTHROPIC_API_KEY:-}" ]; then
    model_mode=api
else
    model_mode=subscription
fi
"$ALICE_ROOT/bin/_alice-model-yml.sh" "$model_mode" "$ALICE_MIND_DIR"

# ---- 4. optional Signal ----------------------------------------------------

# Not asked in a plain install: a number typed in here is no use without linking her
# to it afterwards. docs/QUICKSTART.md, "Add Signal", has all the steps.
[ "$ALL_OPTIONS" = 0 ] && [ -z "${SIGNAL_ACCOUNT:-}" ] || step "Signal transport (optional)"

if [ -n "${SIGNAL_ACCOUNT:-}" ]; then
    ok "SIGNAL_ACCOUNT already configured ($SIGNAL_ACCOUNT)"
    if [ "${SIGNAL_OUTBOUND_ONLY:-0}" != 1 ] && [ ! -e "$HOME/.local/share/signal-cli/data/$SIGNAL_ACCOUNT" ] \
       && ! grep -qsF "\"$SIGNAL_ACCOUNT\"" "$HOME/.local/share/signal-cli/data/accounts.json"; then
        warn "She isn't linked to that number yet. Everything else works without it."
        info "How to link her: docs/QUICKSTART.md, \"Add Signal\"."
    fi
elif [ "$ALL_OPTIONS" = 1 ]; then
    info "Skip this if you only want CLI / Discord. You can add it later by"
    info "editing $ENV_FILE."
    if confirm "Configure Signal now?" "n"; then
        signal_account="$(ask "SIGNAL_ACCOUNT (E.164, e.g. +15555550100; blank = no Signal)")"
        signal_account="${signal_account//[ ()-]/}"
    else
        signal_account=""
    fi
    if [ -n "$signal_account" ] && [[ ! "$signal_account" =~ ^\+[1-9][0-9]{6,14}$ ]]; then
        warn "That isn't a phone number with + and country code, so Signal stays off."
        signal_account=""
    fi
    if [ -n "$signal_account" ]; then
        allowed_senders="$(ask "ALLOWED_SENDERS (e.g. +15555551212:Alice)")"
        python3 - "$ENV_FILE" "$signal_account" "$allowed_senders" <<'PY'
import sys, pathlib
path, account, senders = sys.argv[1], sys.argv[2], sys.argv[3]
p = pathlib.Path(path)
text = p.read_text()
out = []
for line in text.splitlines():
    if line.startswith("SIGNAL_ACCOUNT="):
        out.append(f"SIGNAL_ACCOUNT={account}")
    elif line.startswith("ALLOWED_SENDERS="):
        out.append(f"ALLOWED_SENDERS={senders}")
    else:
        out.append(line)
p.write_text("\n".join(out).rstrip("\n") + "\n")
PY
        ok "Signal config written. Register the account after alice-up:"
        info "    docker exec -it -u alice alice signal-cli link -n 'Alice'"
        info "then restart her:  docker restart alice"
    fi
fi

# ---- 4b. optional A2A ------------------------------------------------------

[ "$ALL_OPTIONS" = 0 ] || step "A2A transport (optional)"

if [ "$ALL_OPTIONS" = 0 ]; then
    :  # asked with --all-options, or set it in alice.env
elif [ "${ALICE_A2A_ENABLED:-}" = "true" ] || [ "${ALICE_A2A_ENABLED:-}" = "1" ]; then
    ok "A2A already enabled (port ${ALICE_A2A_PORT:-7878})"
else
    info "Lets external Google A2A-compliant agents submit tasks to Alice"
    info "over JSON-RPC + SSE. Skip if Alice is humans-only via Signal/Discord/CLI."
    info "This opens port 7878 on your network. Say no if you're not sure."
    if confirm "Enable A2A?" "n"; then
        a2a_port="$(ask "ALICE_A2A_PORT" "7878")"
        a2a_principal="$(ask "ALICE_A2A_PRINCIPAL (display name for A2A callers)" "a2a")"
        write_var_to_env "ALICE_A2A_ENABLED" "true"
        write_var_to_env "ALICE_A2A_PORT" "$a2a_port"
        write_var_to_env "ALICE_A2A_PRINCIPAL" "$a2a_principal"
        ok "A2A config written. Endpoint inside container: http://0.0.0.0:$a2a_port/"
        info "Re-source alice.env so the rest of this script sees the new vars."
        set -a
        # shellcheck disable=SC1090
        source "$ENV_FILE"
        set +a
    fi
fi

# ---- 4c. the app -----------------------------------------------------------

# New installs have the app, and the ports without a sign-in stay on this
# computer. An install from before keeps what it has; alice-app on adds the app.
if [ "$NEW_INSTALL" = 1 ]; then
    step "Your app"
    info "You talk to Alice in the browser, on this computer and on your phone."
    full_name="$(getent passwd "$(id -un)" 2>/dev/null | cut -d: -f5 | cut -d, -f1 || true)"
    owner_name="$(ask "What should Alice call you? Your first name" "${full_name%% *}")"
    # It goes into a file that a shell reads, and into what Alice is told.
    owner_name="$(printf '%s' "$owner_name" | tr -d '"$`\\!#;&|<>(){}*?' | tr -d "'" | cut -c1-40)"
    write_var_to_env "ALICE_OWNER_NAME" "\"$owner_name\""
    python3 - "$ALICE_MIND_DIR/personae.yml" "$owner_name" <<'PY'
import json, pathlib, sys
path, name = pathlib.Path(sys.argv[1]), sys.argv[2].strip()
if name and path.is_file():
    text = path.read_text()
    path.write_text(text.replace("\n  name: Friend\n", f"\n  name: {json.dumps(name, ensure_ascii=False)}\n", 1))
PY
    write_var_to_env "ALICE_APP" "on"
    write_var_to_env "ALICE_PORTS" "local"
    # The built-in keys of the model proxy are public. These are this install's own.
    write_var_to_env "LITELLM_MASTER_KEY" "sk-$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')"
    write_var_to_env "LITELLM_UI_PASSWORD" "$(python3 -c 'import secrets; print(secrets.token_urlsafe(16))')"
    set -a
    # shellcheck disable=SC1090
    source "$ENV_FILE"
    set +a
    for rc_file in "$HOME/.bashrc" "$HOME/.zshrc"; do
        [ -f "$rc_file" ] || continue
        grep -qF "$ALICE_ROOT/bin" "$rc_file" \
            || printf '\n# Alice\nexport PATH="%s/bin:$PATH"\n' "$ALICE_ROOT" >> "$rc_file"
    done
    rm -f "$UNFINISHED"
    ok "The app is part of this install"
fi

# ---- 5. bring up the sandbox ----------------------------------------------

step "Bringing up Alice's sandbox"

if docker image inspect alice:latest >/dev/null 2>&1; then
    info "Her image is already here, this takes a few minutes."
else
    info "The first run builds Alice's image. Expect 10-20 minutes on a PC, and much"
    info "longer on a Raspberry Pi."
fi
ALICE_UP_WAIT=1 "$ALICE_ROOT/bin/alice-up"
ok "Alice is up"

# ---- 6. smoke test ---------------------------------------------------------

step "Smoke test"

offer_app() {
    [ "${ALICE_APP:-}" = on ] || return 0
    info ""
    info "The app works all the same. You can correct the key there: your picture, then"
    info "Credentials."
    "$ALICE_ROOT/bin/alice-app" code || true
}

info "Asking Alice for a one-line hello (3 minutes at most)…"
hello() {
    # Right after a restart (a new key, for example) she isn't listening yet: that is 3.
    local i
    for ((i = 0; i < 40; i++)); do
        rc=0
        reply="$("$ALICE_ROOT/bin/alice" -p "Reply with exactly: hello from alice" --timeout 180 2>&1)" || rc=$?
        [ "$rc" = 3 ] || return 0
        sleep "${ALICE_HELLO_PAUSE:-3}"
    done
}
hello

if [ $rc -ne 0 ]; then
    warn "alice -p exited with code $rc."
    info "Output:"
    printf '%s\n' "$reply" | sed 's/^/        /'
    info ""
    if printf '%s' "$reply" | grep -qiE "auth"; then
        info "Looks like an authentication error. The token in alice.env may be"
        info "invalid or the worker hasn't picked it up yet. Try:"
        info "    docker restart alice"
        info "    alice -p 'ping'"
    fi
    # Two diagnostic surfaces, in priority order:
    # - docker logs catches import-time crashes BEFORE the supervisor
    #   redirects stderr to a file (e.g. ModuleNotFoundError on a stale
    #   worker image). This is the *first* place to look on a fresh
    #   install failure.
    # - speaking.log is the structured app log; useful once the daemon
    #   has actually started but is misbehaving.
    info "First places to look:"
    info "    docker logs --tail 80 alice"
    info "    tail -F ~/.local/state/alice/worker/speaking.log"
    offer_app
    fail "Smoke test failed."
elif printf '%s' "$reply" | grep -qiE "error|authentication_failed"; then
    warn "Alice replied with an error response:"
    printf '%s\n' "$reply" | sed 's/^/        /'
    info ""
    info "Most likely: token in alice.env is invalid or expired."
    info "Logs:"
    info "    docker logs --tail 80 alice"
    info "    tail -F ~/.local/state/alice/worker/speaking.log"
    offer_app
    fail "Smoke test failed."
else
    ok "Alice replied:"
    printf '%s\n' "$reply" | sed 's/^/        /'
fi

# ---- 7. wrap up ------------------------------------------------------------

step "Install complete"

if [ "${ALICE_APP:-}" = on ]; then
    if [ "$(docker exec alice-app /opt/app-venv/bin/python -m backend.first_run state 2>/dev/null)" = done ]; then
        "$ALICE_ROOT/bin/alice-app"
    else
        "$ALICE_ROOT/bin/alice-app" code
    fi
    info "That is all. In a new terminal window these work too:"
    info "    alice            talk to her there"
    info "    alice-app        the app's addresses"
    info "    alice-app code   a new code for the first sign-in"
    info "    alice-update     move to a newer version"
    info "    alice-down       stop her; alice-up starts her again"
    exit 0
fi

cat <<EOF

    Talk to Alice:
        $ALICE_ROOT/bin/alice                  # interactive
        $ALICE_ROOT/bin/alice -p "what's up"   # one-shot

    Add the wrappers to your PATH (persist in your shell rc):
        export PATH="$ALICE_ROOT/bin:\$PATH"

    Watch logs:
        tail -F ~/.local/state/alice/worker/speaking-stderr.log
        tail -F ~/.local/state/alice/worker/speaking.log
        tail -F ~/.local/state/alice/worker/thinking.log

    Viewer (read-only introspection UI):
        http://localhost:7777

    Update to a newer release:
        $ALICE_ROOT/bin/alice-update

    Tear down:
        $ALICE_ROOT/bin/alice-down              # stop, keep state
        $ALICE_ROOT/bin/alice-down --rm         # stop and remove containers

EOF
