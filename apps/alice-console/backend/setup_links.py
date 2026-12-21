"""One-time passkey setup links: how a person gets their first passkey (or
a new one after losing a phone) once passwords are off.

* **Home links** (``https://console.jcronq.com/setup#<token>``) are
  minted on the console host by ``scripts/setup_link.py`` (or
  ``add_principal.py``). They work only over https from the home network
  (security.is_lan_request: the home-proxy listener + a LAN client
  address, never the tunnel). ``--break-glass`` mints one for
  ``console-home.jcronq.com`` instead (internet outage).
* **Away-from-home links** (same address) are minted by a person already
  signed in at home with a fresh sign-in
  (``POST /api/account/setup-link/remote``), live 15 minutes, and work at
  home, or through the tunnel when Cloudflare Access's verified email for
  the request is that person's ``email`` in principals.yaml.

Entries carry ``rp`` (the passkey RP / address) and ``via`` (``home`` or
``away``). Entries from before split-horizon have no ``via``: an ``rp`` of
console.jcronq.com was an away link then, anything else a home link.

Tokens: 32 random bytes in the URL *fragment* (never sent in a request
line, so never in a proxy log), stored only as sha256 in
``setup-links.json`` (600) next to auth.json, single use, expiring. A
link enrolls a passkey for its principal and signs that browser in.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import threading
import time
from pathlib import Path
from types import ModuleType
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response

from . import security as sec

HOME_TTL_MAX_S = 7 * 24 * 3600
REMOTE_TTL_S = 15 * 60
_LOCK = threading.Lock()


def store_path(auth_file: Path) -> Path:
    return auth_file.with_name("setup-links.json")


def _h(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _load(auth_file: Path) -> list[dict[str, Any]]:
    p = store_path(auth_file)
    if not p.exists():
        return []
    try:
        rows = json.loads(p.read_text()).get("tokens") or []
    except (OSError, ValueError):
        return []
    now = time.time()
    return [r for r in rows if isinstance(r, dict) and float(r.get("exp") or 0) > now]


def _save(auth_file: Path, rows: list[dict[str, Any]]) -> None:
    sec.write_private_json(store_path(auth_file), {"tokens": rows})


def mint(auth_file: Path, principal_id: str, rp_id: str, ttl_s: float, by: str, via: str = "home") -> str:
    if via not in ("home", "away"):
        raise ValueError("via must be home or away")
    if not 0 < ttl_s <= HOME_TTL_MAX_S:
        raise ValueError("ttl out of range")
    token = secrets.token_urlsafe(32)
    with _LOCK:
        rows = _load(auth_file)
        rows.append({
            "h": _h(token), "p": principal_id, "rp": rp_id, "via": via, "exp": time.time() + ttl_s,
            "created": sec._now_iso(), "by": by,
        })
        _save(auth_file, rows)
    return token


def url_for(rp_id: str, token: str) -> str:
    return f"https://{rp_id}/setup#{token}"


def lookup(auth_file: Path, token: Any) -> dict[str, Any] | None:
    if not isinstance(token, str) or not 20 <= len(token) <= 128:
        return None
    h = _h(token)
    return next((r for r in _load(auth_file) if secrets.compare_digest(r.get("h", ""), h)), None)


def consume(auth_file: Path, token: str) -> dict[str, Any] | None:
    """Remove and return the entry: exactly one caller ever gets it."""
    h = _h(token)
    with _LOCK:
        rows = _load(auth_file)
        hit = next((r for r in rows if secrets.compare_digest(r.get("h", ""), h)), None)
        if hit is None:
            return None
        _save(auth_file, [r for r in rows if r is not hit])
        return hit


def revoke_for(auth_file: Path, principal_id: str) -> int:
    with _LOCK:
        rows = _load(auth_file)
        keep = [r for r in rows if r.get("p") != principal_id]
        _save(auth_file, keep)
        return len(rows) - len(keep)


def link_via(entry: dict[str, Any]) -> str:
    via = entry.get("via")
    if via in ("home", "away"):
        return via
    return "away" if entry.get("rp") == sec.TUNNEL_RP_ID else "home"


def _context(request: Request, entry: dict[str, Any], principal: Any) -> tuple[str, str]:
    """(rp_id, origin) if this request may use this link, else 4xx. The
    host must be the link's own address over https. Any link works from the
    home network (decided by listener + client address, not the hostname);
    off it, only an away link through the tunnel, and only when Access
    vouches for this person."""
    rp_id, origin = sec.passkey_rp(request)
    if rp_id != entry.get("rp"):
        raise HTTPException(status_code=400, detail=f"open this link on https://{entry.get('rp')}")
    if sec.is_lan_request(request):
        return rp_id, origin
    if link_via(entry) != "away" or not sec.via_tunnel(request):
        raise HTTPException(status_code=403, detail="this link only works on the home network")
    who = (request.headers.get("cf-access-authenticated-user-email") or "").strip().lower()
    if not principal.email or not who or not secrets.compare_digest(who, principal.email):
        raise HTTPException(status_code=403, detail="this link is for someone else's sign-in")
    return rp_id, origin


def register(app: FastAPI, m: ModuleType, frontend_dir: Path) -> None:
    pr = m._principals

    for name, ctype in (("setup.js", "application/javascript"),):
        def _asset(name: str = name, ctype: str = ctype) -> Response:
            return FileResponse(frontend_dir / name, media_type=ctype)

        app.add_api_route(f"/{name}", _asset, methods=["GET"], include_in_schema=False)

    @app.get("/setup", include_in_schema=False)
    async def setup_page() -> Response:
        return Response(m.versioned_html("setup.html"), media_type="text/html",
                        headers={"Cache-Control": "no-cache"})

    def _entry_and_principal(request: Request, token: Any, ip: str) -> tuple[dict[str, Any], Any]:
        entry = lookup(m.AUTH_FILE, token)
        p = m._principals_map().get(str((entry or {}).get("p") or ""))
        if entry is None or p is None:
            sec.LIMITER.fail(ip, global_cap=False)
            raise HTTPException(status_code=401, detail="this setup link isn't valid (used, expired, or mistyped)")
        return entry, p

    @app.post("/setup/passkey/options")
    async def setup_options(request: Request) -> Response:
        ip = sec.LIMITER.guard(request, global_cap=False)
        wa = sec._webauthn()
        from webauthn.helpers import base64url_to_bytes, bytes_to_base64url  # noqa: PLC0415
        from webauthn.helpers.structs import (  # noqa: PLC0415
            AuthenticatorAttachment,
            AuthenticatorSelectionCriteria,
            PublicKeyCredentialDescriptor,
            ResidentKeyRequirement,
            UserVerificationRequirement,
        )

        body = await request.json()
        token = body.get("token") if isinstance(body, dict) else None
        entry, p = _entry_and_principal(request, token, ip)
        rp_id, _origin = _context(request, entry, p)
        pk_file = pr.passkeys_path(m.AUTH_FILE, p)
        store = json.loads(pk_file.read_text()) if pk_file.exists() else {"user_id": None, "credentials": []}
        if not store.get("user_id"):
            store["user_id"] = bytes_to_base64url(secrets.token_bytes(32))
            pk_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            sec.write_private_json(pk_file, store)
        username = m._load_auth_for(p).get("username") or p.id
        opts = wa.generate_registration_options(
            rp_id=rp_id,
            rp_name="alice-console",
            user_name=username,
            user_display_name=p.display_name,
            user_id=base64url_to_bytes(store["user_id"]),
            authenticator_selection=AuthenticatorSelectionCriteria(
                authenticator_attachment=AuthenticatorAttachment.PLATFORM,
                resident_key=ResidentKeyRequirement.PREFERRED,
                user_verification=UserVerificationRequirement.REQUIRED,
            ),
            exclude_credentials=[
                PublicKeyCredentialDescriptor(id=base64url_to_bytes(c["id"]))
                for c in store["credentials"] if c.get("rp_id") == rp_id
            ],
        )
        sec.CHALLENGES.setup.add(bytes_to_base64url(opts.challenge), f"setup:{p.id}:{entry['h']}", rp_id)
        return Response(wa.options_to_json(opts), media_type="application/json")

    @app.post("/setup/passkey/verify")
    async def setup_verify(request: Request) -> Response:
        ip = sec.LIMITER.guard(request, global_cap=False)
        wa = sec._webauthn()
        from webauthn.helpers import base64url_to_bytes, bytes_to_base64url  # noqa: PLC0415

        body = await request.json()
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="bad request")
        token = body.get("token")
        entry, p = _entry_and_principal(request, token, ip)
        rp_id, origin = _context(request, entry, p)
        cred = body.get("credential")
        if not isinstance(cred, dict):
            raise HTTPException(status_code=400, detail="credential required")
        challenge = sec._challenge_of(cred)
        if not sec.CHALLENGES.setup.take(challenge, f"setup:{p.id}:{entry['h']}", rp_id):
            raise HTTPException(status_code=400, detail="challenge expired — try again")
        try:
            v = wa.verify_registration_response(
                credential=cred,
                expected_challenge=base64url_to_bytes(challenge),
                expected_rp_id=rp_id,
                expected_origin=origin,
                require_user_verification=True,
            )
        except Exception as e:
            m.log.warning("setup-link passkey rejected: %s", type(e).__name__)
            raise HTTPException(status_code=400, detail="passkey setup failed")
        new_id = bytes_to_base64url(v.credential_id)
        if sec._find_credential(m, new_id, rp_id) is not None:
            raise HTTPException(status_code=400, detail="passkey setup failed")
        # Single use: whoever consumes it first wins; the loser stores nothing.
        if consume(m.AUTH_FILE, token) is None:
            raise HTTPException(status_code=401, detail="this setup link was already used")
        pk_file = pr.passkeys_path(m.AUTH_FILE, p)
        store = json.loads(pk_file.read_text()) if pk_file.exists() else {"user_id": None, "credentials": []}
        label = str(body.get("label") or "").strip()[:60] or f"passkey {sec._now_iso()[:10]}"
        store["credentials"].append({
            "id": new_id,
            "public_key": bytes_to_base64url(v.credential_public_key),
            "sign_count": v.sign_count,
            "transports": (cred.get("response") or {}).get("transports") or [],
            "rp_id": rp_id,
            "label": label,
            "created": sec._now_iso(),
            "last_used": sec._now_iso(),
            "via": "setup-link",
        })
        sec.write_private_json(pk_file, store)
        sec.LIMITER.success(ip)
        m.log.warning("setup link used: new passkey for %s on %s from %s", p.id, rp_id, ip)
        resp = JSONResponse({"ok": True, "redirect": "/"})
        m._issue_session(request, resp, m._load_auth_for(p), p, auth_at=time.time())
        return resp

    @app.post("/api/account/setup-link/remote")
    async def remote_link(request: Request, s: dict[str, Any] = Depends(m.require_session)) -> dict[str, Any]:
        """A 15-minute link to add a passkey on another device, minted from a
        fresh sign-in at home. It works at home, or away through Cloudflare
        Access, which must say it's this person."""
        sec.require_fresh(s)
        sec.passkey_rp(request)
        if not sec.is_lan_request(request):
            raise HTTPException(status_code=403, detail=f"do this at home on {sec.HOME_URL}")
        p = m._session_principal(s)
        if not p.email:
            raise HTTPException(status_code=400, detail="no Cloudflare sign-in email on file for this account")
        token = mint(m.AUTH_FILE, p.id, sec.TUNNEL_RP_ID, REMOTE_TTL_S, f"session:{p.id}", via="away")
        m.log.warning("away-from-home setup link minted for %s", p.id)
        return {"url": url_for(sec.TUNNEL_RP_ID, token), "expires_in": REMOTE_TTL_S}
