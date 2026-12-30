"""Real push to the iPhone app (jcronq/alice-ios), through Apple's push service (APNs).

It works once the owner has put a key there, which only he can make (developer.apple.com, Keys, "Apple Push
Notification service"): ``<auth dir>/apns/AuthKey_<key id>.p8``, the file as Apple gives it. There is nothing else to set:
which app, team and server it is, the app itself says when it registers. Without a key everything is as before.

* **Devices** — ``<auth dir>/app-devices.json`` (mode 600): the phone's token, whose it is, and what it was last told.
* Apple wants HTTP/2, and a signed token that is between 20 and 60 minutes old
  (developer.apple.com/documentation/usernotifications/establishing-a-token-based-connection-to-apns).

What is sent to whom, and when, is task_alerts.py's.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

from . import push

log = logging.getLogger("alice-console.apns")

KEY_FILE = re.compile(r"AuthKey_([A-Z0-9]{10})\.p8")
FIELDS = {"token": re.compile(r"(?:[0-9a-f]{2}){32,100}"), "topic": re.compile(r"[A-Za-z0-9.-]{3,155}"), "team": re.compile(r"[A-Z0-9]{10}")}
HOSTS = {True: "https://api.sandbox.push.apple.com", False: "https://api.push.apple.com"}
JWT_S = 45 * 60
MAX_DEVICES = 10
GONE = {"Unregistered", "ExpiredToken", "BadDeviceToken", "DeviceTokenNotForTopic"}      # Apple: don't try again

#: (host, path, headers, body) -> (status, Apple's reason)
Sender = Callable[[str, str, dict[str, str], bytes], Awaitable[tuple[int, str]]]


async def http2_sender(host: str, path: str, headers: dict[str, str], body: bytes) -> tuple[int, str]:
    import httpx  # noqa: PLC0415

    async with httpx.AsyncClient(http2=True, http1=False, timeout=15) as c:
        r = await c.post(host + path, headers=headers, content=body)
    try:
        return r.status_code, str(r.json().get("reason") or "")
    except ValueError:
        return r.status_code, ""


def provider_token(pem: bytes, key_id: str, team: str, now: float) -> str:
    from cryptography.hazmat.primitives import hashes, serialization  # noqa: PLC0415
    from cryptography.hazmat.primitives.asymmetric import ec, utils  # noqa: PLC0415

    def part(d: dict) -> str:
        return push._b64u(json.dumps(d, separators=(",", ":")).encode())

    text = f"{part({'alg': 'ES256', 'kid': key_id})}.{part({'iss': team, 'iat': int(now)})}"
    key = serialization.load_pem_private_key(pem, password=None)
    r, s = utils.decode_dss_signature(key.sign(text.encode(), ec.ECDSA(hashes.SHA256())))
    return f"{text}.{push._b64u(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"


class Apns:
    def __init__(self, folder: Callable[[], Path], sender: Sender = http2_sender, clock: Callable[[], float] = time.time) -> None:
        self._folder, self.sender, self.clock = folder, sender, clock
        self._jwt: dict[tuple[str, str], tuple[float, str]] = {}

    # ─── the key ───

    def key(self) -> tuple[str, Path] | None:
        found = sorted((p.stat().st_mtime, m[1], p) for p in (self._folder() / "apns").glob("*.p8") if (m := KEY_FILE.fullmatch(p.name)))
        return found[-1][1:] if found else None

    def _bearer(self, key_id: str, path: Path, team: str) -> str:
        at, token = self._jwt.get((key_id, team), (0.0, ""))
        if not token or not 0 <= self.clock() - at < JWT_S:
            token = provider_token(path.read_bytes(), key_id, team, self.clock())
            self._jwt[(key_id, team)] = (self.clock(), token)
        return token

    # ─── devices ───

    def _load(self) -> list[dict[str, Any]]:
        try:
            return json.loads((self._folder() / "app-devices.json").read_text())
        except FileNotFoundError:
            return []
        except ValueError:
            log.warning("apns: unreadable app-devices.json, starting empty")
            return []

    def _save(self, devices: list[dict[str, Any]]) -> None:
        push._write_private_json(self._folder() / "app-devices.json", devices)

    def register(self, user: str, d: dict[str, Any]) -> None:
        """The phone has one owner: whoever is signed in there now."""
        for k, pattern in FIELDS.items():
            if not isinstance(d.get(k), str) or not pattern.fullmatch(d[k]):
                raise ValueError(f"bad {k}")
        if not isinstance(d.get("sandbox"), bool):
            raise ValueError("bad sandbox")
        rec = {"id": "app-" + hashlib.sha256(d["token"].encode()).hexdigest()[:16], "user": user, "created": push._now_iso(),
               **{k: d[k] for k in (*FIELDS, "sandbox")}}
        devices = self._load()
        old = next((x for x in devices if x["token"] == d["token"]), None)
        if old and all(old[k] == rec[k] for k in ("user", *FIELDS, "sandbox")):
            return
        devices = [x for x in devices if x["token"] != d["token"]]
        mine = [x for x in devices if x["user"] == user]
        for x in mine[:max(0, len(mine) - MAX_DEVICES + 1)]:
            devices.remove(x)
        self._save([*devices, rec])

    def forget(self, user: str) -> None:
        """He has signed out everywhere else. The app he still uses registers again by itself."""
        devices = self._load()
        if len(keep := [x for x in devices if x["user"] != user]) != len(devices):
            self._save(keep)

    def of(self, user: str) -> list[dict[str, Any]]:
        """His phones that can be reached: none as long as there is no key."""
        mine = [x for x in self._load() if x["user"] == user]
        return mine if mine and self.key() else []

    def remember(self, dev_id: str, shows: dict[str, Any]) -> None:
        devices = self._load()
        for x in devices:
            if x["id"] == dev_id and x.get("shows") != shows:
                x["shows"] = shows
                self._save(devices)

    # ─── sending ───

    async def send(self, dev: dict[str, Any], payload: dict[str, Any], *, collapse: str = "", ttl: int = push.TASK_TTL_S, urgent: bool = True) -> bool:
        if (key := self.key()) is None:
            return False
        headers = {"apns-topic": dev["topic"], "apns-push-type": "alert", "apns-priority": "10" if urgent else "5",
                   "apns-expiration": str(int(self.clock()) + ttl)}
        if collapse:
            headers["apns-collapse-id"] = collapse if len(collapse) <= 64 else hashlib.sha256(collapse.encode()).hexdigest()
        try:
            headers["authorization"] = "bearer " + self._bearer(*key, dev["team"])
            status, reason = await self.sender(HOSTS[dev["sandbox"]], f"/3/device/{dev['token']}", headers, json.dumps(payload, ensure_ascii=False).encode())
        except Exception as e:  # noqa: BLE001 — the kind only: a message might quote the address, which has the token
            log.warning("apns: not sent: %s", type(e).__name__)
            return False
        if status == 200:
            return True
        log.warning("apns: Apple answered %s %s", status, reason)
        if status == 410 or reason in GONE:
            self._save([x for x in self._load() if x["id"] != dev["id"]])
        elif status == 403:
            self._jwt.clear()
        return False
