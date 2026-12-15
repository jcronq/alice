"""Sub-agent authentication config — the parent-relay inbound token map.

Loaded from ``${ALICE_MIND_DIR}/config/sub_agents.yaml`` by default.
When absent or empty, the ``POST /api/sub-agent/relay`` endpoint
rejects every request with 401; the feature is opt-in per deployment.

YAML shape (minimum)::

    # ${ALICE_MIND_DIR}/config/sub_agents.yaml
    instances:
      experimental-bazzite:
        display_name: "Experimental Alice (Bazzite)"
        # The bearer token the sub-Alice presents on POST. Tokens
        # are kept out of the vault — the value lives in an env var
        # named here.
        token_env: ALICE_SUB_AGENT_TOKEN_EXPERIMENTAL_BAZZITE

      grand-alice:
        display_name: "Grand Alice (grandparents-home)"
        token_env: ALICE_SUB_AGENT_TOKEN_GRAND_ALICE

Either ``token_env`` or a literal ``token`` may be set on an entry.
``token_env`` wins when both are present and the env var resolves.

This mirrors the convention from ``a2a-peers.yaml`` but keeps a
separate file + loader on purpose: the relay is one-way (sub-Alice →
parent), the auth is a single bearer header, and the surface-write
path is deliberately simpler than the full A2A JSON-RPC server.
"""

from __future__ import annotations

import logging
import os
import pathlib
from dataclasses import dataclass, field
from typing import Optional

import yaml


log = logging.getLogger(__name__)


@dataclass(frozen=True)
class SubAgentEntry:
    """One sub-Alice instance allowed to POST to the relay.

    ``token`` is already resolved at load time; an entry whose
    ``token_env`` is unset (or whose literal token is missing) is
    dropped from the lookup map — the operator has already seen the
    warning at load time.
    """

    instance_id: str
    token: Optional[str]
    display_name: Optional[str] = None
    token_env: Optional[str] = None


@dataclass
class SubAgentsConfig:
    """Parsed ``sub_agents.yaml``.

    Empty default means no sub-Alice can post; every attempt returns
    401. The feature is strictly opt-in per deployment.
    """

    instances: list[SubAgentEntry] = field(default_factory=list)

    def token_map(self) -> dict[str, str]:
        """``token → instance_id`` for O(1) inbound auth lookups.

        Entries whose token didn't resolve are dropped silently —
        the warning was logged at load time.
        """
        return {
            entry.token: entry.instance_id
            for entry in self.instances
            if entry.token
        }

    def display_name(self, instance_id: str) -> Optional[str]:
        for entry in self.instances:
            if entry.instance_id == instance_id:
                return entry.display_name
        return None


def load(
    yaml_path: Optional[pathlib.Path],
    *,
    env: Optional[dict[str, str]] = None,
) -> SubAgentsConfig:
    """Parse the sub-agents YAML, resolving env-var-sourced tokens.

    Missing file → empty config (feature off). Malformed YAML raises
    :class:`ValueError` so startup fails loudly rather than booting
    with silent-open auth. ``env`` lets tests inject a controlled
    environment; production callers pass ``None`` and we read
    ``os.environ``.
    """
    environ = env if env is not None else os.environ
    if yaml_path is None or not yaml_path.is_file():
        return SubAgentsConfig()

    try:
        data = yaml.safe_load(yaml_path.read_text()) or {}
    except yaml.YAMLError as exc:
        raise ValueError(f"{yaml_path}: invalid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{yaml_path}: top-level must be a mapping")

    instances_raw = data.get("instances") or {}
    if not isinstance(instances_raw, dict):
        raise ValueError(
            f"{yaml_path}: `instances` must be a mapping of id to entry"
        )

    entries: list[SubAgentEntry] = []
    for iid, body in instances_raw.items():
        if not isinstance(body, dict):
            raise ValueError(f"{yaml_path}: instance {iid!r} must be a mapping")
        token_env = body.get("token_env")
        literal = body.get("token")
        token: Optional[str] = None
        if token_env:
            token = _env_lookup(environ, str(token_env))
            if not token and literal:
                token = str(literal).strip() or None
        elif literal:
            token = str(literal).strip() or None

        if not token:
            log.warning(
                "sub_agents: instance %r has no resolved token "
                "(token_env=%r, literal=%s); inbound requests from it "
                "will be rejected with 401",
                iid,
                token_env,
                "set" if literal else "unset",
            )

        display = body.get("display_name")
        entries.append(
            SubAgentEntry(
                instance_id=str(iid),
                token=token,
                display_name=str(display) if display else None,
                token_env=str(token_env) if token_env else None,
            )
        )

    return SubAgentsConfig(instances=entries)


def _env_lookup(env: dict[str, str], name: str) -> Optional[str]:
    raw = env.get(name)
    if raw is None:
        return None
    trimmed = raw.strip()
    return trimmed or None


__all__ = ["SubAgentsConfig", "SubAgentEntry", "load"]
