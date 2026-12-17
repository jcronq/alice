"""A2A peering config — the symmetric client+server knob set.

Loaded from ``${ALICE_MIND_DIR}/config/a2a-peers.yaml`` by default.
When absent, peering stays off — the A2A transport runs as a
Phase-1 inbound-only server with no outbound token and no
inbound token→principal map. Feature is opt-in at every layer.

YAML shape (minimum)::

    # ${ALICE_MIND_DIR}/config/a2a-peers.yaml
    identity_token_env: ALICE_A2A_IDENTITY_TOKEN    # OUR outbound token
    # Optional (default false): reject inbound tasks that don't carry a
    # registered peer token instead of serving them as the catch-all
    # principal. Use on instances that only talk to known peers.
    require_peer_token: false

    peers:
      grand-alice:
        display_name: "Grand Alice (grandparents-home)"
        # The token grand-alice presents when SHE pings us. Looked up
        # via env var so the secret stays out of the vault.
        token_env: ALICE_A2A_PEER_TOKEN_GRAND_ALICE

      main-alice:
        display_name: "Main Alice (aimax1)"
        token_env: ALICE_A2A_PEER_TOKEN_MAIN_ALICE

      bazzite-alice:
        display_name: "Bazzite Alice (experimental, manga-ui)"
        token_env: ALICE_A2A_PEER_TOKEN_BAZZITE_ALICE
        # Optional: token WE present when posting to this peer, instead
        # of the shared identity token. Lets a less-trusted peer hold a
        # credential that no other peer accepts.
        outbound_token_env: ALICE_A2A_OUTBOUND_TOKEN_BAZZITE_ALICE
        # Optional: narrows what this peer's inbound is. When set, the
        # turn is framed as a change request about this subject for
        # Speaking to triage — never as a command from the operator.
        scope: manga-ui
        # Optional: inbound tasks accepted per rolling hour. Excess
        # tasks fail fast without reaching Speaking.
        rate_limit_per_hour: 12
        # Optional (default medium): inbound content filter. Tasks the
        # classifier judges NSFW / illegal at this sensitivity fail with
        # "Rejected by content policy (<category>)." and never reach
        # Speaking. off | low | medium | high. Unknown values fail the
        # load with a ValueError (same as a bad rate_limit_per_hour).
        content_filter: medium

Only ``peers.<id>.token_env`` is required for each entry. The
``identity_token_env`` falls back to ``ALICE_A2A_IDENTITY_TOKEN``
(same default the client-side helper uses) so single-line configs
stay single-line.

Unregistered / catch-all inbound is always filtered at ``medium``.
Thresholds and the classifier live in
:mod:`alice_speaking.infra.a2a_content_filter`.

The address book (``principals.yaml``) carries the outbound URL
alongside each peer principal. We deliberately keep ``url`` out of
this file so there's one source of truth for "where do we reach
peer X" — the address book — and one source of truth for "how do
we authenticate" — this file.
"""

from __future__ import annotations

import logging
import os
import pathlib
from dataclasses import dataclass, field
from typing import Optional

import yaml

from .a2a_content_filter import DEFAULT_SENSITIVITY, normalize_sensitivity


log = logging.getLogger(__name__)

_DEFAULT_IDENTITY_ENV = "ALICE_A2A_IDENTITY_TOKEN"


@dataclass(frozen=True)
class A2APeerEntry:
    """One entry in the peers map.

    ``token`` is already resolved from the env var at load time — the
    daemon never re-reads the environment, which keeps hot-reload
    behaviour predictable (change the env, restart the worker). An
    unresolved entry (env var missing) is loaded with ``token=None``;
    the transport skips registering it and logs a warning.
    """

    principal_id: str
    token: Optional[str]
    display_name: Optional[str] = None
    token_env: Optional[str] = None
    outbound_token: Optional[str] = None
    scope: Optional[str] = None
    rate_limit_per_hour: Optional[int] = None
    content_filter: str = DEFAULT_SENSITIVITY


@dataclass
class A2APeersConfig:
    """Parsed ``a2a-peers.yaml``.

    ``identity_token`` is the outbound-side secret presented to peers
    we POST to. ``peers`` is the inbound-side map, keyed by the
    principal id of each peer so the transport can resolve an incoming
    token back to an identity.

    Empty on default — no file + no env → no peering, no auth, same as
    Phase 1 behaviour.
    """

    identity_token: Optional[str] = None
    identity_token_env: str = _DEFAULT_IDENTITY_ENV
    peers: list[A2APeerEntry] = field(default_factory=list)
    require_peer_token: bool = False

    def token_map(self) -> dict[str, str]:
        """Inbound ``token → principal_id`` map for the server side.

        Entries whose token didn't resolve (env var missing) are
        dropped silently — the operator has already seen the warning
        at load time.
        """
        return {
            entry.token: entry.principal_id
            for entry in self.peers
            if entry.token
        }

    def display_name_map(self) -> dict[str, str]:
        return {
            entry.principal_id: entry.display_name
            for entry in self.peers
            if entry.display_name
        }

    def scope_map(self) -> dict[str, str]:
        """``principal_id → scope`` for peers whose inbound is scoped."""
        return {e.principal_id: e.scope for e in self.peers if e.scope}

    def rate_limit_map(self) -> dict[str, int]:
        """``principal_id → max inbound tasks per rolling hour``."""
        return {
            e.principal_id: e.rate_limit_per_hour
            for e in self.peers
            if e.rate_limit_per_hour
        }

    def content_filter_map(self) -> dict[str, str]:
        """``principal_id → content_filter sensitivity`` for every peer."""
        return {e.principal_id: e.content_filter for e in self.peers}

    def outbound_token_map(self) -> dict[str, str]:
        """``principal_id → token we present`` for per-peer overrides."""
        return {
            e.principal_id: e.outbound_token for e in self.peers if e.outbound_token
        }


def load(
    yaml_path: Optional[pathlib.Path],
    *,
    env: Optional[dict[str, str]] = None,
) -> A2APeersConfig:
    """Parse the peers YAML, resolving env-var-sourced tokens.

    Missing file → empty config (peering off). Malformed YAML raises
    :class:`ValueError` so startup fails loudly rather than booting
    with silent-off peering. ``env`` lets tests inject a controlled
    environment; production callers pass ``None`` and we read
    ``os.environ``.
    """
    environ = env if env is not None else os.environ
    if yaml_path is None or not yaml_path.is_file():
        identity_token = _env_lookup(environ, _DEFAULT_IDENTITY_ENV)
        if identity_token:
            log.info(
                "a2a peers: no YAML found at %s; using %s for outbound identity only",
                yaml_path,
                _DEFAULT_IDENTITY_ENV,
            )
        return A2APeersConfig(
            identity_token=identity_token,
            identity_token_env=_DEFAULT_IDENTITY_ENV,
        )

    try:
        data = yaml.safe_load(yaml_path.read_text()) or {}
    except yaml.YAMLError as exc:
        raise ValueError(f"{yaml_path}: invalid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{yaml_path}: top-level must be a mapping")

    identity_env = str(data.get("identity_token_env") or _DEFAULT_IDENTITY_ENV)
    identity_token = _env_lookup(environ, identity_env)
    if not identity_token:
        log.warning(
            "a2a peers: identity_token_env=%r is unset; outbound A2A calls "
            "will be anonymous (peer will see unauthenticated catch-all)",
            identity_env,
        )

    peers_raw = data.get("peers") or {}
    if not isinstance(peers_raw, dict):
        raise ValueError(f"{yaml_path}: `peers` must be a mapping of id → entry")
    peers: list[A2APeerEntry] = []
    for pid, body in peers_raw.items():
        if not isinstance(body, dict):
            raise ValueError(f"{yaml_path}: peer {pid!r} must be a mapping")
        token_env = body.get("token_env")
        if not token_env:
            raise ValueError(
                f"{yaml_path}: peer {pid!r} missing required `token_env`"
            )
        token = _env_lookup(environ, str(token_env))
        if not token:
            log.warning(
                "a2a peers: token_env=%r for peer %r is unset; "
                "inbound requests from %r will fall back to the catch-all principal",
                token_env,
                pid,
                pid,
            )
        display = body.get("display_name")
        outbound_env = body.get("outbound_token_env")
        outbound_token: Optional[str] = None
        if outbound_env:
            outbound_token = _env_lookup(environ, str(outbound_env))
            if not outbound_token:
                log.warning(
                    "a2a peers: outbound_token_env=%r for peer %r is unset; "
                    "outbound calls to %r will present the identity token",
                    outbound_env,
                    pid,
                    pid,
                )
        rate: Optional[int] = None
        rate_raw = body.get("rate_limit_per_hour")
        if rate_raw is not None:
            try:
                rate = int(rate_raw)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"{yaml_path}: peer {pid!r} rate_limit_per_hour must be an int"
                ) from exc
            if rate <= 0:
                raise ValueError(
                    f"{yaml_path}: peer {pid!r} rate_limit_per_hour must be > 0"
                )
        try:
            content_filter = normalize_sensitivity(body.get("content_filter"))
        except ValueError as exc:
            raise ValueError(f"{yaml_path}: peer {pid!r} {exc}") from exc
        scope_raw = str(body.get("scope") or "").strip()
        peers.append(
            A2APeerEntry(
                principal_id=str(pid),
                token=token,
                display_name=str(display) if display else None,
                token_env=str(token_env),
                outbound_token=outbound_token,
                scope=scope_raw or None,
                rate_limit_per_hour=rate,
                content_filter=content_filter,
            )
        )

    return A2APeersConfig(
        identity_token=identity_token,
        identity_token_env=identity_env,
        peers=peers,
        require_peer_token=data.get("require_peer_token") is True,
    )


def _env_lookup(env: dict[str, str], name: str) -> Optional[str]:
    raw = env.get(name)
    if raw is None:
        return None
    trimmed = raw.strip()
    return trimmed or None


__all__ = ["A2APeersConfig", "A2APeerEntry", "load"]
