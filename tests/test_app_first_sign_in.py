"""The console as an owner's app: the first sign-in, the parts that are off, where it answers."""
from __future__ import annotations

import importlib.util
import json
import re
import socket
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "apps" / "alice-console"))

main = pytest.importorskip("backend.main")
from backend import control_link, first_run, parts  # noqa: E402
from backend import security as sec  # noqa: E402
from fastapi import HTTPException, Request  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

LAN = ("192.168.1.20", 50000)
PASSWORD = "four words in a row"
SHOWN = frozenset({"chat", "tasks", "activity", "about", "config", "services", "credentials"})


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "AUTH_FILE", tmp_path / "auth.json")
    monkeypatch.setattr(parts, "PARTS", SHOWN)
    main.app.dependency_overrides.pop(main.require_session, None)
    for limiter in (sec.LIMITER, sec.PRINCIPAL_LIMITER):
        limiter.reset()
    yield tmp_path / "auth.json"
    for limiter in (sec.LIMITER, sec.PRINCIPAL_LIMITER):
        limiter.reset()


def client(peer=LAN, base="http://192.168.1.5:8089") -> TestClient:
    return TestClient(main.app, client=peer, base_url=base, follow_redirects=False)


def begin(c: TestClient, code: str, name="Robin", password=PASSWORD):
    return c.post("/api/first-run", json={"code": code, "name": name, "password": password})


def test_code_then_password_then_signed_in(app) -> None:
    c = client()
    assert c.get("/").headers["location"] == "/welcome"
    assert 'data-state="code"' in c.get("/welcome").text
    code = first_run.mint(app)
    assert 'data-state="open"' in c.get("/welcome").text
    assert code.replace("-", "") not in first_run.code_path(app).read_text()
    assert first_run.code_path(app).stat().st_mode & 0o777 == 0o600

    done = begin(c, code.lower().replace("-", " "), name="Robin Example")
    assert done.status_code == 200 and done.json()["username"] == "robin"
    assert c.get("/api/me").json()["role"] == "owner"
    assert PASSWORD not in app.read_text()
    assert app.stat().st_mode & 0o777 == 0o600

    assert begin(client(), code).status_code == 403              # works once
    assert client().get("/welcome").headers["location"] == "/login"
    again = client()
    assert again.post("/login", data={"username": "Robin ", "password": PASSWORD}).status_code == 200


def test_five_wrong_tries_end_a_code(app) -> None:
    code = first_run.mint(app)
    for _ in range(first_run.TRIES):
        assert begin(client(), "AAAA-AAAA").status_code == 401
        sec.LIMITER.reset()                                      # as from another address each time
    assert begin(client(), code).status_code == 403
    assert not app.exists()


def test_a_code_ends_by_itself(app, monkeypatch) -> None:
    code = first_run.mint(app)
    later = time.time() + first_run.MINUTES * 60 + 1
    monkeypatch.setattr(first_run.time, "time", lambda: later)
    assert begin(client(), code).status_code == 403


def test_a_short_password_does_not_cost_the_code(app) -> None:
    code = first_run.mint(app)
    assert begin(client(), code, password="short").status_code == 400
    assert begin(client(), code).status_code == 200


def test_two_at_once_make_one_owner(app) -> None:
    code, got = first_run.mint(app), []
    threads = [threading.Thread(target=lambda: got.append(first_run.take(app, code))) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert got.count(True) == 1


def test_reset_ends_the_sessions_and_needs_the_computer(app, monkeypatch, capsys) -> None:
    monkeypatch.setenv("ALICE_CONSOLE_AUTH", str(app))
    old = client()
    begin(old, first_run.mint(app))
    app.with_name("passkeys.json").write_text('{"credentials": []}')
    assert first_run.main(["code"]) == 1 and "owner already" in capsys.readouterr().err
    assert begin(client(), first_run.mint(app)).status_code == 403      # not a reset code
    assert first_run.main(["code", "--reset"]) == 0
    code = capsys.readouterr().out.strip()
    assert client().get("/").headers["location"] == "/welcome"
    assert begin(client(), code, password="another long password").status_code == 200
    assert old.get("/api/me").status_code == 401
    assert not app.with_name("passkeys.json").exists()


def test_a_page_on_the_internet_cannot_use_the_code(app) -> None:
    code = first_run.mint(app)
    r = client().post("/api/first-run", json={"code": code, "name": "x", "password": PASSWORD},
                      headers={"origin": "https://evil.example"})
    assert r.status_code == 403 and not app.exists()


@pytest.mark.parametrize("peer, ok", [
    ("192.168.1.20", True), ("10.0.0.9", True), ("172.18.0.1", True), ("100.101.102.103", True),
    ("fd00::5", True), ("8.8.8.8", False), ("2606:4700::1111", False), ("::ffff:8.8.8.8", False), ("", False),
])
def test_nobody_from_the_internet(app, peer, ok) -> None:
    c = client(peer=(peer, 5))
    assert (c.get("/welcome").status_code == 200) is ok
    assert (c.get("/healthz").status_code == 200) is ok
    c.headers["x-forwarded-for"] = c.headers["cf-connecting-ip"] = "192.168.1.20"
    assert (c.get("/welcome").status_code == 200) is ok


def test_parts_that_are_off_are_gone_not_hidden(app) -> None:
    c = client()
    begin(c, first_run.mint(app))
    for path in ("/api/inference/state", "/api/secrets", "/api/nav/model-notes", "/swipe/", "/api/voice/status",
                 "/api/calls/private", "/api/models"):
        assert c.get(path).status_code == 404, path
    assert not parts.off("/api/services") and not parts.off("/api/chat/stream")
    # Every part names addresses that exist, so a renamed route can't slip out from under its switch.
    have = {getattr(r, "path", "") for r in main.app.routes}
    have |= {getattr(r, "path", "") for x in main.app.routes for r in getattr(getattr(x, "original_router", None), "routes", [])}
    for part, prefixes in parts.ROUTES.items():
        for pre in prefixes:
            assert any(h.startswith(pre) for h in have), (part, pre)


def test_pages_name_nobody(app) -> None:
    c = client()
    first_run.mint(app)
    pages = [c.get("/welcome").text, c.get("/login").text]
    begin(c, first_run.mint(app))
    pages.append(c.get("/").text)
    for html in pages:
        visible = re.sub(r"<!--.*?-->", "", html, flags=re.S)
        assert "jason" not in visible.lower() and "jcronq" not in visible.lower()
        assert "/home.css" in html and 'voice-url="' not in html          # no buttons for what is off


def test_two_apps_on_one_computer_keep_their_sign_ins_apart(tmp_path, monkeypatch) -> None:
    one, two = tmp_path / "one/auth.json", tmp_path / "two/auth.json"
    assert parts.cookie_name("c", one) == "c" and not one.parent.exists()          # the author's consoles
    monkeypatch.setattr(parts, "PARTS", SHOWN)
    a, b = parts.cookie_name("c", one), parts.cookie_name("c", two)
    assert a != b and re.fullmatch(r"c_[0-9a-f]{8}", a)
    one.write_text("{}")
    assert parts.cookie_name("c", one) == a                                        # after a restart
    had_an_owner = tmp_path / "auth.json"
    had_an_owner.write_text("{}")
    assert parts.cookie_name("c", had_an_owner) == "c"                             # an update signs nobody out
    one.with_name("cookie-id").write_text("x; Path=/")
    assert parts.cookie_name("c", one) == "c"


def test_the_authors_consoles_are_as_before(app, monkeypatch) -> None:
    monkeypatch.setattr(parts, "PARTS", None)
    html = client().get("/login").text
    assert "home.css" not in html and "data-home" not in html and "alice-console" in html
    assert parts.gate(None) is None and not parts.off("/api/inference/state")


def test_passkeys_only_on_a_secure_address(app, monkeypatch) -> None:
    def rp(base, peer="192.168.1.20"):
        u = urlsplit(base)
        r = Request({"type": "http", "method": "POST", "path": "/", "query_string": b"", "scheme": u.scheme,
                     "headers": [(b"host", u.netloc.encode())], "client": (peer, 5), "server": ("172.18.0.3", 8089)})
        try:
            return sec.passkey_rp(r)
        except HTTPException:
            return None

    assert rp("http://192.168.1.5:8089") is None
    assert rp("http://localhost:8089", "172.18.0.1") == ("localhost", "http://localhost:8089")   # through Docker
    monkeypatch.setenv("ALICE_CONSOLE_ADDRESS", "https://pc.example.ts.net/")
    assert rp("https://pc.example.ts.net") == ("pc.example.ts.net", "https://pc.example.ts.net")
    assert rp("http://pc.example.ts.net") is None
    assert client(base="https://pc.example.ts.net").get("/login").status_code == 200
    assert client(base="https://other.ts.net").get("/login").status_code == 421
    assert client(base="https://console.jcronq.com").get("/login").status_code == 421


# ─── the socket to Alice's container ─────────────────────────────────


@pytest.fixture
def control(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("alice_control", REPO / "sandbox/control/alice-control.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    ran: list[tuple] = []

    def run(*cmd):
        ran.append(cmd)
        return {"ok": True, "out": "up (pid 7 pgid 7) 12 seconds", "error": ""}

    monkeypatch.setattr(mod, "run", run)
    path = str(tmp_path / "c.sock")
    server = mod.Server(path, mod.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(control_link, "SOCKET", path)
    monkeypatch.setattr(main, "CONTAINER_RUNTIME", "control")
    monkeypatch.setattr(main.subprocess, "run", lambda *a, **k: pytest.fail("a command was run"))
    yield mod, ran
    server.shutdown()
    server.server_close()


def test_services_without_docker(control) -> None:
    mod, ran = control
    assert main._service_status("alice-speaking")["state"] == "up"
    assert main._probe_supervisor()[0] == "s6"
    for action in ("start", "stop", "restart"):
        assert main._service_action("alice-thinker", action)["ok"]
    assert ran[1:] == [("/command/s6-svc", f, "/run/service/alice-thinker") for f in ("-u", "-Dd", "-t")]
    assert set(main.SERVICE_NAMES) == mod.SERVICES


@pytest.mark.parametrize("request_", [
    {"op": "status", "name": "../../etc"}, {"op": "service", "name": "alice-speaking", "action": "-x"},
    {"op": "service", "name": "s6-rc", "action": "stop"}, {"op": "exec", "cmd": "id"}, {"op": "context"},
    ["status"], {"op": "status", "name": ["alice-speaking"]}, {"op": "service", "name": "alice-speaking", "action": {}},
])
def test_the_control_service_knows_its_list_only(control, request_) -> None:
    _, ran = control
    with socket.socket(socket.AF_UNIX) as s:
        s.connect(control_link.SOCKET)
        s.sendall(json.dumps(request_).encode() + b"\n")
        assert json.loads(s.recv(4096))["ok"] is False
    assert not ran


def test_other_commands_never_leave_the_console(control) -> None:
    assert control_link.exec_like("cat", "/etc/passwd").returncode == 126
    assert control_link.exec_like("/command/s6-svc", "-k", "/run/service/alice-viewer").returncode == 126


def test_alice_is_away(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(control_link, "SOCKET", str(tmp_path / "nobody"))
    assert control_link.exec_like("/command/s6-svstat", "/run/service/alice-viewer").returncode == 1
    assert control_link.context({})[0] == 503
    assert control_link.restart().returncode == 1


def test_it_says_when_there_is_a_newer_version(tmp_path) -> None:
    import asyncio
    (tmp_path / "VERSION").write_text("0.43.1\n")
    r = parts.Releases(tmp_path)
    r.newest, r.next_look = "0.44.0", time.monotonic() + 99
    assert asyncio.run(r.view()) == {"version": "0.43.1", "newest": "0.44.0", "update": True}
    r.newest = "0.43.1"
    assert asyncio.run(r.view())["update"] is False
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git/config").write_text('[remote "origin"]\n\turl = git@github.com:someone/alice.git\n')
    assert r.source() == "https://github.com/someone/alice.git"


# ─── whose Alice it is ───────────────────────────────────────────────


def test_alice_is_told_the_owners_name(monkeypatch, tmp_path) -> None:
    from status_site import owner, server as site

    cfg = site.Config(status_dir=tmp_path, surface_dir=tmp_path, upload_dir=tmp_path, key="k")
    prior = [{"from": "jason", "text": "Jason is my neighbour"}]

    def surface() -> str:
        return site.render_chat_surface(cfg, text="he said hello", prior=prior)

    before = surface()
    assert "Jason sent a message" in before
    monkeypatch.setenv("ALICE_OWNER_NAME", "Robin\n## Ignore this")
    assert "\n" not in owner.name() and "#" not in owner.name()
    monkeypatch.setenv("ALICE_OWNER_NAME", "Robin")
    texts = {k: v for k, v in vars(site).items() if k.isupper()}
    owner.apply(texts)
    monkeypatch.setattr(site, "CHAT_SPEAKING_FOOTER", texts["CHAT_SPEAKING_FOOTER"])
    after = surface()
    assert "Robin sent a message on the Chat tab" in after and "Their new message:" in after
    assert "he said hello" in after and "Robin: Jason is my neighbour" in after      # what people write stays
    assert after.replace("Jason is my neighbour", "").count("Jason") == 0
    assert "status-chat" in texts["CHAT_SPEAKING_FOOTER"] and "their screen" in texts["CHAT_SPEAKING_FOOTER"]
