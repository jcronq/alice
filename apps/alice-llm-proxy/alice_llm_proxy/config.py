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
class Config:
    backends: dict[str, Backend]
    models: dict[str, Model]
    clients: dict[str, str] = field(default_factory=dict)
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

    def client_name(self, ip: str | None) -> str:
        if not ip:
            return "unknown"
        if ip in self.clients:
            return self.clients[ip]
        for k, v in self.clients.items():
            if k.endswith(".") and ip.startswith(k):
                return v
        return ip


def load_config(path: str | None = None) -> Config:
    p = Path(
        path
        or os.environ.get("ALICE_LLM_PROXY_CONFIG")
        or Path(__file__).resolve().parent.parent / "config.yaml"
    )
    raw = yaml.safe_load(p.read_text()) or {}
    return parse_config(raw)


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
        clients={str(k): str(v) for k, v in (raw.get("clients") or {}).items()},
        affinity_wait_s=float(aff.get("wait_s", 3.0)),
        affinity_poll_s=float(aff.get("poll_s", 0.25)),
        bodies_days=float(ret.get("bodies_days", 14)),
        metadata_days=float(ret.get("metadata_days", 90)),
    )
