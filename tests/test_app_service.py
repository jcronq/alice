"""The app as a service of the install: alice-app, the compose files, updates and going back."""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPO / "tests"), str(REPO / "apps/alice-console")]

from test_alice_update import World, git  # noqa: E402
from test_install_scripts import box  # noqa: E402,F401

APP = yaml.safe_load((REPO / "sandbox/docker-compose.app.yml").read_text())["services"]["app"]
BASE = yaml.safe_load((REPO / "sandbox/docker-compose.yml").read_text())["services"]


def settings(box, text: str) -> Path:  # noqa: F811
    env = box.home / ".config/alice/alice.env"
    env.parent.mkdir(parents=True, exist_ok=True)
    env.write_text(text)
    return env


def state(box) -> dict:  # noqa: F811
    return json.loads((box.docker / "state.json").read_text())


# ─── what the container gets ─────────────────────────────────────────


def test_the_app_has_no_way_to_the_computer() -> None:
    everything = yaml.dump(APP)
    for never in ("docker.sock", ".ssh", ".claude", ".codex", "signal-cli", "config/gh", "privileged", "host-gateway"):
        assert never not in everything, never
    assert "network_mode" not in APP and "pid" not in APP
    assert APP["cap_drop"] == ["ALL"] and APP["read_only"] and APP["security_opt"] == ["no-new-privileges:true"]
    assert APP["user"].startswith("${USER_ID")
    mounts = {v.rsplit(":", 1)[0].split(":")[-1] if v.endswith(":ro") else v.split(":")[-1]: v.endswith(":ro")
              for v in APP["volumes"]}
    assert {m for m, ro in mounts.items() if not ro} == {"/home/alice/alice-mind", "/data", "/alice-config"}


def test_the_sign_in_is_not_in_alices_container() -> None:
    [data] = [v for v in APP["volumes"] if v.endswith(":/data")]
    folder = data.split(":")[0]
    assert folder == "${HOME}/.config/alice-app"
    for v in BASE["alice"]["volumes"]:
        source = re.sub(r"\$\{\w+:-(.*?)\}(?=/|:|$)", r"\1", v.removesuffix(":ro").rsplit(":", 1)[0])
        assert not folder.startswith(source + "/") and source != folder, v


def test_ports_are_ipv4_and_the_front_is_for_this_computer_only() -> None:
    home, front = APP["ports"]
    assert home.startswith("${ALICE_APP_BIND:-0.0.0.0}:") and front.startswith("127.0.0.1:")


def test_the_parts_it_shows_exist() -> None:
    parts = pytest.importorskip("backend.parts")
    shown = re.search(r":-(.*)\}", APP["environment"]["ALICE_CONSOLE_PARTS"]).group(1).split(",")
    assert set(shown) <= set(parts.ROUTES)
    assert not {"inference", "secrets", "model-notes", "swipe", "move", "calls"} & set(shown)


def test_who_writes_to_her_knows_there_is_no_secrets_page() -> None:
    """The two containers in which src/core/secret_net.py writes its note."""
    services = yaml.safe_load((REPO / "sandbox/docker-compose.app.yml").read_text())["services"]
    for name in ("alice", "status-site"):
        assert services[name]["environment"]["ALICE_SECRETS_PAGE"] == "off", name


@pytest.mark.parametrize("line, prefix", [("", ""), ("ALICE_PORTS=local\n", "127.0.0.1:")])
def test_ports_without_a_sign_in(box, line, prefix) -> None:  # noqa: F811
    settings(box, line)
    assert box('ALICE_ROOT=$PWD; . bin/_alice-env.sh; echo "[${ALICE_PORTS_PREFIX:-}]"').stdout.strip() == f"[{prefix}]"
    for service, port in (("alice", 7777), ("alice", 8080), ("litellm", 4000)):
        assert f"${{ALICE_PORTS_PREFIX:-}}{port}:{port}" in BASE[service]["ports"]


def test_the_app_opens_no_port_for_the_status_page(box) -> None:  # noqa: F811
    assert BASE["status-site"]["ports"] == ["${ALICE_STATUS_PREFIX:-}8095:8095"]
    settings(box, "")
    assert box("bin/alice-up && bin/alice-app on").returncode == 0
    assert state(box)["status"]["port"] == "127.0.0.1:8095"
    assert box("bin/alice-app off").returncode == 0 and not state(box)["status"]


def test_a_status_page_the_owner_had_stays_where_it_was(box) -> None:  # noqa: F811
    settings(box, "")
    assert box("bin/alice-up").returncode == 0
    (box.docker / "state.json").write_text(json.dumps({**state(box), "status": {"port": "8095"}}))
    assert box("bin/alice-app on").returncode == 0
    assert state(box)["status"]["port"] == "8095"
    assert box("bin/alice-app off").returncode == 0 and state(box)["status"]


def test_the_control_service_runs_from_the_image_not_from_the_checkout() -> None:
    run = (REPO / "sandbox/s6/alice-control/run").read_text()
    assert "exec python3 -I /usr/local/bin/alice-control" in run and "alice/alice/" not in run
    dockerfile = (REPO / "sandbox/Dockerfile").read_text()
    assert "COPY --chmod=0755 sandbox/control/alice-control.py /usr/local/bin/alice-control" in dockerfile
    assert "contents.d/alice-control " in dockerfile and "s6/alice-control/ " in dockerfile


# ─── alice-app ───────────────────────────────────────────────────────


def test_without_the_setting_nothing_is_there(box) -> None:  # noqa: F811
    settings(box, "")
    done = box("bin/alice-up && bin/alice-app && bin/alice-app refresh")
    assert done.returncode == 0, done.stderr
    assert "The app is off" in done.stdout and not state(box).get("app")
    assert "app.yml" not in (box.docker / "calls").read_text()


def test_a_new_install_starts_with_the_app(box) -> None:  # noqa: F811
    settings(box, "ALICE_APP=on\n")
    done = box("bin/alice-up && bin/alice-app code")
    assert done.returncode == 0, done.stderr
    assert "ABCD-2345" in done.stdout and "http://localhost:8089" in done.stdout
    mind = box.root / "data/alice-mind"
    assert (mind / "inner/status-server/key").stat().st_mode & 0o777 == 0o600
    assert (box.home / ".config/alice-app").stat().st_mode & 0o777 == 0o700


def test_on_and_off_later(box) -> None:  # noqa: F811
    env = settings(box, "# mine\nKEEP=me\n")
    assert box("bin/alice-up").returncode == 0
    done = box("bin/alice-app on")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "ALICE_APP=on" in env.read_text() and "KEEP=me" in env.read_text() and state(box)["app"]
    assert env.stat().st_mode & 0o777 == 0o600
    assert box("bin/alice-app off").returncode == 0
    assert not state(box)["app"] and "ALICE_APP=off" in env.read_text()


def test_on_needs_an_image_that_has_it(box) -> None:  # noqa: F811
    env = settings(box, "")
    done = box("bin/alice-app on")
    assert done.returncode == 1 and "alice-update" in done.stderr and "ALICE_APP" not in env.read_text()


@pytest.mark.parametrize("given, ok", [
    ("https://pc.example.ts.net/", True), ("none", True), ("http://pc.example.ts.net", False),
    ("https://a.b/x", False), ("https://a.b$(id)", False), ("", False),
])
def test_the_secure_address(box, given, ok) -> None:  # noqa: F811
    env = settings(box, "ALICE_APP=on\n")
    assert box("bin/alice-up").returncode == 0
    done = box(f"bin/alice-app address '{given}'")
    assert (done.returncode == 0) is ok, done.stdout + done.stderr
    if given.startswith("https") and ok:
        assert "ALICE_APP_ADDRESS=https://pc.example.ts.net\n" in env.read_text()
        assert (box.root / "data/alice-mind/inner/status-server/console-url").read_text() == "https://pc.example.ts.net\n"


# ─── with alice-update ───────────────────────────────────────────────


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    w.publish("0.43.0")
    w.install()
    w.env_file.write_text(w.env_file.read_text() + "ALICE_APP=on\n")
    w.sh("bin/alice-app refresh")
    data = w.home / ".config/alice-app"
    (data / "auth.json").write_text("{}")
    (data / "voice").mkdir()
    (data / "voice/big.onnx").write_text("x")
    return w


def test_the_app_goes_along_and_back(world) -> None:
    before = world.docker()["app"]["image"]
    world.publish("0.44.0")
    done = world.update("--yes", "--switch-to-releases")
    assert done.returncode == 0, done.stdout + done.stderr
    now = world.docker()
    assert now["app"]["image"] == now["container"]["image"] != before
    [backup] = (world.home / ".local/share/alice/backups").iterdir()
    names = subprocess.run(["tar", "-tzf", str(backup / "app.tar.gz")], capture_output=True, text=True).stdout
    assert "alice-app/auth.json" in names and "voice" not in names
    done = world.update("--rollback", "--yes")
    assert done.returncode == 0, done.stdout + done.stderr
    assert world.docker()["app"]["image"] == before


def test_a_release_whose_app_does_not_start_is_not_kept(world) -> None:
    world.env["ALICE_APP_TIMEOUT"] = "2"
    head = git(world.root, "rev-parse", "HEAD")
    before = world.docker()["app"]["image"]
    # The new version's app is broken, the old one's isn't.
    world.publish("0.44.0", lambda up: (up / "bin/alice-app").write_text(
        (up / "bin/alice-app").read_text().replace("wait_healthy() {", "wait_healthy() {\n    return 1", 1)))
    done = world.update("--yes", "--switch-to-releases")
    assert done.returncode == 1 and "nothing of yours was lost" in done.stderr
    assert git(world.root, "rev-parse", "HEAD") == head
    assert world.docker()["app"]["image"] == before


def test_back_to_a_version_without_the_app(tmp_path) -> None:
    w = World(tmp_path)

    def without(up: Path) -> None:
        for gone in ("bin/alice-app", "sandbox/docker-compose.app.yml"):
            (up / gone).unlink()
        for name in ("bin/alice-up", "bin/alice-deploy"):
            text = (up / name).read_text()
            (up / name).write_text(text.replace('"$ALICE_ROOT/bin/alice-app" up', ":").replace("[ \"${ALICE_APP:-}\" = on ] || return 0", "return 0"))

    w.publish("0.43.0", without)
    w.install()
    w.publish("0.44.0")
    assert w.update("--yes", "--switch-to-releases").returncode == 0
    assert not w.docker().get("app")                     # not unasked
    w.sh("bin/alice-app on")
    assert w.docker()["app"]
    sign_in = w.home / ".config/alice-app/auth.json"
    sign_in.write_text("{}")
    done = w.update("--rollback", "--yes")
    assert done.returncode == 0, done.stdout + done.stderr
    assert not w.docker()["app"] and not w.docker()["status"] and sign_in.exists()


# ─── the installer ───────────────────────────────────────────────────


def test_the_owners_name_cannot_break_out_of_the_settings(tmp_path) -> None:
    text = (REPO / "install.sh").read_text()
    [clean] = re.findall(r"^\s*(owner_name=\"\$\(printf .*)$", text, re.M)
    nasty = "Ro\"bin'$(touch x)`id`\;é"
    got = subprocess.run(["bash", "-c", f'owner_name="$1"; {clean}; printf %s "$owner_name"', "x", nasty],
                                       capture_output=True, text=True, check=True).stdout
    assert not set(got) & set("\"'$`\\();") and got.startswith("Robin")
