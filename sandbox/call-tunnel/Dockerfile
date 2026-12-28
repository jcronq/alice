# Builds signal-call-tunnel, the program that carries the sound of a Signal call
# (docs/components/signal_calls.md). Run through bin/alice-call-tunnel.
#
# LICENCE: signal-call-tunnel and RingRTC are AGPL-3.0-only, and so are the two
# patches here. They are not part of Alice (MIT) and not in her image: this
# builds them from source on the machine that will use them. Whoever passes the
# finished program on, or lets others use a changed version over a network, has
# to offer them its complete source: these commits plus these patches.
FROM rust:1.97.1-trixie AS build
ARG TUNNEL_COMMIT=02c84e9bfbb45e6872956ac2168adcc0b1e7a8ba
# RingRTC v2.76.0. Older ones can't take calls from current Signal apps.
ARG RINGRTC_COMMIT=a9c4d571d4f962b69ae33af27df0077c14ee6d8a

RUN apt-get update -qq \
 && apt-get install -y -qq --no-install-recommends protobuf-compiler clang libclang-dev cmake python3 git \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /src
RUN git init -q tunnel \
 && git -C tunnel fetch -q --depth 1 https://github.com/visigoth/signal-call-tunnel.git "$TUNNEL_COMMIT" \
 && git -C tunnel checkout -q FETCH_HEAD \
 && git init -q tunnel/third-party/ringrtc \
 && git -C tunnel/third-party/ringrtc fetch -q --depth 1 https://github.com/signalapp/ringrtc.git "$RINGRTC_COMMIT" \
 && git -C tunnel/third-party/ringrtc checkout -q FETCH_HEAD
COPY tunnel.patch ringrtc.patch /src/
RUN git -C tunnel apply /src/tunnel.patch \
 && git -C tunnel/third-party/ringrtc apply /src/ringrtc.patch

WORKDIR /src/tunnel/signal-call-tunnel
# Downloads Signal's own build of WebRTC and checks it against the SHA-256 in
# the RingRTC commit above.
ARG JOBS=4
RUN cargo test --release --locked --jobs "$JOBS" \
 && cargo build --release --locked --jobs "$JOBS"

FROM scratch
COPY --from=build /src/tunnel/signal-call-tunnel/target/release/signal-call-tunnel /
