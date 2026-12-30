"""Asking a service whether it takes a key, by a request that changes nothing.

What comes back is our own sentences: nothing a service writes gets out of here
except the account's name, and that with the key masked. Redirects aren't followed,
so a key goes only to the address it is meant for. Standard library only.
"""
from __future__ import annotations

import http.client
import json
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

TIMEOUT_S = 12
WORKS, REFUSED, UNCLEAR, UNTESTED = "works", "refused", "unclear", "untested"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_a: Any, **_k: Any) -> None:
        return None


_open = urllib.request.build_opener(_NoRedirect).open


def _get(url: str, headers: dict[str, str]) -> tuple[int, dict[str, str], Any]:
    """``(status, headers in lower case, JSON or None)``; status 0: no answer."""
    req = urllib.request.Request(url, headers={"User-Agent": "alice-console", "Accept": "application/json", **headers})
    try:
        r = _open(req, timeout=TIMEOUT_S)
    except urllib.error.HTTPError as e:
        r = e
    except (OSError, ValueError, http.client.HTTPException):      # its text may quote a header
        return 0, {}, None
    with r:
        try:
            body = json.loads(r.read(1 << 18))
        except (OSError, ValueError, http.client.HTTPException):
            body = None
        return r.status, {k.lower(): v for k, v in r.headers.items()}, body


def _day(text: Any) -> str | None:
    m = re.match(r"(\d{4}-\d\d-\d\d)", str(text or ""))
    return m[1] if m else None


def _nice(day: str) -> str:
    d = datetime.strptime(day, "%Y-%m-%d")
    return f"{d.day} {d:%B %Y}"


def days_left(day: str, now: float | None = None) -> int:
    today = datetime.fromtimestamp(time.time() if now is None else now, timezone.utc).date()
    return (datetime.strptime(day, "%Y-%m-%d").date() - today).days


def result(state: str, text: str, **more: Any) -> dict[str, Any]:
    return {"state": state, "text": text, **{k: v for k, v in more.items() if v}}


def _no_answer(name: str, status: int) -> dict[str, Any]:
    if not status:
        return result(UNCLEAR, f"{name} can't be reached, so nobody knows whether it works.")
    return result(UNCLEAR, f"{name} gave no clear answer ({status}), so nobody knows whether it works.")


def _until(day: str | None) -> str:
    if not day:
        return ""
    return f" It runs out on {_nice(day)}." if days_left(day) >= 0 else f" It ran out on {_nice(day)}."


def github(s: dict, v: dict[str, str]) -> dict[str, Any]:
    status, h, body = _get(s["test"]["url"], {"Authorization": f"Bearer {v['token']}", "X-GitHub-Api-Version": "2022-11-28"})
    if status == 401:
        return result(REFUSED, "GitHub doesn't accept this key.")
    if status != 200 or not isinstance(body, dict):
        return _no_answer("GitHub", status)
    login = body.get("login")
    login = login if isinstance(login, str) and re.fullmatch(r"[A-Za-z0-9-]{1,60}(\[bot\])?", login) else None
    text = f"Works. Signed in as {login}." if login else "Works."
    missing, day = [], _day(h.get("github-authentication-token-expiration"))
    scopes = h.get("x-oauth-scopes")
    if scopes is not None and not v["token"].startswith("github_pat_"):     # the fine-grained kind has none
        have = {x.strip() for x in scopes.split(",")}
        missing = [r["text"] for r in s.get("rights", []) if r.get("id") and r["id"] not in have]
        text += "".join(f" The right to {m} is missing." for m in missing)
    else:
        text += " GitHub doesn't say which rights this kind of key has."
    return result(WORKS, text + _until(day), login=login, expires=day, missing=missing)


def cloudflare(s: dict, v: dict[str, str]) -> dict[str, Any]:
    status, _h, body = _get(s["test"]["url"], {"Authorization": f"Bearer {v['token']}"})
    if status in (400, 401, 403):
        return result(REFUSED, "Cloudflare doesn't accept this key.")
    got = body.get("result") if isinstance(body, dict) else None
    if status != 200 or not isinstance(got, dict):
        return _no_answer("Cloudflare", status)
    if got.get("status") != "active":
        return result(REFUSED, "Cloudflare knows this key, but it is switched off or has run out.")
    day = _day(got.get("expires_on"))
    return result(WORKS, "Works. Cloudflare doesn't say here which rights it has." + _until(day), expires=day)


def arr(s: dict, v: dict[str, str]) -> dict[str, Any]:
    name, address = s["name"], v.get("address", "")
    if not address:
        return result(UNTESTED, f"The address of {name} isn't saved with the key, so it can't be tested.")
    url = urlsplit(address if "://" in address else f"http://{address}")
    try:
        port = url.port
    except ValueError:
        port = -1
    if url.scheme not in ("http", "https") or not url.hostname or url.username or port == -1:
        return result(UNCLEAR, "The address isn't one a browser could open.")
    host = f"[{url.hostname}]" if ":" in url.hostname else url.hostname
    if port is None and "://" not in address:
        port = s["test"]["port"]
    base = f"{url.scheme}://{host}{f':{port}' if port else ''}{url.path.rstrip('/')}"
    status, _h, body = _get(base + s["test"]["path"], {"X-Api-Key": v["key"]})
    if status == 401:
        return result(REFUSED, f"{name} doesn't accept this key.")
    if status != 200 or not isinstance(body, dict) or "version" not in body:
        return _no_answer(name, status)
    return result(WORKS, "Works.")


_KINDS = {"github": github, "cloudflare": cloudflare, "arr": arr}


def testable(s: dict) -> bool:
    return s.get("test", {}).get("kind") in _KINDS


def run(s: dict, values: dict[str, str]) -> dict[str, Any]:
    """Test the values of service ``s``: ``{state, text, login?, expires?, missing?}``."""
    need = [f["id"] for f in s["fields"] if not f.get("optional")]
    if not testable(s):
        return result(UNTESTED, s.get("test", {}).get("why") or "There is no simple test for it.")
    if any(not values.get(f) for f in need):
        return result(UNCLEAR, "A field is missing, so it can't be tested.")
    if any("\n" in x or not x.isascii() for x in values.values()):
        return result(UNCLEAR, "There is a character in it that no key has, so it can't be tested.")
    return _KINDS[s["test"]["kind"]](s, values)
