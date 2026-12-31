# libsignal JNI for arm64. signal-cli's JVM tarball (the only arm64 build
# upstream ships) bundles libsignal-client natives for x86_64 Linux only, so
# on aarch64 it dies with "no signal_jni in java.library.path". Build the
# matching libsignal_jni.so from source here and copy it into base.
# LIBSIGNAL_VERSION MUST equal the libsignal-client-<ver>.jar bundled in the
# signal-cli release (check /opt/signal-cli-*/lib after a SIGNAL_CLI_VERSION
# bump: 0.14.5 -> 0.94.4). amd64 uses the GraalVM native build, which carries
# its own natives, so this stage is a no-op there (empty /out).
FROM debian:trixie-slim AS libsignal-jni
ARG LIBSIGNAL_VERSION=0.94.4
ARG TARGETARCH
ENV DEBIAN_FRONTEND=noninteractive
RUN mkdir /out \
    && if [ "${TARGETARCH}" = "arm64" ]; then \
         apt-get update && apt-get install -y --no-install-recommends \
             ca-certificates curl git build-essential clang libclang-dev cmake \
             protobuf-compiler libprotobuf-dev pkg-config \
         && rm -rf /var/lib/apt/lists/* \
         && curl -fsSL https://sh.rustup.rs | sh -s -- -y --profile minimal --default-toolchain none \
         && export PATH=/root/.cargo/bin:$PATH \
         && git clone --depth 1 --branch "v${LIBSIGNAL_VERSION}" https://github.com/signalapp/libsignal /src \
         && cd /src && cargo build --release -p libsignal-jni \
         && cp target/release/libsignal_jni.so /out/ \
         && rm -rf /src /root/.cargo /root/.rustup; \
       fi

FROM debian:trixie-slim AS base

# Single-container fold of sandbox/worker/Dockerfile + sandbox/daemon/Dockerfile
# + sandbox/viewer/Dockerfile (issue #152 / EKS Phase 2 §1). The three legacy
# Dockerfiles stay in place until the docker-compose / alice-deploy cutover
# lands; this image is additive scaffolding for now.
#
# Phase 2 plugin architecture (PR thread "Generic plugin loader"):
# the build is two stages — `base` (shared deps) and `main` (the alice
# application image). Plugin lobes (cozylobe and any future siblings)
# are no longer hardcoded as a Dockerfile stage; they're declared in
# `config/plugins.yaml` and installed by `sandbox/scripts/install-plugins.sh`
# as a RUN step in `main`. The script pip-installs each declared plugin
# into /opt/alice-venv and copies its s6 service dirs from
# `<site-packages>/<pkg>/s6/<svc>/` into `/etc/s6-overlay/s6-rc.d/`.
# Adding a new lobe is a separate-repo + manifest-entry change with no
# Dockerfile edits. Build-time opt-out: `--build-arg INSTALL_PLUGINS=false`
# skips the install step and produces a plugin-free image. Runtime
# opt-out lives in each plugin's own run script (e.g.
# `ALICE_COZYLOBE_ENABLED=false`).
#
# Layer order in base is least-churning → most-churning so warm rebuilds touch
# only the top layers: base → OS deps → signal-cli → node globals → python venv
# → s6 overlay → user/dirs → worker tools → app scripts.  Per-stage layers
# (s6 tree, env, healthcheck, expose) come after the shared base.

ARG USER_ID=1000
ARG GROUP_ID=1000
ARG SIGNAL_CLI_VERSION=0.14.5
ARG S6_OVERLAY_VERSION=3.2.2.0
ARG TARGETARCH

ENV DEBIAN_FRONTEND=noninteractive
ENV LANG=C.UTF-8
ENV NODE_MAJOR=24

# OS apt deps — union of worker + daemon + viewer needs. Worker is the
# superset on non-Java packages; daemon contributes openjdk-25 on arm64 only
# (added inline in the signal-cli layer below to keep this layer arch-agnostic).
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates curl gnupg git openssh-client jq less xz-utils \
        ripgrep fd-find tini procps util-linux python3 python3-venv python3-pip \
        inotify-tools logrotate poppler-utils python3-yaml libatomic1 \
    && install -d /etc/apt/keyrings \
    && curl -fsSL https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key | gpg --dearmor -o /etc/apt/keyrings/nodesource.gpg \
    && echo "deb [signed-by=/etc/apt/keyrings/nodesource.gpg] https://deb.nodesource.com/node_${NODE_MAJOR}.x nodistro main" > /etc/apt/sources.list.d/nodesource.list \
    && curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg | dd of=/etc/apt/keyrings/githubcli-archive-keyring.gpg \
    && chmod go+r /etc/apt/keyrings/githubcli-archive-keyring.gpg \
    && echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" > /etc/apt/sources.list.d/github-cli.list \
    && apt-get update && apt-get install -y --no-install-recommends nodejs gh \
    && rm -rf /var/lib/apt/lists/*

# signal-cli — arch-branched, folded from sandbox/daemon/Dockerfile:21-36.
# amd64 uses the GraalVM native build (no JVM in the image). arm64 has no
# native build upstream, so install OpenJDK 25 from trixie main and use the
# JRE-based tarball. (signal-cli 0.14.x targets JavaVersion.VERSION_25; lower
# JDKs hit UnsupportedClassVersionError at load.)
RUN apt-get update \
    && case "${TARGETARCH}" in \
         amd64) \
             curl -fsSL "https://github.com/AsamK/signal-cli/releases/download/v${SIGNAL_CLI_VERSION}/signal-cli-${SIGNAL_CLI_VERSION}-Linux-native.tar.gz" \
                 | tar -xz -C /usr/local/bin \
             && chmod +x /usr/local/bin/signal-cli \
             ;; \
         arm64) \
             apt-get install -y --no-install-recommends openjdk-25-jre-headless \
             && curl -fsSL "https://github.com/AsamK/signal-cli/releases/download/v${SIGNAL_CLI_VERSION}/signal-cli-${SIGNAL_CLI_VERSION}.tar.gz" \
                 | tar -xz -C /opt \
             && ln -s /opt/signal-cli-${SIGNAL_CLI_VERSION}/bin/signal-cli /usr/local/bin/signal-cli \
             ;; \
         *) echo "Unsupported TARGETARCH: ${TARGETARCH}" >&2; exit 1 ;; \
       esac \
    && rm -rf /var/lib/apt/lists/*

# arm64 only (empty on amd64): libsignal_jni.so on the default JVM
# java.library.path so signal-cli can load it.
COPY --from=libsignal-jni /out/ /usr/lib/jni/

# Its install step loads the program itself; when that hiccups, try again instead of
# losing the whole build.
RUN for i in 1 2 3 4; do npm install -g @anthropic-ai/claude-code@latest && claude --version && exit 0; sleep $((i * 10)); done; exit 1

# pi-coding-agent — drives the PiKernel (Codex / OpenAI subscription
# routing) when model.yml routes a hemisphere through `backend: pi`.
# Pinned: PiKernel depends on its JSON events and extension API. To move
# the pin, run tests/test_tool_bridge.py with PI_TEST_BIN pointing at the
# new version; those tests drive the real program.
RUN for i in 1 2 3 4; do npm install -g @earendil-works/pi-coding-agent@1.11.0 && exit 0; sleep $((i * 10)); done; exit 1

# Single venv with the union of worker + viewer pip deps. Worker contributes
# the agent kernel + speaking/thinking deps; viewer contributes fastapi /
# uvicorn / sse-starlette. claude-agent-sdk + httpx + jinja2 are shared and
# listed once. ~30 MB extra over the worker-only image — accepted, single
# venv. Debian marks system pip as externally-managed; a venv isolates cleanly.
# mcp stays below 2: the newer one has no `request_handlers`, which the tools of
# every turn on pi go through (src/kernels/tool_bridge.py), and claude-agent-sdk
# would take it. The same limit is in pyproject.toml.
RUN python3 -m venv /opt/alice-venv \
    && /opt/alice-venv/bin/pip install --no-cache-dir --upgrade pip \
    && /opt/alice-venv/bin/pip install --no-cache-dir \
        'claude-agent-sdk>=0.1.66' \
        'mcp>=1.23,<2' \
        'httpx>=0.28.1' \
        'mistune>=3.0' \
        'pyyaml>=6.0' \
        'discord.py>=2.4' \
        'a2a-sdk[http-server]>=1.0.2' \
        'cryptography>=42' \
        'jinja2>=3.1' \
        'fastapi>=0.115' \
        'uvicorn[standard]>=0.30' \
        'sse-starlette>=2.0' \
        'scipy>=1.11'

# s6-overlay for process supervision. Arch-branched because the upstream
# tarball is per-arch; ADD can't expand a shell var mid-URL, so we curl.
# TARGETARCH is auto-populated by BuildKit from the host platform.
RUN case "${TARGETARCH}" in \
        amd64) S6_ARCH=x86_64 ;; \
        arm64) S6_ARCH=aarch64 ;; \
        *)     echo "Unsupported TARGETARCH: ${TARGETARCH}" >&2; exit 1 ;; \
    esac \
    && curl -fsSL "https://github.com/just-containers/s6-overlay/releases/download/v${S6_OVERLAY_VERSION}/s6-overlay-noarch.tar.xz" \
         -o /tmp/s6-noarch.tar.xz \
    && curl -fsSL "https://github.com/just-containers/s6-overlay/releases/download/v${S6_OVERLAY_VERSION}/s6-overlay-${S6_ARCH}.tar.xz" \
         -o /tmp/s6-arch.tar.xz \
    && tar -C / -Jxpf /tmp/s6-noarch.tar.xz \
    && tar -C / -Jxpf /tmp/s6-arch.tar.xz \
    && rm /tmp/s6-noarch.tar.xz /tmp/s6-arch.tar.xz

# alice user — uid/gid match the host so bind-mount ownership lines up.
# -o on both groupadd and useradd: macOS hosts commonly have GID/UID values
# that collide with stock Debian entries (e.g. GID 20 = dialout). Allowing
# non-unique IDs is fine here — we never look up alice by ID, only by name.
RUN groupadd -o -g ${GROUP_ID} alice \
    && useradd -o -m -u ${USER_ID} -g ${GROUP_ID} -s /bin/bash alice \
    && mkdir -p /home/alice/alice-mind /home/alice/alice-tools \
                /home/alice/.local/share/signal-cli \
                /state/worker /state/daemon \
    && chown -R alice:alice /home/alice /state

# What Alice's workers use to test code and to look at the pages they build.
# These were installed by hand in the running container, so every recreate lost
# them. System python3, not the alice venv: workers call plain `pytest`,
# `ruff`, `uv` and `playwright`. (python3-yaml above is for the mind's autopush
# repair scripts, which also run on the system python3, and libatomic1 for the
# Node that Playwright brings along.) The browser goes to alice's own cache,
# where Playwright looks for it. About 1.3 GB.
RUN pip3 install --break-system-packages --no-cache-dir \
        'pytest>=9.0.3' 'pytest-asyncio>=1.3.0' 'pytest-timeout>=2.4' 'pytest-xdist>=3.8' \
        'ruff>=0.6' uv playwright \
    && playwright install-deps chromium \
    && rm -rf /var/lib/apt/lists/* \
    && HOME=/home/alice runuser -u alice -- playwright install chromium

# Entrypoint + gitconfig. entrypoint.sh remains the worker entrypoint — its
# work (host-claude / host-codex auth dance + sidecar install.sh) is still
# needed in the folded image. The /host-home branch inside it is dead code
# in the single-container shape (that mount goes away in the new compose);
# kept here so this scaffold stays additive — drop it in a follow-up once
# the new docker-compose.yml lands and the legacy compose is retired.
COPY --chown=alice:alice sandbox/entrypoint.sh   /usr/local/bin/entrypoint.sh
COPY --chown=alice:alice sandbox/alice.gitconfig /home/alice/.gitconfig

# App wrappers are NOT baked into the image. They're symlinked from
# /home/alice/alice/bin/ (the bind-mounted monorepo) into /usr/local/bin/
# by entrypoint.sh at container start, so renames / module-path edits in
# the wrappers propagate to running containers without a docker rebuild.
# Issue #291: the alice_forge rename silently broke the sm-dispatcher
# because the baked-in /usr/local/bin/alice-sm-dispatcher still pointed
# at the old `sm.dispatcher` module path while the host source had
# already been updated to `alice_forge.dispatcher`.

# Make the entrypoint executable in the base layer so both derived stages
# inherit the correct mode without re-running chmod.
RUN chmod +x /usr/local/bin/entrypoint.sh

# Shared env — both `main` and `cozylobe` derive from base, so PATH, HOME,
# S6_KEEP_ENV, WORKDIR are set once here and inherited.
ENV HOME=/home/alice
# User's personal sidecars (/home/alice/alice-tools/bin) shadow built-ins.
ENV PATH=/home/alice/alice-tools/bin:/home/alice/alice/bin:/home/alice/.local/bin:/usr/local/bin:/usr/bin:/bin
ENV S6_KEEP_ENV=1

WORKDIR /home/alice/alice-mind

# ============================================================
# Stage 2: main — the alice application image.
# ============================================================
# Single application stage. Native s6 services are copied from
# `sandbox/s6/` here; plugin s6 services are installed by the
# `install-plugins.sh` RUN step below, which reads `config/plugins.yaml`
# and pip-installs each declared plugin (cozylobe, …) into the alice
# venv. The pre-Phase-2 split that carried cozylobe in its own
# `--target cozylobe` stage is retired — see the header docstring.
FROM base AS main

# Per-stage s6 copy: 17 native alice-* service dirs plus init-state-perms and signal-daemon.
# Plugin service dirs (e.g. alice-cozylobe, alice-cozylobe-reload-watcher)
# are NOT copied here — they ship inside their plugin wheels and land
# in /etc/s6-overlay/s6-rc.d/ via install-plugins.sh.
COPY sandbox/s6/alice-autopush/            /etc/s6-overlay/s6-rc.d/alice-autopush/
COPY sandbox/s6/alice-bug-fix-dispatcher/  /etc/s6-overlay/s6-rc.d/alice-bug-fix-dispatcher/
COPY sandbox/s6/alice-ci-remediation/   /etc/s6-overlay/s6-rc.d/alice-ci-remediation/
COPY sandbox/s6/alice-control/          /etc/s6-overlay/s6-rc.d/alice-control/
COPY sandbox/s6/alice-embedder/         /etc/s6-overlay/s6-rc.d/alice-embedder/
COPY sandbox/s6/alice-face-caption/     /etc/s6-overlay/s6-rc.d/alice-face-caption/
COPY sandbox/s6/alice-gh-reconciler/    /etc/s6-overlay/s6-rc.d/alice-gh-reconciler/
COPY sandbox/s6/alice-gh-state-mirror/  /etc/s6-overlay/s6-rc.d/alice-gh-state-mirror/
COPY sandbox/s6/alice-gh-watcher/       /etc/s6-overlay/s6-rc.d/alice-gh-watcher/
COPY sandbox/s6/alice-gh-poll/          /etc/s6-overlay/s6-rc.d/alice-gh-poll/
COPY sandbox/s6/alice-index-rebuild/    /etc/s6-overlay/s6-rc.d/alice-index-rebuild/
COPY sandbox/s6/alice-logrotate/        /etc/s6-overlay/s6-rc.d/alice-logrotate/
COPY sandbox/s6/alice-memory-worker/    /etc/s6-overlay/s6-rc.d/alice-memory-worker/
COPY sandbox/s6/alice-reload-watcher/   /etc/s6-overlay/s6-rc.d/alice-reload-watcher/
COPY sandbox/s6/alice-repo-autopull/    /etc/s6-overlay/s6-rc.d/alice-repo-autopull/
COPY sandbox/s6/alice-resource-sampler/ /etc/s6-overlay/s6-rc.d/alice-resource-sampler/
COPY sandbox/s6/alice-sm-dispatcher/    /etc/s6-overlay/s6-rc.d/alice-sm-dispatcher/
COPY sandbox/s6/alice-speaking/         /etc/s6-overlay/s6-rc.d/alice-speaking/
COPY sandbox/s6/alice-thinking-queue/ /etc/s6-overlay/s6-rc.d/alice-thinking-queue/
COPY sandbox/s6/alice-thinker/          /etc/s6-overlay/s6-rc.d/alice-thinker/
COPY sandbox/s6/alice-thinker-watchdog/ /etc/s6-overlay/s6-rc.d/alice-thinker-watchdog/
COPY sandbox/s6/alice-viewer/           /etc/s6-overlay/s6-rc.d/alice-viewer/
COPY sandbox/s6/init-state-perms/       /etc/s6-overlay/s6-rc.d/init-state-perms/
COPY sandbox/s6/signal-daemon/          /etc/s6-overlay/s6-rc.d/signal-daemon/
COPY sandbox/s6/signal-outbound-proxy/  /etc/s6-overlay/s6-rc.d/signal-outbound-proxy/
# Log rotation policy for alice-logrotate. Forced to 0644 in the chmod
# sweep below: logrotate ignores configs writable by group/other.
COPY sandbox/logrotate/alice-logs.conf /etc/alice/logrotate.conf

# User bundle — copy the dir itself for `type`, then enumerate the
# non-cozylobe `contents.d/` entries explicitly. Listing only services whose
# dirs we copied above keeps s6 from failing on a missing-bundle reference.
COPY sandbox/s6/user/type                                       /etc/s6-overlay/s6-rc.d/user/type
COPY sandbox/s6/user/contents.d/alice-autopush                  /etc/s6-overlay/s6-rc.d/user/contents.d/alice-autopush
COPY sandbox/s6/user/contents.d/alice-bug-fix-dispatcher        /etc/s6-overlay/s6-rc.d/user/contents.d/alice-bug-fix-dispatcher
COPY sandbox/s6/user/contents.d/alice-ci-remediation            /etc/s6-overlay/s6-rc.d/user/contents.d/alice-ci-remediation
COPY sandbox/s6/user/contents.d/alice-control                   /etc/s6-overlay/s6-rc.d/user/contents.d/alice-control
COPY sandbox/s6/user/contents.d/alice-embedder                  /etc/s6-overlay/s6-rc.d/user/contents.d/alice-embedder
COPY sandbox/s6/user/contents.d/alice-face-caption              /etc/s6-overlay/s6-rc.d/user/contents.d/alice-face-caption
COPY sandbox/s6/user/contents.d/alice-gh-reconciler             /etc/s6-overlay/s6-rc.d/user/contents.d/alice-gh-reconciler
COPY sandbox/s6/user/contents.d/alice-gh-state-mirror           /etc/s6-overlay/s6-rc.d/user/contents.d/alice-gh-state-mirror
COPY sandbox/s6/user/contents.d/alice-gh-watcher                /etc/s6-overlay/s6-rc.d/user/contents.d/alice-gh-watcher
COPY sandbox/s6/user/contents.d/alice-gh-poll                   /etc/s6-overlay/s6-rc.d/user/contents.d/alice-gh-poll
COPY sandbox/s6/user/contents.d/alice-index-rebuild             /etc/s6-overlay/s6-rc.d/user/contents.d/alice-index-rebuild
COPY sandbox/s6/user/contents.d/alice-logrotate                 /etc/s6-overlay/s6-rc.d/user/contents.d/alice-logrotate
COPY sandbox/s6/user/contents.d/alice-memory-worker             /etc/s6-overlay/s6-rc.d/user/contents.d/alice-memory-worker
COPY sandbox/s6/user/contents.d/alice-reload-watcher            /etc/s6-overlay/s6-rc.d/user/contents.d/alice-reload-watcher
COPY sandbox/s6/user/contents.d/alice-repo-autopull             /etc/s6-overlay/s6-rc.d/user/contents.d/alice-repo-autopull
COPY sandbox/s6/user/contents.d/alice-resource-sampler          /etc/s6-overlay/s6-rc.d/user/contents.d/alice-resource-sampler
COPY sandbox/s6/user/contents.d/alice-sm-dispatcher             /etc/s6-overlay/s6-rc.d/user/contents.d/alice-sm-dispatcher
COPY sandbox/s6/user/contents.d/alice-speaking                  /etc/s6-overlay/s6-rc.d/user/contents.d/alice-speaking
COPY sandbox/s6/user/contents.d/alice-thinking-queue /etc/s6-overlay/s6-rc.d/user/contents.d/alice-thinking-queue
COPY sandbox/s6/user/contents.d/alice-thinker                   /etc/s6-overlay/s6-rc.d/user/contents.d/alice-thinker
COPY sandbox/s6/user/contents.d/alice-thinker-watchdog          /etc/s6-overlay/s6-rc.d/user/contents.d/alice-thinker-watchdog
COPY sandbox/s6/user/contents.d/alice-viewer                    /etc/s6-overlay/s6-rc.d/user/contents.d/alice-viewer
COPY sandbox/s6/user/contents.d/init-state-perms                /etc/s6-overlay/s6-rc.d/user/contents.d/init-state-perms
COPY sandbox/s6/user/contents.d/signal-daemon                   /etc/s6-overlay/s6-rc.d/user/contents.d/signal-daemon
COPY sandbox/s6/user/contents.d/signal-outbound-proxy           /etc/s6-overlay/s6-rc.d/user/contents.d/signal-outbound-proxy

# ---------- The app ----------
# apps/alice-console runs from this image in a container of its own
# (docker-compose.app.yml). Its packages are apart from Alice's, so that neither
# holds the other back. The code comes from the checkout, like hers.
COPY apps/alice-console/requirements-web.txt /tmp/app-requirements.txt
RUN python3 -m venv /opt/app-venv \
    && /opt/app-venv/bin/pip install --no-cache-dir -r /tmp/app-requirements.txt numpy \
    && rm /tmp/app-requirements.txt
# What the app may ask of Alice's container. In the image, not in the checkout: it runs as root.
COPY --chmod=0755 sandbox/control/alice-control.py /usr/local/bin/alice-control

# ---------- Plugin loader ----------
# `INSTALL_PLUGINS=false` skips this block, producing a plugin-free
# image (useful for CI smoke tests and for plugin authors iterating on
# a base image before publishing their wheel). Default true so the
# canonical `docker compose build alice` installs whatever the owner lists.
ARG INSTALL_PLUGINS=true

# Copy the manifests + install script into the image. The glob also picks up
# the owner's optional, git-ignored config/plugins.local.yaml. Throwaway after
# the RUN step (no runtime path depends on them).
COPY config/plugins*.yaml         /tmp/plugins/
COPY sandbox/scripts/install-plugins.sh /usr/local/bin/install-plugins.sh

RUN chmod +x /usr/local/bin/install-plugins.sh \
    && if [ "${INSTALL_PLUGINS}" = "true" ]; then \
           for manifest in /tmp/plugins/*.yaml; do \
               /usr/local/bin/install-plugins.sh "$manifest" || exit 1; \
           done; \
       else \
           echo "INSTALL_PLUGINS=${INSTALL_PLUGINS} — skipping plugin install."; \
       fi \
    && rm -rf /tmp/plugins

# Run/up/finish chmod sweep — covers both native s6 services (copied
# above) and plugin services (installed by install-plugins.sh). The cp
# -a in the install script preserves wheel-built exec bits, but this
# sweep is belt-and-suspenders for plugins built without them.
RUN find /etc/s6-overlay/s6-rc.d \( -name 'run' -o -name 'up' -o -name 'finish' \) | xargs -r chmod +x \
    && chmod 0644 /etc/alice/logrotate.conf

# Viewer port published from the same container now; speaking + signal-cli
# stay on localhost (no inter-container DNS hop).
EXPOSE 7777

# Readiness = viewer responding (when enabled) AND speaking + thinking
# heartbeats fresh. Docker honors only one HEALTHCHECK per image, so the
# three probes combine in sandbox/healthcheck.sh (copied to
# /usr/local/bin/alice-healthcheck):
#
#   - viewer /healthz returns 2xx (cheapest visible signal that the pod is
#     up). Skipped when model.yml sets `viewer.enabled: false` — the viewer
#     run() gate exits 0 and nothing binds :7777, which otherwise pinned the
#     container `unhealthy` permanently (2026-12-21, FailingStreak 235+).
#     Missing file/key or a parse error means enabled (probe runs).
#   - /state/worker/speaking-alive mtime within the last 300s. Speaking's
#     event-loop tick (SurfaceWatcher._run, 5s cadence) refreshes this
#     regardless of inbound traffic, so a wedged turn shows up as a stuck
#     mtime within ~6 min even when no Signal / surface activity is in flight.
#   - /state/worker/thinking-alive mtime within the last 600s. Thinking
#     touches this at the start of each wake (5-min cadence) before any
#     model call, so a wedged wake or stuck claude CLI subprocess is caught
#     within ~10 min.
#
# `2>/dev/null || echo 0` makes the staleness test FAIL (not error) when the
# liveness file doesn't exist yet — we want a stuck mtime to trip the probe,
# not a missing file to mask it. No try/except wrappers around the producer-
# side touches either: if the FS is read-only or the dir is missing, the
# probe SHOULD fire. Triggered by the 2026-05-28 hang (force-killed after
# orphaned claude/ssh processes had been stuck since 08:43 EDT — speaking +
# viewer both hung but the viewer-only HEALTHCHECK reported healthy); 9 such
# incidents from 2026-04-26 through 2026-05-28. See EKS Phase 2 design §2.
# /healthz (added 2026-05-28, #424) is a no-I/O liveness route: returns
# "ok" without touching the vault, so the probe is bounded by uvicorn
# scheduling rather than virtiofs cold-cache latency. The previous probe
# hit "/", which on macOS/Rancher-Desktop's virtiofs mount measured ~5s
# on first paint and tripped the old 3s wall every retry. Timeout bumped
# to 10s and start_period to 120s for belt-and-suspenders headroom on
# slow mounts and cold uvicorn imports.
COPY sandbox/healthcheck.sh /usr/local/bin/alice-healthcheck
RUN chmod 0755 /usr/local/bin/alice-healthcheck
HEALTHCHECK --interval=15s --timeout=10s --retries=5 --start-period=120s \
    CMD /usr/local/bin/alice-healthcheck || exit 1

ENTRYPOINT ["/init"]
CMD ["/usr/local/bin/entrypoint.sh", "sleep", "infinity"]
