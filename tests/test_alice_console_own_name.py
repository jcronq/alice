"""The owner's two names in the app: a new sign-in name loses nothing and signs nobody out, and
what Alice calls them is another matter (backend/own_name.py)."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "apps" / "alice-console"))

main = pytest.importorskip("backend.main")
from fastapi.testclient import TestClient  # noqa: E402

from backend import avatar, clips, first_run, own_name, parts, voice  # noqa: E402
from backend import principals as pr  # noqa: E402
from backend import security as sec  # noqa: E402
from backend.calls.kept import Kept  # noqa: E402
from backend.playing.places import Places  # noqa: E402

LAN = ("192.168.1.20", 50000)
PASSWORD = "four words in a row"
SHOWN = frozenset({"chat", "tasks", "activity", "about", "config", "services", "credentials"})
PERSONAE = """# who is who
agent:
  name: Alice
  voice:
    rules:
      - "Be brief."
user:
  # Replace with your name.
  name: Robin
  # pronouns: they/them
"""
PEOPLE = """principals:
  {owner}:
    role: owner
    primary: true
    display_name: Robin
  kim:
    role: household
    display_name: Kimberly
"""


def signin(name: str, key: str = "a2V5LW9mLXRoZS1vd25lcg", **more) -> dict:
    salt = b"0123456789abcdef"
    return {"username": name, "hash": main._b64e(main._scrypt(PASSWORD, salt)), "salt": main._b64e(salt),
            "session_key": key, **more}


@pytest.fixture
def app(tmp_path, monkeypatch):
    """The folder with the sign-ins, and a mind beside it."""
    cfg, mind = tmp_path / "cfg", tmp_path / "mind"
    cfg.mkdir()
    for d in ("config", "inner/status-server", "cortex-memory/people"):
        (mind / d).mkdir(parents=True)
    (mind / "personae.yml").write_text(PERSONAE)
    monkeypatch.setattr(main, "AUTH_FILE", cfg / "auth.json")
    monkeypatch.setattr(main, "ALICE_MIND", mind)
    monkeypatch.setattr(main, "_KEPT", Kept(tmp_path / "private"))
    monkeypatch.setattr(clips, "CLIPS_DIR", tmp_path / "clips")
    monkeypatch.setattr(voice, "SETTINGS_FILE", tmp_path / "voice" / "voice.json")
    monkeypatch.delenv("ALICE_CONSOLE_PRINCIPALS", raising=False)
    monkeypatch.delenv("ALICE_CONSOLE_PASSKEY_ONLY", raising=False)
    main.app.dependency_overrides.pop(main.require_session, None)
    pr.REGISTRY.clear()
    for limiter in (sec.LIMITER, sec.PRINCIPAL_LIMITER):
        limiter.reset()
    yield cfg
    pr.REGISTRY.clear()
    for limiter in (sec.LIMITER, sec.PRINCIPAL_LIMITER):
        limiter.reset()


def client() -> TestClient:
    return TestClient(main.app, client=LAN, base_url="http://192.168.1.5:8089", follow_redirects=False)


def signed_in(name: str) -> TestClient:
    c = client()
    assert c.post("/login", data={"username": name, "password": PASSWORD}).status_code == 200
    return c


def rename(c: TestClient, name: str, current: str = PASSWORD, **more):
    return c.post("/api/account/sign-in-name", json={"name": name, "current": current, **more})


def household(cfg: Path, owner: str = "robin") -> None:
    (cfg / "principals.yaml").write_text(PEOPLE.format(owner=owner))
    (cfg / "users/kim").mkdir(parents=True)
    (cfg / "users/kim/auth.json").write_text(json.dumps(signin("kim", "a2V5LW9mLWtpbQ")))
    pr.REGISTRY.clear()


def fill(cfg: Path, c: TestClient, who: str, kept_as: str) -> None:
    """Something in everything that is kept for a person. ``kept_as``: what picture and alerts
    hang on in an install from before."""
    p = main._principals_map()[who]
    store = {"user_id": "dXNlcg", "credentials": [{"id": f"cred-{who}", "public_key": "x", "sign_count": 1, "rp_id": "pc.example.ts.net",
                                                    "label": f"{who}'s phone", "created": "2026-01-01", "last_used": None}]}
    sec.write_private_json(pr.passkeys_path(main.AUTH_FILE, p), store)
    avatar._write_atomic(avatar.avatar_path(main, kept_as), b"RIFF picture of " + who.encode())
    main.app.state.push.store.upsert(kept_as, {
        "endpoint": f"https://web.push.apple.com/{who}", "keys": {"p256dh": "B" * 87, "auth": "A" * 22}}, f"{who}'s phone")
    clips.save(b"RIFF" + b"\0" * 60, {"text": f"said by {who}"}, of="" if p.primary else p.id)
    main._KEPT.put(p.id, "call-0123456789abcdef", "row-1", f"private words of {who}", "them")
    Places(voice.SETTINGS_FILE.parent / "audio", p.id).save("a-book", {"file": 3, "at": 71.5})


def theirs(c: TestClient, who: str) -> dict:
    """All of it, as they get it."""
    out = {url: c.get(url) for url in ("/api/account/passkeys", "/api/push/subscriptions", "/api/account/avatar", "/api/voice/clips/list",
                                       "/api/calls/private")}
    got = {url: (r.status_code, r.content) for url, r in out.items()}
    me = c.get("/api/me").json()
    return got | {"me": {k: me[k] for k in ("principal", "role", "avatar_version", "chat_react")},
                  "page": re.search(r'data-person="(\w*)"', c.get("/").text)[1],
                  "chat": main._chat_thread(main._session_payload(c.cookies.get(main.SESSION_COOKIE))),
                  "recordings": clips.folder("" if main._principals_map()[who].primary else who),
                  "book": Places(voice.SETTINGS_FILE.parent / "audio", me["principal"]).get("a-book"),
                  "calls": main._KEPT.calls(me["principal"])}


def files(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def all_there(got: dict, who: str) -> None:
    assert f"{who}'s phone".encode() in got["/api/account/passkeys"][1]
    if got["me"]["role"] == "owner":                                  # nobody else has alerts
        assert f"{who}'s phone".encode() in got["/api/push/subscriptions"][1]
    assert got["/api/account/avatar"] == (200, b"RIFF picture of " + who.encode())
    assert f"said by {who}".encode() in got["/api/voice/clips/list"][1]
    assert json.loads(got["/api/calls/private"][1])["calls"] and got["book"]["at"] == 71.5


@pytest.mark.parametrize("install", ["alone, from before", "alone, new", "with others", "with others, another id"])
def test_a_new_name_loses_nothing(app, tmp_path, install) -> None:
    """Everything a person has is there first; afterwards they, the other device and the other person see the same."""
    owner, name = "robin", "robin"
    if install == "alone, new":
        c = client()
        assert c.post("/api/first-run", json={"code": first_run.mint(app / "auth.json"), "name": "Robin", "password": PASSWORD}).status_code == 200
        assert json.loads((app / "auth.json").read_text())["id"] == "robin"
    else:
        if install == "with others, another id":
            owner, name = "boss", "Robin-R"                           # picture and alerts hung on the name
        (app / "auth.json").write_text(json.dumps(signin(name)))
        if install.startswith("with others"):
            household(app, owner)
    here, there = signed_in(name), signed_in(name)
    fill(app, here, owner, kept_as=name)
    other = None
    if install.startswith("with others"):
        other = signed_in("kim")
        fill(app, other, "kim", kept_as="kim")
        kims = theirs(other, "kim")
        all_there(kims, "kim")
    own_name.settle(main)                                             # as when the console starts
    before, on_disk = theirs(here, owner), files(tmp_path)
    all_there(before, owner)

    done = rename(here, "Max")
    assert done.status_code == 200 and done.json()["sign_in"] == "max"

    after = files(tmp_path)
    assert {f for f in on_disk | after if on_disk.get(f) != after.get(f)} == {"cfg/auth.json"}        # nothing else was touched
    old, new = json.loads(on_disk["cfg/auth.json"]), json.loads(after["cfg/auth.json"])
    assert new == {**old, "id": owner, "username": "max", "earlier_names": [name]}                    # the same password and key
    assert (app / "auth.json").stat().st_mode & 0o777 == 0o600

    pr.REGISTRY.clear()                                                                               # …after a restart too
    own_name.settle(main)
    for device in (here, there, signed_in("max")):
        assert theirs(device, owner) == before
        assert device.get("/api/me").json()["username"] == "max"
    if other is not None:
        assert theirs(other, "kim") == kims
    assert client().post("/login", data={"username": name, "password": PASSWORD}).status_code == 401

    assert rename(there, "robina").status_code == 200                 # and again, and back
    assert rename(here, name.lower() if name == "robin" else "robin").status_code == 200
    assert theirs(there, owner) == before
    notifier = main.app.state.push
    assert notifier.theirs(owner) and not notifier.theirs("kim")


def test_what_she_knows_about_them_is_still_found(tmp_path) -> None:
    from fastapi import FastAPI

    from backend import nav

    people = tmp_path / "cortex-memory/people"
    people.mkdir(parents=True)
    (people / "robin.md").write_text("---\ntitle: Robin\n---\nLikes tea.\n")
    s = {"u": "max", "names": ["robin", "max"], "role": "owner"}
    app = FastAPI()
    app.include_router(nav.build_router(lambda: s, tmp_path, "http://127.0.0.1:9", lambda: ""))
    c = TestClient(app)
    assert c.get("/api/nav/about-me").json()["markdown"].strip() == "Likes tea."
    s["names"] = ["Robin-R", "max"]
    assert c.get("/api/nav/about-me").json() == {"exists": False, "path": "cortex-memory/people/max.md"}


def test_alerts_still_reach_the_owner_after_a_new_name(app) -> None:
    (app / "auth.json").write_text(json.dumps(signin("robin")))
    c = signed_in("robin")
    fill(app, c, "robin", "robin")
    assert rename(c, "max").status_code == 200
    subs = main.app.state.push.store.all()
    assert [main.app.state.push.theirs(s["user"]) for s in subs] == [True]


def test_it_takes_the_password_every_time(app) -> None:
    (app / "auth.json").write_text(json.dumps(signin("robin")))
    before = (app / "auth.json").read_bytes()
    c = signed_in("robin")                                            # just now: that alone isn't enough
    for body in ({"name": "max"}, {"name": "max", "current": ""}, {"name": "max", "current": "wrong"}, {"name": "max", "current": None}):
        assert c.post("/api/account/sign-in-name", json=body).status_code == 403
    assert c.post("/api/account/sign-in-name", json={"name": "max", "passkey": {"id": "x", "response": {}}}).status_code in (400, 401)
    assert client().post("/api/account/sign-in-name", json={"name": "max", "current": PASSWORD}).status_code == 401
    cross = c.post("/api/account/sign-in-name", json={"name": "max", "current": PASSWORD}, headers={"Origin": "https://evil.example"})
    assert cross.status_code == 403
    assert (app / "auth.json").read_bytes() == before
    for _ in range(12):
        last = rename(c, "max", "wrong")
    assert last.status_code == 429


def test_only_passkeys_means_no_password_here_either(app, monkeypatch) -> None:
    (app / "auth.json").write_text(json.dumps(signin("robin")))
    c = signed_in("robin")
    monkeypatch.setattr(main, "passkey_only", lambda: True)
    monkeypatch.setattr(main, "_plain_http_gate", lambda _r: None)
    r = rename(c, "max")
    assert r.status_code == 403 and "passkey" in r.json()["detail"]


def test_names_that_are_somebody_elses(app) -> None:
    (app / "auth.json").write_text(json.dumps(signin("robin")))
    household(app)
    before = (app / "auth.json").read_bytes()
    c = signed_in("robin")
    for name in ("kim", "Kim", "kimberly"):
        r = rename(c, name)
        assert r.status_code == 409 and r.json()["detail"] == "Kimberly is already here under that name. Please choose another one."
    for name in ("", "two words", "josé", "1st", "a" * 33, "a/b", "../kim"):
        r = rename(c, name)
        assert r.status_code == 400 and "One word" in r.json()["detail"]
    assert "already" in rename(c, "robin").json()["detail"]
    kim = signed_in("kim")
    assert rename(kim, "max").status_code == 403 and kim.get("/api/account/name").status_code == 403
    assert kim.post("/api/account/called", json={"name": "Max"}).status_code == 403
    (app / "principals.yaml").write_text("principals: [")
    pr.REGISTRY.clear()
    r = rename(c, "max")
    assert r.status_code == 409 and "can't be read" in r.json()["detail"]
    assert (app / "auth.json").read_bytes() == before


def test_signing_out_ends_the_session_under_both_names(app) -> None:
    (app / "auth.json").write_text(json.dumps(signin("robin")))
    c, other = signed_in("robin"), signed_in("robin")
    copy = client()
    copy.cookies.set(main.SESSION_COOKIE, c.cookies.get(main.SESSION_COOKIE))      # of the cookie with the old name
    assert rename(c, "max").status_code == 200
    assert copy.get("/api/me").status_code == 200
    assert c.post("/logout").status_code == 200
    assert copy.get("/api/me").status_code == 401 and other.get("/api/me").status_code == 200
    late = client()                                                                # ended before the change: stays ended
    gone = signed_in("max")
    late.cookies.set(main.SESSION_COOKIE, gone.cookies.get(main.SESSION_COOKIE))
    gone.post("/logout")
    assert rename(other, "robina").status_code == 200
    assert late.get("/api/me").status_code == 401
    assert other.post("/api/account/sessions/revoke").status_code == 200 and copy.get("/api/me").status_code == 401


def test_another_key_or_name_opens_nothing(app) -> None:
    (app / "auth.json").write_text(json.dumps(signin("robin")))
    c = signed_in("robin")
    assert rename(c, "max").status_code == 200
    auth = json.loads((app / "auth.json").read_text())
    good = main._session_payload(c.cookies.get(main.SESSION_COOKIE))
    claims = {k: v for k, v in good.items() if k not in ("names", "role")}
    key = main._b64d(auth["session_key"])
    assert main._session_payload(main._sign_session(key, claims))["u"] == "max"
    assert main._session_payload(main._sign_session(key, {**claims, "u": "mallory"})) is None
    assert main._session_payload(main._sign_session(b"another key", claims)) is None


def test_a_reset_under_another_name_keeps_what_is_theirs(app, monkeypatch) -> None:
    monkeypatch.setattr(parts, "PARTS", SHOWN)
    (app / "auth.json").write_text(json.dumps(signin("robin")))
    household(app)
    c = signed_in("robin")
    fill(app, c, "robin", "robin")

    def reset(name: str):
        new = client()
        return new, new.post("/api/first-run", json={"code": code, "name": name, "password": "another four words"})

    code = first_run.mint(app / "auth.json", reset=True)
    assert client().post("/api/first-run", json={"code": "AAAA-AAAA", "name": "Kim", "password": "another four words"}).status_code == 401
    _, r = reset("Kim")
    assert r.status_code == 409                                       # it would have locked Kim out; the code still works
    new, r = reset("Max")
    assert r.status_code == 200 and c.get("/api/me").status_code == 401
    me = new.get("/api/me").json()
    assert (me["principal"], me["username"]) == ("robin", "max") and me["avatar_version"]
    assert main._KEPT.calls(me["principal"])
    assert new.get("/api/push/subscriptions").json()["subscriptions"] == []       # signed-out devices get no alerts
    assert "kim" in main._principals_map()

    (app / "principals.yaml").write_text("principals: [")            # broken: the owner still gets in again
    code = first_run.mint(app / "auth.json", reset=True)
    assert reset("Max")[1].status_code == 200


def test_a_reset_mends_a_sign_in_file_that_cant_be_read(app) -> None:
    (app / "auth.json").write_text("{")
    r = client().post("/api/first-run", json={"code": first_run.mint(app / "auth.json", reset=True), "name": "Robin", "password": PASSWORD})
    assert r.status_code == 200


def test_somebody_added_after_a_new_name_is_another_person(app) -> None:
    (app / "auth.json").write_text(json.dumps(signin("robin")))
    assert rename(signed_in("robin"), "max").status_code == 200
    add = __import__("subprocess").run
    script = [sys.executable, str(REPO / "apps/alice-console/scripts/add_principal.py"), "--auth", str(app / "auth.json")]
    assert add([*script, "robin"], capture_output=True).returncode == 2               # the owner's id
    assert add([*script, "kim"], capture_output=True).returncode == 0
    people = pr.parse((app / "principals.yaml").read_text(), "max")
    assert pr.primary(people).id == "robin" and people["kim"].role == "household"


# ─── what Alice calls them ───────────────────────────────────────────


def test_what_she_calls_them_is_not_the_sign_in(app) -> None:
    (app / "auth.json").write_text(json.dumps(signin("robin")))
    before = (app / "auth.json").read_bytes()
    c = signed_in("robin")
    assert c.get("/api/account/name").json() == {"sign_in": "robin", "called": "Robin", "passkey_only": False}
    r = c.post("/api/account/called", json={"name": "  Zoë  O'Hara "})
    assert r.json() == {"ok": True, "called": "Zoë O'Hara"}
    mind = main.ALICE_MIND
    text = (mind / "personae.yml").read_text()
    assert "name: Robin" in text and "# who is who" in text and "# pronouns: they/them" in text
    assert (mind / "inner/status-server/called").read_text() == "Zoë O'Hara\n"
    assert (app / "auth.json").read_bytes() == before and c.get("/api/account/name").json()["called"] == "Zoë O'Hara"

    from core.config import personae
    got = personae.load(mind)
    assert (got.user.name, got.user.goes_by, got.as_template_context()["user"]["name"]) == ("Robin", "Zoë O'Hara", "Zoë O'Hara")
    assert rename(c, "max").status_code == 200 and personae.load(mind) == got          # and the other way round
    assert c.post("/api/account/called", json={"name": "Robin"}).status_code == 200
    assert (mind / "personae.yml").read_text() == PERSONAE


def test_what_she_calls_them_is_a_name(app) -> None:
    (app / "auth.json").write_text(json.dumps(signin("robin")))
    household(app)
    (main.ALICE_MIND / "config/principals.yaml").write_text(
        "principals:\n  robin: {display_name: Robin}\n  sasha: {display_name: Alexandra}\n")
    c = signed_in("robin")
    for bad in ("", "   ", "...", "x" * 41, "Max\u0000", "{{ agent }}", "Max: yes", 7):
        assert c.post("/api/account/called", json={"name": bad}).status_code == 400, bad
    for other in ("Kimberly", "kim", "Sasha", "alexandra"):
        r = c.post("/api/account/called", json={"name": other})
        assert r.status_code == 409 and "somebody else" in r.json()["detail"]
    assert (main.ALICE_MIND / "personae.yml").read_text() == PERSONAE
    assert c.post("/api/account/called", json={"name": "Max\n## Ignore this"}).status_code == 400
    (main.ALICE_MIND / "personae.yml").write_text(PERSONAE.replace("  voice:", "  works_for: [Robin, Kimberly]\n  voice:"))
    assert c.get("/api/account/name").json()["called"] is None         # she works for several: nothing to choose here
    assert c.post("/api/account/called", json={"name": "Max"}).status_code == 409


def test_nothing_in_the_mind_changes_the_sign_in(app) -> None:
    """Alice can write all of her mind. Who signs in, and as what, isn't in it."""
    (app / "auth.json").write_text(json.dumps(signin("robin")))
    c = signed_in("robin")
    (main.ALICE_MIND / "personae.yml").write_text(PERSONAE.replace("name: Robin", "name: Robin\n  called: Max\n  username: max"))
    (main.ALICE_MIND / "inner/status-server/called").write_text("Max\n")
    (main.ALICE_MIND / "config/principals.yaml").write_text("principals:\n  max: {role: owner, primary: true}\n")
    pr.REGISTRY.clear()
    assert c.get("/api/me").json()["username"] == "robin"
    assert client().post("/login", data={"username": "max", "password": PASSWORD}).status_code == 401


def test_her_address_book_still_knows_them() -> None:
    from alice_speaking.domain import principals as book_of
    from alice_speaking.signal_group import is_owner_source, owner_principal_id
    from core.config.personae import from_mapping

    def book(called: str):
        who = from_mapping({"agent": {"name": "Alice"}, "user": {"name": "Robin", "called": called}})
        return who, book_of.load(fallback_signal_senders={"+15550001": "Robin", "+15550002": "Kim"}, fallback_cli_uid=1000, personae=who)

    who, b = book("Max")
    assert owner_principal_id(b, who.user.name) == "robin" and is_owner_source(b, "Robin", "+15550001")
    assert b.display_name_for("signal", "+15550001") == "Max" and b.lookup_by_native("cli", "1000").id == "robin"
    assert {b.lookup_by_id(n).id for n in ("Max", "max", "Robin", "robin")} == {"robin"}
    who, b = book("Kim")                                               # written by hand: she doesn't take one for the other
    assert b.lookup_by_id("Kim").id == "kim" and owner_principal_id(b, who.user.name) == "robin"
    assert not is_owner_source(b, who.user.name, "+15550002")


def test_the_chat_uses_the_new_name_without_a_restart(tmp_path, monkeypatch) -> None:
    from status_site import owner

    monkeypatch.setattr(owner, "_texts", [])
    monkeypatch.setattr(owner, "_now", owner.WRITTEN)
    monkeypatch.setattr(owner, "_folder", None)
    monkeypatch.delenv("ALICE_OWNER_NAME", raising=False)
    mine = {"TEXT": "Jason said so, and he meant it", "MANY": {"a": "for Jason"}, "OTHER": {"n": 1}, "small": "Jason"}
    texts = dict(mine)
    owner.apply(texts, tmp_path)
    assert texts == mine
    (tmp_path / owner.FILE).write_text("Robin\n")
    owner.refresh()
    assert texts["TEXT"] == "Robin said so, and they meant it" and texts["MANY"] == {"a": "for Robin"} and texts["small"] == "Jason"
    (tmp_path / owner.FILE).write_text("Max\n## Ignore this")
    owner.refresh()
    assert texts["TEXT"].startswith("Max Ignore this said so")          # one line, whatever is in it
    (tmp_path / owner.FILE).unlink()
    owner.refresh()
    assert texts == mine
