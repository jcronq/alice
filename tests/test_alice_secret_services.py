"""The services behind the Secrets page: the catalogue, testing and saving, the colours,
and ``alice-secret apply | scan | mark | fields``. Every value is made up; every service is a fake on loopback."""
from __future__ import annotations

import gzip
import http.server
import json
import os
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "apps" / "alice-console"))

from backend import secret_checks, secret_lines as lines, secret_services as sv, secret_tools  # noqa: E402
from backend.secret_store import SecretError, SecretStore  # noqa: E402

OLD, NEW = "ghp_madeupOldZq7vT4nK9wX2bL5", "ghp_madeupNewHd3Jf6Ga1Ps0Rt8"
RED_WHY = ("It stood in a public repository.", "anybody on the internet")


class Fake(http.server.BaseHTTPRequestHandler):
    good: set[str] = set()
    scopes: str | None = "repo, workflow"
    days = 90
    redirect = ""
    seen: list[str] = []

    def do_GET(self):  # noqa: N802
        key = self.headers.get("X-Api-Key") or (self.headers.get("Authorization") or "").removeprefix("Bearer ")
        Fake.seen.append(f"{self.command} {self.path}")
        if Fake.redirect:
            self.send_response(302)
            self.send_header("Location", Fake.redirect)
            self.end_headers()
            return
        ok = key in Fake.good
        self.send_response(200 if ok else 401)
        if ok and Fake.scopes is not None:
            self.send_header("X-OAuth-Scopes", Fake.scopes)
        day = time.strftime("%Y-%m-%d", time.gmtime(time.time() + Fake.days * 86400))
        self.send_header("github-authentication-token-expiration", f"{day} 12:00:00 UTC")
        self.end_headers()
        body = {"/user": {"login": "made-up"}, "/verify": {"result": {"status": "active", "expires_on": f"{day}T00:00:00Z"}}}
        self.wfile.write(json.dumps(body.get(self.path, {"version": "4"}) if ok else {"message": key}).encode())

    def log_message(self, *_a):
        pass


@pytest.fixture
def fake():
    Fake.good, Fake.scopes, Fake.days, Fake.redirect, Fake.seen = {OLD, NEW}, "repo, workflow", 90, "", []
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Fake)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_port
    srv.shutdown()


@pytest.fixture
def w(tmp_path, monkeypatch, fake):
    """A home, a mind and a catalogue whose services are the fake."""
    cat = sv.catalogue()
    for s in cat["services"]:
        if s["id"] in ("github", "cloudflare"):
            s["test"]["url"] = f"http://127.0.0.1:{fake}/{'user' if s['id'] == 'github' else 'verify'}"
    (tmp_path / "cat.json").write_text(json.dumps(cat))
    home = tmp_path / "home"
    (tmp_path / "mind/inner/surface").mkdir(parents=True)
    (home / ".alice-secrets").mkdir(parents=True, mode=0o700)
    (tmp_path / "repo/sandbox").mkdir(parents=True)
    for k, v in {"HOME": home, "ALICE_SECRET_SERVICES": tmp_path / "cat.json", "ALICE_MIND": tmp_path / "mind",
                 "ALICE_SECRETS_DIR": home / ".alice-secrets", "ALICE_REPO": tmp_path / "repo",
                 "ALICE_CONFIG": home / ".config/alice/alice.env"}.items():
        monkeypatch.setenv(k, str(v))

    class W:
        port, home_, mind, repo, tmp = fake, home, tmp_path / "mind", tmp_path / "repo", tmp_path
        store = SecretStore(home / ".alice-secrets")

        def save(self, sid, anyway=False, **values):
            return sv.save(self.store, self.mind, sid, values, anyway=anyway)

        def one(self, sid):
            return next(s for s in sv.view(self.store, self.mind)["services"] if s["id"] == sid)

        def cli(self, *args):
            r = subprocess.run([str(ROOT / "bin/alice-secret"), *map(str, args)], capture_output=True, text=True, env=dict(os.environ))
            assert "Traceback" not in r.stderr and OLD not in r.stdout + r.stderr and NEW not in r.stdout + r.stderr
            return r

        def surfaces(self):
            return [p.read_text() for p in sorted((self.mind / "inner/surface").iterdir())]

        def everything_noted(self):
            return "".join(p.read_text() for p in self.mind.rglob("*") if p.is_file())
    return W()


# -- the catalogue ------------------------------------------------------------


def test_the_catalogue_is_complete():
    cat = sv.catalogue()
    ids = [s["id"] for s in cat["services"]]
    assert ids[0] == "github" and len(ids) == len(set(ids))
    for s in cat["services"]:
        assert s["name"] and s["for"].endswith(".") and s["fields"] and "places" in s, s["id"]
        assert any(sv.is_secret(f) for f in s["fields"])
        assert secret_checks.testable(s) or s["test"]["why"].endswith(".")
        assert all(s.get(k, "https://").startswith("https://") for k in ("get", "manage"))
        assert all(f["kind"] in ("token", "password", "text", "url", "block", "google-json") for f in s["fields"])
        assert {p["kind"] for p in s["places"]} <= {"reads", "yaml", "env", "compose"}
        for n in sv.files(s):
            assert sv.managed(n, cat) is None
    for n in ("a2a-identity.token", "cozyhem-cli.header", "wegmans-state.json"):
        assert sv.managed(n, cat)


def test_what_an_installation_does_not_have_is_not_missing(w):
    assert [s["id"] for s in sv.view(w.store, w.mind)["services"] if s["set"] or s["offer"]] == ["github"]


# -- changing one value in a file ---------------------------------------------


@pytest.mark.parametrize("value", ["plain", "123", "1e5", "0x1F", "true", "No", "2026-01-02", 'a"b\\c', "a: b # c", "it's", "ü ñ", "- x", "~", "%x", "a:b"])
@pytest.mark.parametrize("old", ["old", '"old"', "'old'", ""])
def test_a_changed_field_reads_back_and_the_rest_stays(value, old):
    yaml = pytest.importorskip("yaml")
    text = f"# top\na:\n  user: me   # who\n  key: {old}\n\nb: [1, 2]\nc: |\n  key: not this\n"
    new = lines.put(text, "a.key", value)
    assert yaml.safe_load(new) == {**yaml.safe_load(text), "a": {"user": "me", "key": value}}
    assert [x for x in new.splitlines() if "key: " not in x or "not this" in x] == [x for x in text.splitlines() if "  key: " not in x or "not this" in x]
    assert yaml.safe_load(lines.fresh({"a.key": value, "b": "x"})) == {"a": {"key": value}, "b": "x"}


@pytest.mark.parametrize("text", ["key: |\n  many\n  lines\n", "key: one\n  two\n", "key: {a: b}\n", "key: a\nkey: b\n", "\tkey: a\n", "other: a\n", "just words\n"])
def test_a_file_that_is_not_understood_is_left_alone(text):
    with pytest.raises(lines.Unclear):
        lines.put(text, "key", "x")


def test_a_line_break_cannot_smuggle_in_a_field():
    with pytest.raises(lines.Unclear):
        lines.put("key: a\n", "key", "b\nadmin: true")
    with pytest.raises(lines.Unclear):
        lines.env_put("A=1\n", "A", "b\nC=2")


# -- testing and saving -------------------------------------------------------


def test_github_works(w):
    Fake.scopes = "repo, gist"
    r = w.save("github", token=f"  {NEW}\n")
    assert r["check"]["text"].startswith("Works. Signed in as made-up. The right to change workflows is missing. It runs out on ")
    assert w.store.read("github-token") == NEW.encode() and Fake.seen == ["GET /user"]
    one = w.one("github")
    assert one["check"]["state"] == "works" and one["mark"]["word"] == "Safe" and one["fields"][0]["state"] == "set"
    assert NEW not in json.dumps(sv.view(w.store, w.mind)) + w.everything_noted()


def test_the_fine_grained_kind_says_nothing_about_rights(w):
    key, Fake.scopes = "github_pat_madeupQ1w2E3r4", ""
    Fake.good = {key}
    assert "doesn't say which rights" in w.save("github", token=key)["check"]["text"]


def test_a_refused_one_does_not_take_the_place_of_a_good_one(w):
    w.save("github", token=OLD)
    Fake.good = {OLD}
    with pytest.raises(sv.Refused) as e:
        w.save("github", token=NEW)
    assert e.value.result == {"state": "refused", "text": "GitHub doesn't accept this key."}
    assert w.store.read("github-token") == OLD.encode() and w.one("github")["check"]["state"] == "works"
    w.save("github", anyway=True, token=NEW)
    one = w.one("github")
    assert w.store.read("github-token") == NEW.encode() and one["check"]["state"] == "refused" and one["mark"]["colour"] == "grey"


def test_no_answer(w, monkeypatch):
    monkeypatch.setattr(secret_checks, "_get", lambda *_a: (0, {}, None))
    assert w.save("github", token=OLD)["check"]["state"] == "unclear"        # nothing to lose
    with pytest.raises(sv.Refused):
        w.save("github", token=NEW)
    assert w.store.read("github-token") == OLD.encode() and w.one("github")["mark"]["colour"] == "grey"


def test_a_key_does_not_follow_a_redirect(w):
    Fake.redirect = f"http://127.0.0.1:{w.port}/elsewhere"
    assert w.save("github", token=NEW)["check"]["state"] == "unclear" and Fake.seen == ["GET /user"]


@pytest.mark.parametrize("values", [{}, {"token": " "}, {"token": "two words"}, {"token": "two\nlines"}, {"token": 5}, {"other": "x"}, {"token": "ü"}])
def test_what_is_not_a_key(w, values):
    with pytest.raises(SecretError):
        w.save("github", **values)
    assert not w.store.names() and not Fake.seen


def test_one_field_of_several(w):
    f = w.store.root / "sonarr-radarr.yaml"
    f.write_text(f"# mine\nsonarr:\n  url: http://127.0.0.1:{w.port}\n  api_key: 'old'  # x\nradarr:\n  api_key: other\n")
    assert w.save("sonarr", key=NEW)["check"]["state"] == "works"
    assert f.read_text() == f"# mine\nsonarr:\n  url: http://127.0.0.1:{w.port}\n  api_key: '{NEW}'  # x\nradarr:\n  api_key: other\n"
    assert w.one("radarr")["fields"][1]["state"] == "set"
    with pytest.raises(SecretError, match="shares its file"):
        sv.forget(w.store, w.mind, "sonarr")


def test_a_new_file_with_fields_and_one_laid_out_differently(w):
    with pytest.raises(SecretError, match="Still missing: Password"):
        w.save("wegmans", user="a@b.example")
    assert w.save("wegmans", user="a@b.example", password="a: b")["check"]["state"] == "untested"
    assert (w.store.root / "wegmans.yaml").read_text() == 'email: "a@b.example"\npassword: "a: b"\n' or \
        lines.find((w.store.root / "wegmans.yaml").read_text(), "password")[0].value == "a: b"
    (w.store.root / "mam.yaml").write_text("cookie_of_mine: x\n")
    assert w.one("mam")["fields"][0]["state"] == "unknown"
    with pytest.raises(SecretError, match="laid out differently"):
        w.save("mam", session=NEW)
    assert (w.store.root / "mam.yaml").read_text() == "cookie_of_mine: x\n"
    assert "cookie_of_mine" in w.cli("fields", "mam").stdout


def test_google_wants_the_whole_file(w):
    with pytest.raises(SecretError, match="copy all of it"):
        w.save("google-account", account='{"type": "service_account"}')
    good = json.dumps({"type": "service_account", "client_email": "a@b", "private_key": "made up"}, indent=1)
    assert w.save("google-account", account=good)["check"]["state"] == "untested"


# -- the colours --------------------------------------------------------------


def test_never_looked_at_is_grey(w):
    (w.store.root / "github-token").write_text(OLD)
    earlier = time.time() - 60        # older kernels give two writes within 4 ms the same time
    os.utime(w.store.root / "github-token", (earlier, earlier))
    assert w.one("github")["mark"]["colour"] == "grey"
    sv.test(w.store, w.mind, "github")
    one = w.one("github")
    assert one["mark"]["colour"] == "grey" and one["check"]["state"] == "works"       # working isn't safe
    (w.store.root / "github-token").write_text(NEW)
    assert w.one("github")["check"] is None                                           # another file: not tested


@pytest.mark.parametrize("days,colour,text", [(13, "yellow", "13 days"), (1, "yellow", "1 day."), (0, "yellow", "today"), (-2, "yellow", "has run out"), (30, "green", "")])
def test_about_to_run_out_is_yellow(w, days, colour, text):
    Fake.days = days
    w.save("github", token=NEW)
    m = w.one("github")["mark"]
    assert m["colour"] == colour and text in m["why"]


def test_old_is_yellow_and_red_stays_red(w):
    w.save("github", token=NEW)
    old = time.time() - 400 * 86400
    os.utime(w.store.root / "github-token", (old, old))
    assert w.one("github")["mark"]["colour"] == "yellow" and "the same since" in w.one("github")["mark"]["why"]
    sv.mark(w.store, w.mind, "github", "red", *RED_WHY)
    assert w.one("github")["mark"]["colour"] == "red"


def test_red_until_the_old_one_is_dead(w):
    w.save("github", token=OLD)
    sv.mark(w.store, w.mind, "github", "red", *RED_WHY)
    assert w.save("github", token=OLD)["same"] and w.one("github")["mark"]["colour"] == "red"
    r = w.save("github", token=NEW)
    assert r["old"] and w.one("github")["mark"]["colour"] == "green" and w.one("github")["old"]["open"]
    w.save("github", token=NEW)             # more saving doesn't lose the one that got out
    assert not sv.old_one(w.store, w.mind, "github", gone=True)["closed"]       # it can be asked, and it says yes
    Fake.good = {NEW}
    assert sv.old_one(w.store, w.mind, "github")["closed"]
    assert w.one("github")["old"] is None and not list((w.store.root / ".previous").glob(".leaked*"))
    assert OLD not in w.everything_noted() and NEW not in w.everything_noted()
    w.save("github", anyway=True, token=OLD)                                    # put back: not new, and not safe
    assert w.one("github")["mark"]["colour"] == "grey"


def test_the_key_that_got_out_put_back_is_red_again(w):
    w.save("github", token=OLD)
    sv.mark(w.store, w.mind, "github", "red", *RED_WHY)
    w.save("github", token=NEW)
    w.save("github", token=OLD)
    assert w.one("github")["mark"]["colour"] == "red" and "got out" in w.one("github")["mark"]["why"]


def test_a_service_that_cannot_be_asked(w):
    w.save("wegmans", user="a@b.example", password="made-up-one")
    sv.mark(w.store, w.mind, "wegmans", "red", *RED_WHY)
    w.save("wegmans", password="made-up-two")
    assert w.one("wegmans")["mark"]["colour"] == "grey"
    assert not sv.old_one(w.store, w.mind, "wegmans")["closed"]
    assert sv.old_one(w.store, w.mind, "wegmans", gone=True)["closed"]


def test_mark(w):
    w.save("github", token=OLD)
    w.save("github", token=NEW)
    r = w.cli("mark", "github", "yellow", "--why", "The GitHub token stood in my transcript of 3 May.")
    assert r.returncode == 0 and "Consider swapping" in r.stdout and not w.surfaces()
    r = w.cli("mark", "github", "red", "--why", "It stood in a public repository.")
    assert r.returncode == 2 and "--who" in r.stderr and w.one("github")["mark"]["colour"] == "yellow"
    for _ in range(2):
        assert w.cli("mark", "github-token", "red", "--why", RED_WHY[0], "--who", RED_WHY[1]).returncode == 0
    told = w.surfaces()
    assert len(told) == 1 and "reply_expected: true" in told[0] and "one message" in told[0]
    assert "RED, Change now" in w.cli("list").stdout and len(w.one("github")["history"]) >= 4
    help_ = " ".join(w.cli("mark", "--help").stdout.split())
    assert "not red unless that log has leaked or somebody else has accessed it" in help_
    assert w.cli("mark", "nothing", "green", "--why", "x").returncode == 2


@pytest.mark.parametrize("bad", [OLD, NEW, OLD[8:16], NEW[-7:].upper(), " ".join(NEW[6:]), "ghp_somebodyelse12345", "aB3dE6gH9jK2mN5pQ8sT1vW4"])
def test_a_reason_with_a_key_in_it(w, bad, monkeypatch):
    w.save("github", token=OLD)
    w.save("github", token=NEW)
    before = w.everything_noted()
    for why, who in ((f"I printed {bad} by mistake.", ""), ("I printed it.", bad)):
        with pytest.raises(SecretError, match="part of one") as e:
            sv.mark(w.store, w.mind, "github", "yellow", why, who)
        assert bad not in str(e.value)
    assert w.everything_noted() == before


def test_history_is_short_and_a_broken_file_is_not_lost(w):
    w.save("github", token=NEW)
    for i in range(20):
        sv.mark(w.store, w.mind, "github", "green", f"Looked again, round {i}.")
    assert len(w.one("github")["history"]) == sv.HISTORY
    sv.Notes(w.mind).path.write_text("{broken")
    with pytest.raises(SecretError, match="Repair"):
        sv.mark(w.store, w.mind, "github", "green", "Again.")
    assert sv.Notes(w.mind).path.read_text() == "{broken"


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write anywhere")
def test_marking_where_the_folder_is_read_only(w):
    w.save("github", token=NEW)
    w.store.root.chmod(0o500)
    try:
        assert w.cli("mark", "github", "green", "--why", "Looked at the logs.").returncode == 0
        r = w.cli("apply", "github")
        assert r.returncode == 2 and "on the host" in r.stderr
        assert w.cli("apply", "github", "--dry-run").returncode == 0
    finally:
        w.store.root.chmod(0o700)


# -- apply --------------------------------------------------------------------

OVERRIDE = f"""\
# mine
services:
  alice:
    ports: !override
      - "1:1"
    environment:
      GH_TOKEN: "${{GH_TOKEN:-}}"
  status-site:
    env_file:
    - /made/up.env
    environment:
      # for the board
      GH_TOKEN: {OLD}
      OTHER: "1"
  third:
    image: x
    environment:
      - GH_TOKEN={OLD}
"""


def places(w):
    gh = w.home_ / ".config/gh/hosts.yml"
    env = w.home_ / ".config/alice/alice.env"
    over = w.repo / "sandbox/docker-compose.override.yml"
    for p in (gh, env, over):
        p.parent.mkdir(parents=True, exist_ok=True)
    gh.write_text(f"github.com:\n    users:\n        made-up:\n            oauth_token: {OLD}\n    git_protocol: https\n    oauth_token: {OLD}\n    user: made-up\n")
    gh.chmod(0o600)
    env.write_text(f"# x\nexport GH_TOKEN=\"{OLD}\"\nGITHUB_TOKEN=\nOTHER=1\n")
    env.chmod(0o600)
    over.write_text(OVERRIDE)
    return gh, env, over


def test_apply_github(w):
    w.save("github", token=OLD)
    w.save("github", token=NEW)
    gh, env, over = files = places(w)
    before = [p.read_text() for p in files]
    dry = w.cli("apply", "github", "--dry-run")
    assert dry.returncode == 0 and all(str(p) in dry.stdout for p in files) and [p.read_text() for p in files] == before
    ours = env.parent / "github.env"
    assert str(ours) in dry.stdout and not ours.exists()

    r = w.cli("apply", "github")
    assert r.returncode == 0, r.stdout + r.stderr
    assert gh.read_text() == before[0].replace(OLD, NEW) and stat.S_IMODE(gh.stat().st_mode) == 0o600
    assert env.read_text() == f"# x\nexport GH_TOKEN={NEW}\nGITHUB_TOKEN=\nOTHER=1\n"
    assert ours.read_text() == f"GH_TOKEN={NEW}\n" and stat.S_IMODE(ours.stat().st_mode) == 0o600
    text = over.read_text()
    assert OLD not in text and NEW not in text and '"${GH_TOKEN:-}"' in text and "!override" in text and 'OTHER: "1"' in text
    assert "status-site: recreate" in r.stdout and "third: recreate" in r.stdout and "Alice's container" in r.stdout
    assert "Nothing was restarted" in r.stdout
    yaml = pytest.importorskip("ruamel.yaml")
    got = yaml.YAML(typ="rt").load(text)["services"]
    assert list(got["status-site"]["env_file"]) == ["/made/up.env", str(ours)]
    assert list(got["third"]["env_file"]) == [str(ours)] and "environment" not in got["third"]
    assert "env_file" not in got["alice"]

    again = w.cli("apply", "github")
    assert again.returncode == 0 and "Nothing had to be changed" in again.stdout and "needs a restart" not in again.stdout
    # the next key: only the env file changes, and the services with it are named
    Fake.good = {"ghp_madeupThirdQq1Ww2Ee3Rr4"}
    w.save("github", token="ghp_madeupThirdQq1Ww2Ee3Rr4")
    r = w.cli("apply", "github")
    assert over.read_text() == text and "ThirdQq1" in ours.read_text() and "status-site: recreate" in r.stdout


def test_apply_says_where_an_old_one_is_left_and_stops_at_what_it_does_not_know(w):
    w.save("github", token=OLD)
    w.save("github", token=NEW)
    gh, _env, over = places(w)
    over.write_text(OVERRIDE + f"    command: run --header {OLD}\n")
    gh.write_text(gh.read_text().replace("user: made-up", "user: somebody-else"))
    r = w.cli("apply", "github")
    assert r.returncode == 1 and "an old key still stands in" in r.stdout and "somebody else" in r.stdout and OLD in gh.read_text()


def test_apply_only_what_works_and_only_where_it_is_used(w):
    r = w.cli("apply", "github")
    assert r.returncode == 2 and "Nothing is saved" in r.stderr
    w.save("github", token=NEW)
    r = w.cli("apply", "github")
    assert r.returncode == 0 and r.stdout.count("not there") == 3 and not (w.home_ / ".config").exists()
    Fake.good = set()
    sv.test(w.store, w.mind, "github")
    assert "refuses this key" in w.cli("apply", "github").stderr


# -- scan ---------------------------------------------------------------------


def test_scan(w, monkeypatch):
    import base64

    w.save("github", token=OLD)
    w.save("github", token=NEW)
    d = w.tmp / "look"
    (d / "sub").mkdir(parents=True)
    (d / "clean").write_text("nothing")
    (d / "now.log").write_bytes(b"x" * ((1 << 20) - 9) + NEW.encode())          # across two blocks
    (d / "sub/before").write_text(f"a {OLD} b")
    (d / "sub/coded").write_text(base64.b64encode(f"user:{OLD}".encode()).decode())
    (d / f"name-{NEW}").write_text(OLD)
    with gzip.open(d / "log.gz", "wb") as f:
        f.write(OLD.encode())
    (d / "link").symlink_to(d / "now.log")
    r = w.cli("scan", "github", d, w.store.root)
    found = {line.split()[1].removeprefix(str(d) + "/"): line.split()[0] for line in r.stdout.splitlines() if str(d) in line}
    assert r.returncode == 1 and found == {"now.log": "current", "sub/before": "previous", "sub/coded": "previous",
                                           "name-[secret]": "previous", "log.gz": "previous"}
    r = w.cli("scan", "github", d / "clean")
    assert r.returncode == 0 and not r.stdout and "0 files" in r.stderr
    assert w.cli("scan", "github", d / "nope").returncode == 2


def test_only_paths_are_printed_even_when_a_place_breaks(w, capsys, monkeypatch):
    w.save("github", token=NEW)
    places(w)
    monkeypatch.setattr(secret_tools, "_write", lambda *_a: (_ for _ in ()).throw(OSError(f"no room for {NEW}")))
    assert secret_tools.apply(w.store, w.mind, "github", dry=False) == 1
    out = capsys.readouterr()
    assert NEW not in out.out + out.err and "NOT DONE" in out.out
