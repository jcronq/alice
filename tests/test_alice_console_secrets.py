"""The console's Secrets page, server side: who may, when, and where the value
doesn't turn up. Every value is made up."""
from __future__ import annotations

import json
import logging
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
pytest.importorskip("fastapi")

from tests.test_alice_console_security import (  # noqa: E402
    LAN, LOCAL, PASSWORD, SoftAuthenticator, _client, _local_client, _login, _register, auth, main, needs_webauthn, sec,  # noqa: F401
)

VALUE = "made-up-Zq7vT4nK9wX2bL5cR8"
ORIGIN = {"origin": LOCAL}


@pytest.fixture
def world(auth, tmp_path, monkeypatch, caplog):  # noqa: F811
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("ALICE_SECRETS_DIR", str(tmp_path / "secrets"))
    monkeypatch.setattr(main, "ALICE_MIND", tmp_path / "mind")
    (tmp_path / "mind/inner/surface").mkdir(parents=True)
    c = _local_client()
    assert _login(c).status_code == 200
    return c


def save(c, name="github-token", value=VALUE, headers=ORIGIN, **kw):
    return c.post("/api/secrets/save", json={"name": name, "value": value, **kw}, headers=headers)


def grow_old(monkeypatch, seconds=sec.FRESH_AUTH_S + 1):
    now = time.time
    monkeypatch.setattr(sec.time, "time", lambda: now() + seconds)


def surfaces(tmp_path) -> list[str]:
    return [p.read_text() for p in sorted((tmp_path / "mind/inner/surface").iterdir())]


def test_save_replace_delete(world, tmp_path):
    r = save(world)
    assert r.json() == {"name": "github-token", "state": "new", "bytes": len(VALUE), "told": True}
    assert r.headers["cache-control"] == "no-store"
    assert (tmp_path / "secrets/github-token").read_text() == VALUE
    r = save(world, value="another")
    assert r.status_code == 409 and (tmp_path / "secrets/github-token").read_text() == VALUE
    assert save(world, value="another", replace=True).json()["state"] == "replaced"
    listed = world.get("/api/secrets")
    assert listed.headers["cache-control"] == "no-store"
    assert [(s["name"], s["bytes"]) for s in listed.json()["secrets"]] == [("github-token", 7)]
    assert 290 < listed.json()["fresh_for"] <= 300
    assert world.post("/api/secrets/delete", json={"name": "github-token"}, headers=ORIGIN).json()["state"] == "deleted"
    assert world.get("/api/secrets").json()["secrets"] == []
    told = surfaces(tmp_path)
    assert len(told) == 3 and all(t.startswith("---\ntype: secret\n") for t in told)
    assert f"Secret github-token received, {time.strftime('%Y-%m-%d')}" in "".join(told)


def test_alice_gets_a_turn_for_each_change_on_the_same_day(world, tmp_path):
    """Her surface watcher drops what looks like a repeat."""
    from alice_speaking.internal.surfaces import _dedup_key

    save(world)
    save(world, value="another", replace=True)
    keys = [_dedup_key(p) for p in (tmp_path / "mind/inner/surface").iterdir()]
    assert len(keys) == len(set(keys)) == 2 and None not in keys


def test_nothing_keeps_a_copy(world, tmp_path, caplog, capfd, monkeypatch):
    answers = [save(world), save(world), save(world, replace=True), save(world, name="a/b"), save(world, name=VALUE + "/"),
               save(world, value=VALUE * 9999),
               world.post("/api/secrets/save", content=f'{{"value": "{VALUE}', headers={**ORIGIN, "content-type": "application/json"}),
               world.post("/api/secrets/save", json=[VALUE], headers=ORIGIN),
               world.post("/api/secrets/save", json={"name": "x", "value": [VALUE]}, headers=ORIGIN),
               world.get("/api/secrets")]
    assert [r.status_code for r in answers] == [200, 409, 200, 400, 400, 400, 400, 400, 400, 200]

    def crash(_self, _name, value, **_kw):
        raise RuntimeError(f"can't write {value!r}")

    monkeypatch.setattr(main._secrets_page.SecretStore, "put", crash)
    answers.append(save(world))
    assert answers[-1].status_code == 500
    kept = sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*") if p.is_file() and VALUE.encode() in p.read_bytes())
    assert kept == ["secrets/.previous/github-token", "secrets/github-token"]
    out, err = capfd.readouterr()
    logged = caplog.text + "".join(repr(r.__dict__) for r in caplog.records)
    assert "secret github-token saved (new)" in logged and "RuntimeError" in logged
    assert VALUE not in logged + out + err + "".join(r.text + repr(r.headers) for r in answers)


def test_only_soon_after_signing_in(world, monkeypatch, tmp_path):
    grow_old(monkeypatch)
    assert world.get("/api/secrets").json()["fresh_for"] == 0
    for r in (save(world), world.post("/api/secrets/delete", json={"name": "x"}, headers=ORIGIN)):
        assert r.status_code == 403 and r.json()["detail"].startswith("fresh sign-in")
    assert not (tmp_path / "secrets").exists()
    assert world.post("/api/account/fresh/password", json={"password": "wrong"}).status_code == 403
    assert save(world).status_code == 403
    assert world.post("/api/account/fresh/password", json={"password": PASSWORD}).status_code == 200
    assert save(world).status_code == 200


def test_guessing_the_password_is_limited(world, monkeypatch):
    codes = [world.post("/api/account/fresh/password", json={"password": str(i)}).status_code for i in range(7)]
    assert codes == [403] * 5 + [429] * 2
    monkeypatch.setenv("ALICE_CONSOLE_PASSKEY_ONLY", "1")
    assert world.post("/api/account/fresh/password", json={"password": PASSWORD}).status_code == 403


@needs_webauthn
def test_a_passkey_renews_the_sign_in(world, monkeypatch):
    a = SoftAuthenticator()
    assert _register(world, a).status_code == 200
    grow_old(monkeypatch)
    assert save(world).status_code == 403
    good = a.get(world.post("/api/account/fresh/options").json(), LOCAL)
    assert world.post("/api/account/fresh/verify", json=good).status_code == 200
    assert save(world).status_code == 200
    assert world.post("/api/account/fresh/verify", json=good).status_code == 401   # once
    # What was asked for signing in doesn't count here, nor the other way round.
    login = a.get(_local_client().post("/login/passkey/options").json(), LOCAL)
    assert world.post("/api/account/fresh/verify", json=login).status_code == 401
    fresh = a.get(world.post("/api/account/fresh/options").json(), LOCAL)
    assert _local_client().post("/login/passkey/verify", json=fresh).status_code == 401


@needs_webauthn
def test_nobody_elses_passkey_will_do(world, monkeypatch):
    a = SoftAuthenticator()
    assert _register(world, a).status_code == 200
    real = sec._find_credential

    def of_katie(*args):
        found = real(*args)
        p = main._principals.Principal(id="katie", role="household", display_name="Katie", primary=False)
        return found and (p, *found[1:])

    monkeypatch.setattr(sec, "_find_credential", of_katie)
    opts = world.post("/api/account/fresh/options").json()
    assert world.post("/api/account/fresh/verify", json=a.get(opts, LOCAL)).status_code == 401


def test_owner_only(world, monkeypatch, tmp_path):
    assert _local_client().get("/api/secrets").status_code == 401
    assert save(_local_client()).status_code == 401
    for path in ("/api/secrets", "/api/secrets/save", "/api/secrets/delete"):
        assert not main._principals.route_allowed({"role": "household"}, "POST", path)
        assert not main._principals.route_allowed({"role": "household"}, "GET", path)
    katie = main._principals.Principal(id="katie", role="household", display_name="Katie", primary=False)
    monkeypatch.setattr(main, "_session_principal", lambda _s: katie)
    monkeypatch.setattr(main, "_session_route_allowed", lambda *_a: True)
    assert world.get("/api/secrets").status_code == 403 and save(world).status_code == 403
    assert not (tmp_path / "secrets").exists()


@pytest.mark.parametrize(
    "headers", [{}, {"origin": "https://evil.example"}, {"origin": "null"}, {**ORIGIN, "sec-fetch-site": "cross-site"}, {**ORIGIN, "sec-fetch-site": "same-site"}]
)
def test_from_another_page(world, headers, tmp_path):
    assert save(world, headers=headers).status_code == 403
    assert not (tmp_path / "secrets").exists()


def test_a_form_of_another_page_cannot_send_it(world):
    body = json.dumps({"name": "x", "value": VALUE})
    r = world.post("/api/secrets/save", content=body, headers={**ORIGIN, "content-type": "text/plain"})
    assert r.status_code == 415


def test_not_without_https(world, tmp_path):
    c = _client(LAN, base="http://10.20.30.177:8089")
    assert _login(c).status_code == 200
    r = save(c, headers={"origin": "http://10.20.30.177:8089"})
    assert r.status_code == 403 and "https" in r.json()["detail"] and not (tmp_path / "secrets").exists()


def test_a_huge_body_is_refused_before_it_is_read(world):
    assert save(world, value="x" * (main._SECRETS_MAX_BODY + 1)).status_code == 413


def test_saved_even_if_alice_cannot_be_told(world, tmp_path):
    (tmp_path / "mind/inner/surface").rmdir()
    assert save(world).json()["told"] is False
    assert (tmp_path / "secrets/github-token").read_text() == VALUE
