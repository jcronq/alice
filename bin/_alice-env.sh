# Shared compose-env setup for Alice's orchestration scripts.
#
# Source this file from any script that runs `docker compose` against
# sandbox/docker-compose.yml. Caller must set ALICE_ROOT to the repo
# root (typically: ALICE_ROOT="$(cd "$(dirname "$0")/.." && pwd)").
#
# Why this exists: alice-up and alice-deploy both need to export the
# same set of env vars (USER_ID, GROUP_ID, ALICE_REPO, ALICE_MIND,
# ALICE_TOOLS) so the compose file's bind mounts resolve to the same
# host paths. Inlining the exports in each script means a third
# orchestration entry point can silently disagree, and a deploy can
# remount the worker onto stub directories docker creates on first
# run — disconnected from the live state. (See issue #2.)
#
# Sourced files don't have their own shebang; intentional.

if [ -z "${ALICE_ROOT:-}" ]; then
    echo "_alice-env.sh: caller must set ALICE_ROOT before sourcing" >&2
    return 1 2>/dev/null || exit 1
fi

# Docker came while this person was signed in: every window they open has the
# right to use it only from the next login on, and until then all commands end in
# "permission denied". `sg` gives it to this one command, as in install.sh.
# Only for a script that was started itself, and only once.
if [ -z "${ALICE_IN_DOCKER_GROUP:-}" ] && [ -n "${BASH_SOURCE[1]:-}" ] && [ "${BASH_SOURCE[1]}" = "$0" ] \
   && command -v sg >/dev/null 2>&1; then
    case " $(id -nG) " in
        *" docker "*) ;;
        *)
            case " $(id -nG "$(id -un)" 2>/dev/null) " in
                *" docker "*)
                    # In single quotes, which every shell reads alike. %q writes $'...' for a line
                    # break, a tab or an accent, and sg hands the line to a plain sh.
                    for_sh() { local a q="'\\''"; for a in "$@"; do printf "'%s' " "${a//\'/$q}"; done; }
                    # Files and containers keep the person's own group.
                    export ALICE_IN_DOCKER_GROUP=1 GROUP_ID="${GROUP_ID:-$(id -g)}"
                    exec sg docker -c "$(for_sh "$0" "$@")"
                    ;;
            esac
            ;;
    esac
fi

# Container's alice user matches the host invoker. Mounts inherit
# host permissions, so without this Alice (uid 1000) can't write to
# bind-mounted host directories.
export USER_ID="${USER_ID:-$(id -u)}"
export GROUP_ID="${GROUP_ID:-$(id -g)}"

# Bind the alice repo from wherever this script lives, so the worker's
# /home/alice/alice mount points at *this* checkout — no matter if it's
# ~/alice, ~/dev/alice, or somewhere else entirely.
export ALICE_REPO="${ALICE_REPO:-$ALICE_ROOT}"

# Mind + tools live under <repo>/data/ by default (gitignored as a whole).
# Mind is its own git repo; tools is just a directory of scripts.
# Override either env var to put them elsewhere.
export ALICE_MIND="${ALICE_MIND:-$ALICE_ROOT/data/alice-mind}"
export ALICE_TOOLS="${ALICE_TOOLS:-$ALICE_ROOT/data/alice-tools}"

# WebSocket gateway transport (issue #430). Token-authenticated
# WebSocket front for the CLI session protocol so off-host clients
# (iOS app, browser tools) can talk to Alice without docker exec.
# Disabled unless ALICE_WS_GATEWAY_TOKEN is set in alice.env. Pick a
# strong shared secret — anything fronting it (Cloudflare Tunnel,
# Tailscale, reverse proxy) terminates TLS, but the bearer is what
# Alice actually checks at the upgrade.
#
# Example alice.env entries (uncommented to enable):
#   # ALICE_WS_GATEWAY_TOKEN=<paste-a-long-random-secret-here>
#   # ALICE_WS_GATEWAY_PORT=8765
#   # ALICE_WS_GATEWAY_HOST=0.0.0.0
#   # ALICE_WS_GATEWAY_PATH=/cli
#
# Once set, `bin/alice-up` reports the gateway state in its startup
# banner; the daemon binds at ALICE_WS_GATEWAY_PORT on the configured
# host inside the container and docker-compose publishes the same
# port to the host.

# Name of the single sandbox container. Matches `container_name:` in
# sandbox/docker-compose.yml. Single-container shape (EKS Phase 2,
# #160) collapsed the legacy alice-daemon + alice-worker-{blue,green}
# trio into one `alice` container; the orchestration scripts target
# this name. Overridable for ops that want a non-default install
# (e.g. running two sandboxes side-by-side under different names).
export ALICE_CONTAINER="${ALICE_CONTAINER:-alice}"
# Host dir holding the binaries compose bind-mounts over the image's
# broken copies (signal-cli, the SDK's bundled claude). Populated by
# bin/alice-hotswap-sync; see sandbox/docker-compose.hotswap.yml.
export ALICE_HOTSWAP_DIR="${ALICE_HOTSWAP_DIR:-$HOME/.local/state/alice/hotswap}"
# Hot-swaps are in use only where both files were staged on purpose. A new
# install uses the binaries in its own freshly built image. A `disabled`
# marker (written by alice-update after it builds a new image) turns them off.
if [ -f "$ALICE_HOTSWAP_DIR/signal-cli" ] && [ -f "$ALICE_HOTSWAP_DIR/claude" ] \
   && [ ! -e "$ALICE_HOTSWAP_DIR/disabled" ]; then
    export ALICE_HOTSWAP_ACTIVE=1
else
    export ALICE_HOTSWAP_ACTIVE=0
fi

# Source alice.env so any secrets the user keeps there (CLAUDE_*,
# ANTHROPIC_*, GH_TOKEN, etc.) are visible to compose's variable
# interpolation. The compose file only consumes the keys it explicitly
# references via ${VAR:-default}; unreferenced vars are inert. Done
# after the ALICE_* exports above so the file can override container
# paths if the operator chooses, without us caring how. Missing file
# is fine — install.sh hasn't run yet on a fresh checkout.
_alice_env_file="${ALICE_CONFIG:-$HOME/.config/alice/alice.env}"
if [ -f "$_alice_env_file" ]; then
    set -a
    # shellcheck disable=SC1090
    . "$_alice_env_file"
    set +a
fi
unset _alice_env_file

# ALICE_PORTS=local: the ports without a sign-in of their own (viewer 7777, Signal
# 8080, status page 8095, models 4000) answer on this computer only. Unset: on every
# network, as before 0.44.
if [ "${ALICE_PORTS:-}" = local ]; then
    export ALICE_PORTS_PREFIX="127.0.0.1:" ALICE_STATUS_PREFIX="127.0.0.1:"
fi
# Written by `alice-app on` where there was no status page before: the app needs
# one, and that must not open a port on the network.
if [ "${ALICE_STATUS_PORT:-}" = local ]; then
    export ALICE_STATUS_PREFIX="127.0.0.1:"
fi

# Compose file stack. The base file always applies; the personal override
# (compose's auto-loaded second file) is included when present so we
# don't lose it by setting COMPOSE_FILE explicitly. docker-compose.gpu.yml
# stacks on top when the host has the nvidia runtime registered —
# embedder needs CUDA when /state/sci-env is installed, but most hosts
# reach the embedder over HTTP via ALICE_EMBED_URL and shouldn't pin
# `runtime: nvidia` (compose v2 rejects unknown runtimes hard, which
# breaks deploy on AMD or CPU-only boxes).
#
# Operator can short-circuit by exporting COMPOSE_FILE before invoking
# alice-up / alice-deploy.
if [ -z "${COMPOSE_FILE:-}" ]; then
    _compose_files="$ALICE_ROOT/sandbox/docker-compose.yml"
    if [ -f "$ALICE_ROOT/sandbox/docker-compose.override.yml" ]; then
        _compose_files="$_compose_files:$ALICE_ROOT/sandbox/docker-compose.override.yml"
    fi
    if [ "$ALICE_HOTSWAP_ACTIVE" = 1 ]; then
        _compose_files="$_compose_files:$ALICE_ROOT/sandbox/docker-compose.hotswap.yml"
    fi
    if [ "${ALICE_APP:-}" = on ] && [ -f "$ALICE_ROOT/sandbox/docker-compose.app.yml" ]; then
        _compose_files="$_compose_files:$ALICE_ROOT/sandbox/docker-compose.app.yml"
    fi
    if [ "${SIGNAL_CALLS:-0}" = 1 ]; then
        _compose_files="$_compose_files:$ALICE_ROOT/sandbox/docker-compose.calls.yml"
    fi
    if command -v docker >/dev/null 2>&1 \
       && docker info --format '{{json .Runtimes}}' 2>/dev/null \
            | grep -q '"nvidia"'; then
        _compose_files="$_compose_files:$ALICE_ROOT/sandbox/docker-compose.gpu.yml"
    fi
    export COMPOSE_FILE="$_compose_files"
    unset _compose_files
fi
