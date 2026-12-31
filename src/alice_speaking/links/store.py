"""The partners, our own key and the switch: one JSON file, mode 600, in a folder the app's container doesn't have.

It isn't in the mind, so it is in no git and no backup of the mind: a restore brings no removed partner back.
"""
from __future__ import annotations

import base64
import json
import os
import re
import unicodedata
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Optional

from .identity import Identity

MAX_NAME = 40


def clean_name(raw: object) -> str:
    """A name somebody else chose, as it may stand in the app and in a prompt: letters, digits and a little more, one line."""
    text = unicodedata.normalize("NFC", raw if isinstance(raw, str) else "")[:200]
    text = "".join(c if c.isalnum() or c in " '’.-" else " " for c in text)
    return " ".join(text.split())[:MAX_NAME].strip()


def slug(name: str) -> str:
    plain = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "_", re.sub(r"['’]", "", plain)).strip("_")[:32] or "partner"


@dataclass
class Partner:
    id: str
    name: str
    cert: bytes
    #: Where we dial. Empty: they dial us.
    address: str = ""
    made: float = 0.0
    #: Our owner has said that it is them, and theirs that it is us.
    mine: bool = False
    theirs: bool = False
    paused: bool = False
    #: They have ended it. Kept so that the owner sees it; trusted no more.
    ended: bool = False
    #: When the line was last seen up, and when a message last went over it.
    seen: float = 0.0
    used: float = 0.0

    @property
    def confirmed(self) -> bool:
        return self.mine and self.theirs and not self.ended


@dataclass
class Store:
    path: Path
    enabled: bool = False
    name: str = ""
    address: str = ""
    seed: bytes = b""
    partners: list[Partner] = field(default_factory=list)

    @classmethod
    def load(cls, path: Path) -> "Store":
        """``ValueError`` / ``OSError`` if the file is there and can't be read: then nothing is switched on."""
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return cls(path)
        try:
            known = {f.name for f in fields(Partner)}
            partners = [Partner(**{**{k: v for k, v in p.items() if k in known}, "cert": base64.b64decode(p["cert"])})
                        for p in data["partners"]]
            return cls(path, data["enabled"] is True, str(data["name"]), str(data["address"]),
                       base64.b64decode(data["seed"]), partners)
        except (KeyError, TypeError, AttributeError) as exc:
            raise ValueError(f"{path.name} isn't readable") from exc

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        data = {"enabled": self.enabled, "name": self.name, "address": self.address,
                "seed": base64.b64encode(self.seed).decode(),
                "partners": [{**asdict(p), "cert": base64.b64encode(p.cert).decode()} for p in self.partners]}
        tmp = self.path.with_name(self.path.name + ".tmp")
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)

    def identity(self) -> Identity:
        """Ours, made the first time it is needed."""
        if not self.seed:
            self.seed = os.urandom(32)
            self.save()
        return Identity.from_seed(self.seed)

    def get(self, pid: str) -> Optional[Partner]:
        return next((p for p in self.partners if p.id == pid), None)

    def by_cert(self, cert: bytes) -> Optional[Partner]:
        return next((p for p in self.partners if p.cert == cert), None)

    def add(self, name: str, cert: bytes, address: str, now: float) -> Partner:
        """A new partner nobody has confirmed. The same certificate again takes the old one's place."""
        old = self.by_cert(cert)
        base = "link_" + slug(name)
        pid, n = old.id if old else base, 2
        while old is None and self.get(pid) is not None:
            pid, n = f"{base}_{n}", n + 1
        new = Partner(pid, name, cert, address, made=now)
        self.partners = [p for p in self.partners if p is not old] + [new]
        self.save()
        return new

    def drop(self, pid: str) -> None:
        self.partners = [p for p in self.partners if p.id != pid]
        self.save()
