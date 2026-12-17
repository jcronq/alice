"""Config loading: backends, model aliases, client names."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


@dataclass
class Backend:
    name: str
    url: str
    model: str | None = None
    slots: int = 0
    affinity: bool = False

    @property
    def port(self) -> int | None:
        tail = self.url.rstrip("/").rsplit(":", 1)
        try:
            return int(tail[1].split("/", 1)[0]) if len(tail) == 2 else None
        except ValueError:
            return None


@dataclass
class Model:
    name: str
    backend: str
    listed: bool = False


@dataclass
class ClientRule:
    """One caller behind an IP. `ua_contains` empty → IP-only fallback."""

    name: str
    ua_contains: tuple[str, ...] = ()

    def matches(self, ua: str) -> bool:
        if not self.ua_contains:
            return True
        low = ua.lower()
        return any(s.lower() in low for s in self.ua_contains)


EXPLICIT_CLIENT_HEADER = "x-alice-client"
_EXPLICIT_MAX = 60


def _clean_explicit(v: str | None) -> str | None:
    if not v:
        return None
    v = "".join(ch for ch in v if ch.isprintable()).strip()[:_EXPLICIT_MAX]
    return v or None


@dataclass
class Config:
    backends: dict[str, Backend]
    models: dict[str, Model]
    # IP (or 'prefix.') → ordered rules; first UA match wins.
    clients: dict[str, list[ClientRule]] = field(default_factory=dict)
    affinity_wait_s: float = 3.0
    affinity_poll_s: float = 0.25
    bodies_days: float = 14
    metadata_days: float = 90

    def resolve(self, model_name: Any) -> tuple | None:
        """model name → (Model, Backend) or None."""
        if not isinstance(model_name, str):
            return None
        m = self.models.get(model_name)
        if m is None:
            return None
        return m, self.backends[m.backend]

    def listed_models(self) -> list[Model]:
        return [m for m in self.models.values() if m.listed]

    def client_name(
        self, ip: str | None, user_agent: str | None = None, explicit: str | None = None
    ) -> str:
        """Caller label. Explicit X-Alice-Client header > IP+UA rule >
        IP-only name > the IP itself. Metadata only (headers, never bodies)."""
        if (e := _clean_explicit(explicit)) is not None:
            return e
        if not ip:
            return "unknown"
        rules = self.clients.get(ip)
        if rules is None:
            rules = next(
                (v for k, v in self.clients.items() if k.endswith(".") and ip.startswith(k)),
                None,
            )
        if not rules:
            return ip
        ua = user_agent or ""
        for r in rules:
            if r.ua_contains and ua and r.matches(ua):
                return r.name
        for r in rules:
            if not r.ua_contains:
                return r.name
        return ip

    def request_client_name(self, ip: str | None, headers: Any) -> str:
        return self.client_name(
            ip, headers.get("user-agent"), headers.get(EXPLICIT_CLIENT_HEADER)
        )


def load_config(path: str | None = None) -> Config:
    p = Path(
        path
        or os.environ.get("ALICE_LLM_PROXY_CONFIG")
        or Path(__file__).resolve().parent.parent / "config.yaml"
    )
    raw = yaml.safe_load(p.read_text()) or {}
    return parse_config(raw)


def _parse_client_rules(ip: Any, v: Any) -> list[ClientRule]:
    """`clients:` value: a plain name, or a list of {name, ua_contains?}."""
    if isinstance(v, str):
        return [ClientRule(name=v)]
    if not isinstance(v, list) or not v:
        raise ValueError(f"clients[{ip!r}] must be a name or a non-empty list")
    out = []
    for e in v:
        if not isinstance(e, dict) or not e.get("name"):
            raise ValueError(f"clients[{ip!r}] entries need a name")
        ua = e.get("ua_contains") or []
        if isinstance(ua, str):
            ua = [ua]
        out.append(ClientRule(name=str(e["name"]), ua_contains=tuple(str(x) for x in ua)))
    return out


def parse_config(raw: dict[str, Any]) -> Config:
    backends = {}
    for name, b in (raw.get("backends") or {}).items():
        backends[name] = Backend(
            name=name,
            url=str(b["url"]).rstrip("/"),
            model=b.get("model"),
            slots=int(b.get("slots") or 0),
            affinity=bool(b.get("affinity", False)) and int(b.get("slots") or 0) > 0,
        )
    models = {}
    for m in raw.get("models") or []:
        if m["backend"] not in backends:
            raise ValueError(
                f"model {m['name']!r} references unknown backend {m['backend']!r}"
            )
        models[m["name"]] = Model(
            name=m["name"], backend=m["backend"], listed=bool(m.get("listed", False))
        )
    aff = raw.get("affinity") or {}
    ret = raw.get("retention") or {}
    return Config(
        backends=backends,
        models=models,
        clients={
            str(k): _parse_client_rules(k, v) for k, v in (raw.get("clients") or {}).items()
        },
        affinity_wait_s=float(aff.get("wait_s", 3.0)),
        affinity_poll_s=float(aff.get("poll_s", 0.25)),
        bodies_days=float(ret.get("bodies_days", 14)),
        metadata_days=float(ret.get("metadata_days", 90)),
    )
