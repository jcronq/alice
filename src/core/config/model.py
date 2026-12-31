"""Model + backend config loader — ``mind/config/model.yml``.

Plan 06 Phase 1 of the runtime refactor. The runtime supports four
LLM backends:

- ``subscription`` — Anthropic Max OAuth (today's default).
- ``api`` — Anthropic API key, optionally via a LiteLLM proxy.
- ``bedrock`` — AWS Bedrock via ``CLAUDE_CODE_USE_BEDROCK=1``.
- ``pi`` — pi-coding-agent subprocess; routes to ChatGPT/Codex
  subscription via the codex→pi auth bridge. See
  :mod:`kernels.pi.kernel` and ``docs/refactor/10-pi-kernel.md``.

Each hemisphere (speaking, thinking, viewer) picks its own backend +
model. ``mind/config/model.yml`` is the source of truth; if missing,
the loader returns :class:`ModelConfig.subscription_default()` so
existing minds keep working unchanged.

Schema (full form):

    speaking:
      harness: claude-code
      backend: subscription
      model: <speaking-model>
    thinking:
      harness: pi-mono               # routes through pi-coding-agent
      backend: pi
      model: <pi-provider>/<thinking-model>
    viewer:
      backend: subscription
      model: <viewer-model>
    backends:
      api:
        base_url: https://litellm.example.com/v1
      bedrock:
        region: us-east-1
        profile: alice-prod

Per-hemisphere fields override the matching ``backends.<name>.*``
defaults. Hemispheres absent from the file fall back to subscription
with no model override (the caller layers its own default model on
top).
"""

from __future__ import annotations

import os
import pathlib
from dataclasses import dataclass, field
from typing import Any, Literal, Mapping

from .model_aliases import resolve_model


__all__ = [
    "BackendName",
    "BackendDefaults",
    "BackendSpec",
    "HarnessName",
    "ModelConfig",
    "ModelConfigError",
    "from_mapping",
    "load",
]


MODEL_FILENAME = "model.yml"
HEMISPHERES: tuple[str, ...] = ("speaking", "thinking", "viewer")
BackendName = Literal["subscription", "api", "bedrock", "pi", "hermes"]
HarnessName = Literal["claude-code", "pi-mono", "hermes-agent"]
_VALID_BACKENDS: frozenset[str] = frozenset(
    {"subscription", "api", "bedrock", "pi", "hermes"}
)
_VALID_HARNESSES: frozenset[str] = frozenset({"claude-code", "pi-mono", "hermes-agent"})
_VALID_STAGES: frozenset[str] = frozenset({"active", "sleep_b", "sleep_c", "sleep_d"})
_HARNESS_ALIASES: dict[str, HarnessName] = {
    "claude-code": "claude-code",
    "claude": "claude-code",
    "anthropic": "claude-code",
    "agent-sdk": "claude-code",
    "pi": "pi-mono",
    "pi-mono": "pi-mono",
    "pi-coding-agent": "pi-mono",
    "hermes-agent": "hermes-agent",
}


class ModelConfigError(ValueError):
    """Raised on YAML parse errors, unknown backend names, or shape
    mismatches."""


@dataclass(frozen=True)
class BackendDefaults:
    """Top-level ``backends:`` block — per-backend defaults inherited
    by hemispheres that don't override the field themselves."""

    base_url: str = ""
    region: str = ""
    profile: str = ""


@dataclass(frozen=True)
class BackendSpec:
    """One hemisphere's resolved backend.

    ``backend`` and ``model`` are the load-bearing fields. The rest
    are mode-specific (region/profile for bedrock, base_url for api)
    and empty when the hemisphere doesn't use them.

    ``enabled`` is a bool gate honored by each hemisphere's daemon at
    (re)start. Missing in model.yml means True for speaking and the
    viewer, and **False for thinking**: it uses the owner's subscription
    around the clock, so it runs only for who has switched it on
    (console, Config → Background, or ``bin/alice-parts``). Installs from
    before 0.44.0 have it written down by migration 0003.
    """

    backend: BackendName = "subscription"
    model: str = ""
    harness: HarnessName = "claude-code"
    region: str = ""
    profile: str = ""
    base_url: str = ""
    enabled: bool = True


@dataclass(frozen=True)
class ModelConfig:
    speaking: BackendSpec = field(default_factory=BackendSpec)
    thinking: BackendSpec = field(default_factory=lambda: BackendSpec(enabled=False))
    viewer: BackendSpec = field(default_factory=BackendSpec)
    backends: Mapping[str, BackendDefaults] = field(default_factory=dict)
    stages: Mapping[tuple[str, str], BackendSpec] = field(default_factory=dict)

    @classmethod
    def subscription_default(cls) -> "ModelConfig":
        """Every hemisphere on subscription with no model override
        (caller layers its own default). Used by explicit callers and
        as the env-aware default's no-creds branch — :meth:`load`
        prefers :meth:`env_aware_default` so a mind without
        ``model.yml`` doesn't pin to subscription regardless of which
        creds the operator actually wired (see issue #427)."""
        return cls(
            speaking=BackendSpec(backend="subscription", harness="claude-code"),
            thinking=BackendSpec(backend="subscription", harness="claude-code", enabled=False),
            viewer=BackendSpec(backend="subscription", harness="claude-code"),
            backends={},
        )

    @classmethod
    def api_default(cls) -> "ModelConfig":
        """Every hemisphere on api backend, claude-code harness. Used
        by :meth:`env_aware_default` when ``ANTHROPIC_*`` creds are
        present in the process env. See issue #427."""
        return cls(
            speaking=BackendSpec(backend="api", harness="claude-code"),
            thinking=BackendSpec(backend="api", harness="claude-code", enabled=False),
            viewer=BackendSpec(backend="api", harness="claude-code"),
            backends={},
        )

    @classmethod
    def env_aware_default(cls) -> "ModelConfig":
        """Pick a sensible default backend from process-env credentials.

        Used by :meth:`load` when ``mind/config/model.yml`` is absent
        or empty. The previous behaviour (always
        :meth:`subscription_default`) silently broke api-mode auth on
        any fresh mind whose operator had wired ``ANTHROPIC_BASE_URL``
        + ``ANTHROPIC_API_KEY`` for a LiteLLM proxy or corporate
        gateway: the daemon then asked
        :func:`core.config.auth.ensure_auth_env` for subscription
        mode, which cleared the operator's ANTHROPIC_* vars out of
        ``os.environ`` and wrote an empty ``CLAUDE_CODE_OAUTH_TOKEN``.

        Resolution order:

        1. Any of ``ANTHROPIC_BASE_URL`` / ``ANTHROPIC_API_KEY`` /
           ``ANTHROPIC_AUTH_TOKEN`` non-empty in ``os.environ`` →
           :meth:`api_default`.
        2. ``CLAUDE_CODE_OAUTH_TOKEN`` non-empty →
           :meth:`subscription_default`.
        3. Nothing set → :meth:`subscription_default` (preserves the
           SDK's ``~/.claude/.credentials.json`` fallback path; the
           daemon still surfaces a clearer error downstream).

        Bedrock isn't auto-detected here — bedrock minds should declare
        ``backend: bedrock`` explicitly in ``model.yml``. See #427.
        """
        if (
            os.environ.get("ANTHROPIC_BASE_URL")
            or os.environ.get("ANTHROPIC_API_KEY")
            or os.environ.get("ANTHROPIC_AUTH_TOKEN")
        ):
            return cls.api_default()
        return cls.subscription_default()

    def hemisphere(self, name: str) -> BackendSpec:
        """Return the resolved spec for ``name`` (``"speaking"`` /
        ``"thinking"`` / ``"viewer"``). Raises :class:`KeyError` for
        unknown hemispheres so typos don't silently fall back."""
        if name == "speaking":
            return self.speaking
        if name == "thinking":
            return self.thinking
        if name == "viewer":
            return self.viewer
        raise KeyError(f"unknown hemisphere {name!r}; expected one of {HEMISPHERES}")

    def stage_spec(self, hemisphere: str, stage: str) -> BackendSpec | None:
        """Return the resolved BackendSpec for ``hemisphere`` at ``stage``,
        or ``None`` if no override is configured. Stage keys: ``active``,
        ``sleep_b``, ``sleep_c``, ``sleep_d``. Raises :class:`KeyError`
        on unknown hemisphere; returns ``None`` on unconfigured stage."""
        # Validate hemisphere existence (raises KeyError on typo).
        self.hemisphere(hemisphere)
        return self.stages.get((hemisphere, stage))


def _coerce_str(value: Any, field_name: str) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    raise ModelConfigError(
        f"{field_name!r} must be a string (got {type(value).__name__})"
    )


def _coerce_harness(value: Any, field_name: str) -> HarnessName | None:
    raw = _coerce_str(value, field_name)
    if not raw:
        return None
    normalized = _HARNESS_ALIASES.get(raw.strip().lower())
    if normalized is None:
        raise ModelConfigError(
            f"{field_name} = {raw!r}; expected one of {sorted(_VALID_HARNESSES)}"
        )
    return normalized


def _backend_defaults_from_dict(name: str, data: Mapping[str, Any]) -> BackendDefaults:
    if name not in _VALID_BACKENDS:
        raise ModelConfigError(
            f"unknown backend {name!r} in 'backends:' block; "
            f"expected one of {sorted(_VALID_BACKENDS)}"
        )
    return BackendDefaults(
        base_url=_coerce_str(data.get("base_url"), f"backends.{name}.base_url"),
        region=_coerce_str(data.get("region"), f"backends.{name}.region"),
        profile=_coerce_str(data.get("profile"), f"backends.{name}.profile"),
    )


def _hemisphere_spec(
    name: str,
    data: Mapping[str, Any] | None,
    backends: Mapping[str, BackendDefaults],
) -> BackendSpec:
    """Build the per-hemisphere spec, layering in the matching
    ``backends.<name>`` defaults for any field the hemisphere didn't
    set itself."""
    if data is None:
        return BackendSpec(backend="subscription", harness="claude-code", enabled=name != "thinking")
    if not isinstance(data, Mapping):
        raise ModelConfigError(
            f"{name!r} must be a mapping (got {type(data).__name__})"
        )
    harness = _coerce_harness(
        data.get("harness", data.get("agent_harness")),
        f"{name}.harness",
    )
    backend_raw = _coerce_str(data.get("backend"), f"{name}.backend")
    if not backend_raw:
        backend_raw = "pi" if harness in {"pi-mono", "hermes-agent"} else "subscription"
    if backend_raw not in _VALID_BACKENDS:
        raise ModelConfigError(
            f"{name}.backend = {backend_raw!r}; "
            f"expected one of {sorted(_VALID_BACKENDS)}"
        )
    backend: BackendName = backend_raw  # type: ignore[assignment]
    if harness is None:
        harness = "pi-mono" if backend == "pi" else "claude-code"
    if harness in {"pi-mono", "hermes-agent"} and backend != "pi":
        raise ModelConfigError(
            f"{name}.harness = {harness!r} requires {name}.backend = 'pi'"
        )
    if harness == "claude-code" and backend == "pi":
        raise ModelConfigError(
            f"{name}.backend = 'pi' requires {name}.harness = 'pi-mono' or 'hermes-agent'"
        )

    defaults = backends.get(backend, BackendDefaults())

    enabled_raw = data.get("enabled", name != "thinking")
    if not isinstance(enabled_raw, bool):
        raise ModelConfigError(
            f"{name}.enabled = {enabled_raw!r}; expected bool (true/false)"
        )

    return BackendSpec(
        backend=backend,
        # ``opus-latest`` & co. resolve to a concrete id here; exact
        # pins and non-Claude backends pass through unchanged.
        model=resolve_model(
            _coerce_str(data.get("model"), f"{name}.model"), backend, where=name
        ),
        harness=harness,
        region=_coerce_str(data.get("region"), f"{name}.region") or defaults.region,
        profile=_coerce_str(data.get("profile"), f"{name}.profile") or defaults.profile,
        base_url=_coerce_str(data.get("base_url"), f"{name}.base_url")
        or defaults.base_url,
        enabled=enabled_raw,
    )


def _stage_spec(
    hemisphere: str,
    stage: str,
    data: Mapping[str, Any],
    base: BackendSpec,
) -> BackendSpec:
    """Build a per-stage override spec. Unset fields fall through to
    ``base`` (the resolved hemisphere spec) rather than to
    ``backends.*`` defaults — those have already been layered into
    ``base``."""
    field_prefix = f"{hemisphere}.stages.{stage}"
    if not isinstance(data, Mapping):
        raise ModelConfigError(
            f"{field_prefix!r} must be a mapping (got {type(data).__name__})"
        )

    harness_override = _coerce_harness(
        data.get("harness", data.get("agent_harness")),
        f"{field_prefix}.harness",
    )
    backend_raw = _coerce_str(data.get("backend"), f"{field_prefix}.backend")
    if backend_raw and backend_raw not in _VALID_BACKENDS:
        raise ModelConfigError(
            f"{field_prefix}.backend = {backend_raw!r}; "
            f"expected one of {sorted(_VALID_BACKENDS)}"
        )

    backend: BackendName = backend_raw or base.backend  # type: ignore[assignment]
    harness: HarnessName = harness_override or base.harness

    if harness in {"pi-mono", "hermes-agent"} and backend != "pi":
        raise ModelConfigError(
            f"{field_prefix}.harness = {harness!r} requires {field_prefix}.backend = 'pi'"
        )
    if harness == "claude-code" and backend == "pi":
        raise ModelConfigError(
            f"{field_prefix}.backend = 'pi' requires {field_prefix}.harness = 'pi-mono' or 'hermes-agent'"
        )

    model_raw = _coerce_str(data.get("model"), f"{field_prefix}.model")
    region_raw = _coerce_str(data.get("region"), f"{field_prefix}.region")
    profile_raw = _coerce_str(data.get("profile"), f"{field_prefix}.profile")
    base_url_raw = _coerce_str(data.get("base_url"), f"{field_prefix}.base_url")

    return BackendSpec(
        backend=backend,
        model=resolve_model(model_raw or base.model, backend, where=field_prefix),
        harness=harness,
        region=region_raw or base.region,
        profile=profile_raw or base.profile,
        base_url=base_url_raw or base.base_url,
        enabled=base.enabled,
    )


def _parse_stages(
    hemisphere: str,
    data: Mapping[str, Any] | None,
    base: BackendSpec,
) -> dict[tuple[str, str], BackendSpec]:
    if data is None:
        return {}
    raw = data.get("stages")
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ModelConfigError(
            f"{hemisphere}.stages must be a mapping (got {type(raw).__name__})"
        )
    out: dict[tuple[str, str], BackendSpec] = {}
    for stage_key, stage_data in raw.items():
        stage_name = str(stage_key)
        if stage_name not in _VALID_STAGES:
            raise ModelConfigError(
                f"unknown stage {stage_name!r} in {hemisphere}.stages; "
                f"expected one of {sorted(_VALID_STAGES)}"
            )
        out[(hemisphere, stage_name)] = _stage_spec(
            hemisphere, stage_name, stage_data, base
        )
    return out


def from_mapping(data: Mapping[str, Any]) -> ModelConfig:
    """Parse the YAML body (a mapping) into a :class:`ModelConfig`."""
    backends_raw = data.get("backends") or {}
    if not isinstance(backends_raw, Mapping):
        raise ModelConfigError(
            f"'backends' must be a mapping (got {type(backends_raw).__name__})"
        )
    backends: dict[str, BackendDefaults] = {}
    for name, value in backends_raw.items():
        if not isinstance(value, Mapping):
            raise ModelConfigError(
                f"backends.{name} must be a mapping (got {type(value).__name__})"
            )
        backends[str(name)] = _backend_defaults_from_dict(str(name), value)

    speaking = _hemisphere_spec("speaking", data.get("speaking"), backends)
    thinking = _hemisphere_spec("thinking", data.get("thinking"), backends)
    viewer = _hemisphere_spec("viewer", data.get("viewer"), backends)

    stages: dict[tuple[str, str], BackendSpec] = {}
    stages.update(_parse_stages("speaking", data.get("speaking"), speaking))
    stages.update(_parse_stages("thinking", data.get("thinking"), thinking))
    stages.update(_parse_stages("viewer", data.get("viewer"), viewer))

    return ModelConfig(
        speaking=speaking,
        thinking=thinking,
        viewer=viewer,
        backends=backends,
        stages=stages,
    )


def load(mind_path: pathlib.Path) -> ModelConfig:
    """Load ``mind_path/config/model.yml``.

    File missing or empty → :meth:`ModelConfig.env_aware_default`,
    which picks api vs subscription based on which credentials are
    actually populated in ``os.environ`` (issue #427 — the previous
    unconditional subscription default silently broke fresh minds
    wired against an Anthropic-compatible api endpoint). Parse error
    or schema mismatch → :class:`ModelConfigError` with a message
    that names the offending field.
    """
    import yaml  # imported lazily so cold-import stays light

    path = mind_path / "config" / MODEL_FILENAME
    if not path.is_file():
        return ModelConfig.env_aware_default()
    try:
        raw = yaml.safe_load(path.read_text())
    except yaml.YAMLError as exc:
        raise ModelConfigError(f"failed to parse {path}: {exc}") from exc
    if raw is None:
        return ModelConfig.env_aware_default()
    if not isinstance(raw, Mapping):
        raise ModelConfigError(
            f"{path} must contain a YAML mapping (got {type(raw).__name__})"
        )
    return from_mapping(raw)
