#!/bin/sh
# Alice container HEALTHCHECK — invoked by the Dockerfile HEALTHCHECK CMD.
#
# Readiness = viewer responding (when enabled) AND speaking + thinking
# heartbeats fresh. Docker honors only one HEALTHCHECK per image, so the
# probes combine here:
#
#   - viewer /healthz returns 2xx (cheapest visible signal that the pod is
#     up). SKIPPED when model.yml sets `viewer.enabled: false` — the viewer's
#     run() gate (src/viewer/main.py `_viewer_disabled`) exits 0 and nothing
#     binds :7777, so probing it would pin the container `unhealthy` forever.
#     Missing file / missing key / unparseable YAML / non-bool value all mean
#     "enabled" (mirrors the viewer's own fall-through), so a half-edited
#     model.yml can't silently drop the viewer leg.
#   - $ALICE_STATE/speaking-alive mtime within the last 300s. Speaking's
#     event-loop tick (SurfaceWatcher._run, 5s cadence) refreshes this
#     regardless of inbound traffic, so a wedged turn shows up as a stuck
#     mtime within ~6 min even when no Signal / surface activity is in flight.
#   - $ALICE_STATE/thinking-alive mtime within the last 600s. Thinking
#     touches this at the start of each wake (5-min cadence) before any
#     model call, so a wedged wake or stuck claude CLI subprocess is caught
#     within ~10 min. With thinking switched off, alice-thinker's loop touches
#     it each minute instead: off is healthy, a dead loop isn't.
#
# `2>/dev/null || echo 0` makes the staleness test FAIL (not error) when the
# liveness file doesn't exist yet — we want a stuck mtime to trip the probe,
# not a missing file to mask it. No try/except wrappers around the producer-
# side touches either: if the FS is read-only or the dir is missing, the
# probe SHOULD fire. Triggered by the 2026-05-28 hang (force-killed after
# orphaned claude/ssh processes had been stuck since 08:43 EDT — speaking +
# viewer both hung but the viewer-only HEALTHCHECK reported healthy); 9 such
# incidents from 2026-04-26 through 2026-05-28. See EKS Phase 2 design §2.
#
# /healthz (added 2026-05-28, #424) is a no-I/O liveness route: returns
# "ok" without touching the vault, so the probe is bounded by uvicorn
# scheduling rather than virtiofs cold-cache latency.
#
# ALICE_MIND / ALICE_STATE / ALICE_VIEWER_PORT are the container's existing
# env (sandbox/docker-compose.yml); the defaults match it.

MIND="${ALICE_MIND:-/home/alice/alice-mind}"
STATE="${ALICE_STATE:-/state/worker}"
PORT="${ALICE_VIEWER_PORT:-7777}"

PY=/opt/alice-venv/bin/python
[ -x "$PY" ] || PY=python3

# Prints "0" only when viewer.enabled is literally `false`; anything else
# (including any error) prints "1".
viewer_enabled() {
    "$PY" - "$MIND/config/model.yml" 2>/dev/null <<'EOF' || echo 1
import sys
try:
    import yaml
    with open(sys.argv[1]) as f:
        v = (yaml.safe_load(f) or {}).get("viewer") or {}
    print("0" if v.get("enabled", True) is False else "1")
except Exception:
    print("1")
EOF
}

# Says which ones are missing, in one line; bin/alice-up shows it.
missing=
if [ "$(viewer_enabled)" != "0" ]; then
    curl -sf "http://127.0.0.1:${PORT}/healthz" >/dev/null 2>&1 || missing="viewer"
fi

now=$(date +%s)
test $((now - $(stat -c %Y "$STATE/speaking-alive" 2>/dev/null || echo 0))) -lt 300 || missing="$missing speaking"
test $((now - $(stat -c %Y "$STATE/thinking-alive" 2>/dev/null || echo 0))) -lt 600 || missing="$missing thinking"
[ -n "$missing" ] || exit 0
echo "missing:" $missing
exit 1
