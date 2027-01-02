"""The shell scripts a new owner meets first, on a machine with nothing on it."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
FAKE_DOCKER = REPO / "tests" / "fixtures" / "alice_update"


@pytest.fixture
def box(tmp_path: Path):
    root = tmp_path / "alice"
    for name in ("bin", "config", "sandbox"):
        shutil.copytree(REPO / name, root / name, ignore=shutil.ignore_patterns(
            "__pycache__", "*.local.yaml", "*.local", "docker-compose.override.yml"))
    (tmp_path / "docker").mkdir()
    env = {"HOME": str(tmp_path), "PATH": f"{FAKE_DOCKER}:{os.environ['PATH']}",
           "FAKE_DOCKER": str(tmp_path / "docker"), "ALICE_UP_TIMEOUT": "5"}

    def run(script: str) -> subprocess.CompletedProcess:
        return subprocess.run(["bash", "-c", script], cwd=root, env=env,
                              capture_output=True, text=True, timeout=60)

    run.root, run.home, run.docker = root, tmp_path, tmp_path / "docker"
    return run


def test_alice_up_works_on_a_new_machine(box) -> None:
    """No container yet, and no Claude Code to take a hot-swap binary from."""
    done = box("bin/alice-up")
    assert done.returncode == 0, done.stdout + done.stderr
    assert json.loads((box.docker / "state.json").read_text())["container"]["status"] == "running"
    assert (box.home / ".ssh").stat().st_mode & 0o777 == 0o700


def test_no_plugin_is_installed_by_default() -> None:
    # Whatever is listed here has to be reachable by everyone who builds.
    assert yaml.safe_load((REPO / "config/plugins.yaml").read_text()) == {"plugins": []}


def test_hot_swaps_apply_only_where_they_were_staged(box) -> None:
    show = 'ALICE_ROOT=$PWD; . bin/_alice-env.sh; echo "$COMPOSE_FILE"'
    assert "hotswap" not in box(show).stdout
    staged = box.home / ".local/state/alice/hotswap"
    staged.mkdir(parents=True)
    (staged / "signal-cli").touch()
    assert "hotswap" not in box(show).stdout  # half staged would break start-up
    (staged / "claude").touch()
    assert "hotswap" in box(show).stdout
    (staged / "disabled").touch()
    assert "hotswap" not in box(show).stdout


def test_deploy_will_not_silently_drop_a_plugin(box) -> None:
    assert box("bin/alice-up").returncode == 0
    (box.docker / "has-cozylobe").touch()
    build = "bin/alice-deploy --build-only --image alice:next"
    done = box(build)
    assert done.returncode == 1 and "plugins.local.yaml" in done.stderr
    shutil.copy(box.root / "config/plugins.local.yaml.example",
                box.root / "config/plugins.local.yaml")
    assert box(build).returncode == 0


@pytest.mark.parametrize("backend", ["subscription", "api", "pi"])
def test_model_file_is_written_once_and_never_replaced(box, backend: str) -> None:
    mind = box.home / "mind"
    assert box(f"bin/_alice-model-yml.sh {backend} {mind}").returncode == 0
    model = mind / "config/model.yml"
    assert yaml.safe_load(model.read_text())["speaking"]["backend"] == backend
    model.write_text("mine: true\n")
    assert box(f"bin/_alice-model-yml.sh api {mind}").returncode == 0
    assert model.read_text() == "mine: true\n"


def test_status_page_container_can_import_what_it_needs() -> None:
    """It mounted only src/status_site, which imports core and others."""
    compose = yaml.safe_load((REPO / "sandbox/docker-compose.yml").read_text())
    mounts = compose["services"]["status-site"]["volumes"]
    assert any(m.endswith("/src:/app:ro") for m in mounts)


def test_new_mind_starts_with_soul_pages_and_keeps_existing_ones(box) -> None:
    shutil.copytree(REPO / "templates", box.root / "templates")
    init = "ALICE_INSTALLER=1 bin/alice-init --yes --target "

    done = box(init + str(box.home / "new"))
    assert done.returncode == 0
    # Nobody is asked, so nothing looks like a question.
    assert "Where should Alice's mind live?" not in done.stdout and "Signal is optional" not in done.stdout
    new = box.home / "new"
    assert (new / "soul/core.md").is_file() and (new / "soul/public.md").is_file()
    tracked = subprocess.run(["git", "-C", str(new), "ls-files"], capture_output=True, text=True)
    assert "CLAUDE.md" in tracked.stdout and "soul/" not in tracked.stdout
    config = json.loads((new / "config/alice.config.json").read_text())
    assert config["speaking"]["soul_pages"] is True

    # A half-made mind gets the rest, but its own pages and settings stay.
    old = box.home / "old"
    (old / "soul").mkdir(parents=True)
    (old / "soul/core.md").write_text("mine\n")
    (old / "config").mkdir()
    (old / "config/alice.config.json").write_text("{}\n")
    done = box(init + str(old))
    assert done.returncode == 0, done.stdout + done.stderr
    assert (old / "CLAUDE.md").is_file() and (old / ".githooks/pre-push").is_file()
    assert (old / "soul/core.md").read_text() == "mine\n"
    assert (old / "config/alice.config.json").read_text() == "{}\n"


def _new_computer(tmp_path: Path, *, sg: bool, package: bool) -> subprocess.CompletedProcess:
    """install.sh right after Docker came: the user isn't allowed to use it yet. Only the programs
    named here exist, so that ``sg`` is missing where a test says so."""
    programs = tmp_path / "programs"
    programs.mkdir()
    for name in ("bash", "sh", "cat", "dirname", "grep", "tr", "git", "python3", "chmod", "uname"):
        (programs / name).symlink_to(shutil.which(name))
    (tmp_path / "sg.txt").write_text('#!/bin/sh\necho "sg: $*"\n')
    if package:
        (tmp_path / "in-the-package").touch()
    for name, does in {
        "docker": '[ "$1" != info ]',
        "id": 'case "$1" in -un) echo robin ;; -u) echo 1000 ;; *) echo "robin sudo" ;; esac',
        "getent": "echo docker:x:115:",
        "apt-get": ":",
        "sudo": f'echo "sudo: $*"; case "$*" in *util-linux-extra*) [ -e {tmp_path}/in-the-package ] || exit 1; '
                f"cat {tmp_path}/sg.txt > {programs}/sg; chmod +x {programs}/sg ;; esac",
    }.items():
        (programs / name).write_text(f"#!/bin/sh\n{does}\n")
        (programs / name).chmod(0o755)
    if sg:
        shutil.copy(tmp_path / "sg.txt", programs / "sg")
        (programs / "sg").chmod(0o755)
    return subprocess.run([str(programs / "bash"), str(REPO / "install.sh")], input="\n", text=True, timeout=30,
                          capture_output=True, env={"HOME": str(tmp_path), "PATH": str(programs)})


@pytest.mark.parametrize("sg", [True, False])
def test_the_installer_goes_on_in_the_same_window(tmp_path: Path, sg: bool) -> None:
    """Ubuntu's desktop has no ``sg`` since 26.04. The installer gets it."""
    done = _new_computer(tmp_path, sg=sg, package=True)
    assert "sudo: usermod -aG docker robin" in done.stdout, done.stdout + done.stderr
    assert "sg: docker -c" in done.stdout and "install.sh" in done.stdout
    assert done.returncode == 0


def test_without_sg_the_installer_says_what_to_do(tmp_path: Path) -> None:
    done = _new_computer(tmp_path, sg=False, package=False)
    assert done.returncode == 1 and "sudo: usermod -aG docker robin" in done.stdout
    assert "Restart this computer" in done.stdout and "Docker Desktop" not in done.stdout


@pytest.mark.parametrize("not_yet, code", [(2, 0), (99, 3)])
def test_the_installer_waits_until_she_listens(tmp_path: Path, not_yet: int, code: int) -> None:
    """With a new key she has just been restarted; then the hello must not fail at once."""
    (tmp_path / "bin").mkdir()
    alice = tmp_path / "bin/alice"
    alice.write_text(f"""#!/bin/sh
n=$(cat {tmp_path}/n 2>/dev/null || echo 0); echo $((n + 1)) > {tmp_path}/n
[ $n -ge {not_yet} ] || exit 3
echo hello from alice
""")
    alice.chmod(0o755)
    text = (REPO / "install.sh").read_text()
    hello = text[text.index("hello() {"):text.index("\nhello\n")]
    done = subprocess.run(["bash", "-euo", "pipefail", "-c", f'{hello}\nhello; echo "$rc $reply"'], text=True, timeout=30,
                          capture_output=True, env={"PATH": os.environ["PATH"], "ALICE_ROOT": str(tmp_path), "ALICE_HELLO_PAUSE": "0"})
    assert done.stdout.strip() == ("0 hello from alice" if code == 0 else "3"), done.stderr


def test_broken_off_at_the_sign_in_it_still_is_a_new_install(box) -> None:
    """The second run found alice.env, took the install for an old one and left out the app."""
    shutil.copytree(REPO / "templates", box.root / "templates")
    shutil.copy(REPO / "install.sh", box.root)
    text = (box.root / "install.sh").read_text()
    begin, end = text.index('step "Setting up Alice\'s mind"'), text.index("# ---- 3. Claude authentication")
    app, done = text.index('if [ "$NEW_INSTALL" = 1 ]; then'), text.index("# ---- 5. bring up the sandbox")
    start = f"""set -euo pipefail; ALICE_ROOT=$PWD; ENV_FILE=$HOME/.config/alice/alice.env
step() {{ :; }}; ok() {{ :; }}; info() {{ :; }}
{text[begin:end]}
echo "new: $NEW_INSTALL"
"""
    first = box(start)                                            # closed at the sign-in
    assert "new: 1" in first.stdout, first.stderr
    again = box(start + "ask() { echo Robin; }\nown_keys() { :; }\nwrite_var_to_env() { echo \"$1=$2\"; }\n" + text[app:done])
    assert "new: 1" in again.stdout and "ALICE_APP=on" in again.stdout, again.stderr
    assert "new: 0" in box(start).stdout                          # all done: an update is no new install


@pytest.mark.parametrize("command", ["bin/alice-app code", "bin/alice-up", "bin/alice-update --rollback --yes"])
@pytest.mark.parametrize("now, soon, helped", [("robin sudo", "robin sudo docker", True), ("robin sudo docker", "robin sudo docker", False),
                                               ("robin sudo", "robin sudo", False)])
def test_a_window_opened_before_docker_came(box, command: str, now: str, soon: str, helped: bool) -> None:
    """Its commands ended in "permission denied" until the next login."""
    programs = box.home / "programs"
    programs.mkdir()
    (programs / "id").write_text(f"""#!/bin/sh
case "$*" in -un) echo robin ;; -nG) echo "{now}" ;; "-nG robin") echo "{soon}" ;; *) exec {shutil.which("id")} "$@" ;; esac
""")
    (programs / "sg").write_text('#!/bin/sh\necho "sg: $* / gid=$GROUP_ID"\n')
    for f in programs.iterdir():
        f.chmod(0o755)
    done = box(f"export PATH={programs}:$PATH; {command}")
    assert ("sg: docker -c" in done.stdout) is helped, done.stdout + done.stderr
    if helped:
        assert command.split()[0] in done.stdout and command.split()[-1] in done.stdout and f"gid={os.getgid()}" in done.stdout
        again = box(f"export PATH={programs}:$PATH ALICE_IN_DOCKER_GROUP=1; {command}")
        assert "sg:" not in again.stdout                       # never in a circle


ODD = ["two\nlines", "it's", "caf\u00e9", "", "a\tb", "$HOME `x` \\ \"q\" & *"]


@pytest.mark.parametrize("arguments", [ODD, []])
@pytest.mark.parametrize("locale", ["C", "C.UTF-8"])
def test_what_was_typed_arrives_as_it_was(box, arguments: list[str], locale: str) -> None:
    """Ubuntu 24.04's ``sg`` hands the line to a plain sh, which doesn't know the $'...' of bash's %q."""
    programs = box.home / "programs"
    programs.mkdir()
    (programs / "id").write_text('#!/bin/sh\ncase "$*" in -un) echo robin ;; -nG) echo robin ;; "-nG robin") echo robin docker ;; *) echo 1000 ;; esac\n')
    (programs / "sg").write_text(f'#!/bin/sh\nexec {shutil.which("dash") or "/bin/sh"} -c "$3"\n')
    script = box.root / "bin/it's a caf\u00e9"
    script.write_text("""#!/bin/bash
ALICE_ROOT="$PWD"; . bin/_alice-env.sh
printf "%s\\0" "$ALICE_IN_DOCKER_GROUP" "$@"
""")
    for f in (*programs.iterdir(), script):
        f.chmod(0o755)
    done = subprocess.run([str(script), *arguments], cwd=box.root, capture_output=True, timeout=30,
                          env={"HOME": str(box.home), "PATH": f"{programs}:{FAKE_DOCKER}:{os.environ['PATH']}",
                               "FAKE_DOCKER": str(box.docker), "LC_ALL": locale})
    assert done.stdout.decode().split("\0")[:-1] == ["1", *arguments], done.stderr


def test_the_installer_hands_its_line_over_the_same_way() -> None:
    def quoting(name: str) -> list[str]:
        return [line.strip() for line in (REPO / name).read_text().splitlines() if line.strip().startswith("for_sh()")]
    assert len(quoting("install.sh")) == 1 and quoting("install.sh") == quoting("bin/_alice-env.sh")
    for name in ("install.sh", "bin/_alice-env.sh"):
        assert 'exec sg docker -c "$(for_sh ' in (REPO / name).read_text()


@pytest.mark.parametrize("before", ["", "ALICE_AUTH_MODE=pi\n"])       # chosen now, or in a run that broke off
@pytest.mark.parametrize("signed_in", [False, True])
def test_chatgpt_without_its_sign_in_stops_before_the_build(box, signed_in: bool, before: str) -> None:
    """It built for 20 minutes, and then she couldn't answer."""
    text = (REPO / "install.sh").read_text()
    says = text[text.index("info()   {"):text.index("ask()    {")]
    signing_in = text[text.index("# ---- 3. Claude authentication"):text.index("# ---- 4. optional Signal")]
    env = box.home / "alice.env"
    env.write_text(before)
    if signed_in:
        (box.home / ".codex").mkdir()
        (box.home / ".codex/auth.json").write_text("{}")
    done = box(f"""set -euo pipefail; ALICE_ROOT=$PWD ENV_FILE={env} NEW_INSTALL=1 ALICE_MIND_DIR={box.home}/mind; . "$ENV_FILE"
GREEN= YELLOW= RED= RESET=
{says}
step() {{ :; }}; ask() {{ echo 3; }}; confirm() {{ return 1; }}
{signing_in}
echo GOES-ON""")
    built = (box.docker / "calls").read_text() if (box.docker / "calls").exists() else ""
    assert "build" not in built
    if signed_in:
        assert done.returncode == 0 and "GOES-ON" in done.stdout, done.stdout + done.stderr
        assert "ALICE_AUTH_MODE=pi" in env.read_text() and "backend: pi" in (box.home / "mind/config/model.yml").read_text()
    else:
        assert done.returncode == 1 and "GOES-ON" not in done.stdout
        assert "codex login --device-auth" in done.stdout and "install.sh" in done.stdout
        assert env.read_text() == before and not (box.home / "mind").exists()       # next time it asks again


# ─── a slow first start ──────────────────────────────────────────────


def _calls(box) -> list[str]:
    file = box.docker / "calls"
    return file.read_text().splitlines() if file.exists() else []


def _app_ups(box) -> int:
    return sum(c.startswith("compose up") and c.endswith(" app") for c in _calls(box))


@pytest.fixture
def owners(box):
    """An install with the app, as install.sh leaves it before the start."""
    env = box.home / ".config/alice/alice.env"
    env.parent.mkdir(parents=True)
    env.write_text("ALICE_APP=on\n")
    return box


def test_unhealthy_on_the_way_is_no_reason_to_stop(owners) -> None:
    """Docker says it after three minutes; an old PC wasn't through then, and the app was left out."""
    (owners.docker / "health").write_text("starting unhealthy unhealthy healthy")
    done = owners("ALICE_UP_PAUSE=0 bin/alice-up")
    assert done.returncode == 0, done.stdout + done.stderr
    assert _app_ups(owners) == 1


@pytest.mark.parametrize("installer", [True, False])
def test_giving_up_it_says_what_is_missing_and_what_to_type(owners, installer: bool) -> None:
    (owners.docker / "health").write_text("unhealthy")
    (owners.docker / "missing").write_text("speaking thinking")
    done = owners(f"ALICE_UP_TIMEOUT=1 ALICE_UP_WAIT={int(installer)} bin/alice-up")
    assert done.returncode == 1 and not _app_ups(owners)
    assert "Not there yet: speaking thinking." in done.stderr and "Nothing is lost" in done.stderr
    assert (str(owners.root / "install.sh") in done.stderr) is installer


def test_started_again_after_giving_up_the_app_comes(owners) -> None:
    (owners.docker / "health").write_text("unhealthy")
    assert owners("ALICE_UP_TIMEOUT=0 bin/alice-up").returncode == 1
    (owners.docker / "health").write_text("healthy")
    assert owners("bin/alice-up && bin/alice-app code").returncode == 0 and _app_ups(owners) == 1
    assert owners("bin/alice-up").returncode == 0 and _app_ups(owners) == 1        # it is there: nothing to do


def test_without_the_app_a_second_run_adds_none(box) -> None:
    assert box("bin/alice-up && bin/alice-up").returncode == 0 and _app_ups(box) == 0


def test_the_installer_waits_for_a_running_unhealthy_alice_and_never_replaces_her(owners) -> None:
    assert owners("bin/alice-up").returncode == 0
    ups = [c for c in _calls(owners) if c.startswith("compose up") and c.endswith(" alice")]
    (owners.docker / "health").write_text("unhealthy")
    by_hand = owners("bin/alice-up")
    assert by_hand.returncode == 1 and "refusing to recreate" in by_hand.stderr
    (owners.docker / "health").write_text("unhealthy unhealthy healthy")
    assert owners("ALICE_UP_WAIT=1 ALICE_UP_PAUSE=0 bin/alice-up").returncode == 0
    assert [c for c in _calls(owners) if c.startswith("compose up") and c.endswith(" alice")] == ups
    assert 'ALICE_UP_WAIT=1 "$ALICE_ROOT/bin/alice-up"' in (REPO / "install.sh").read_text()


# ─── Signal in the installer ─────────────────────────────────────────


@pytest.mark.parametrize("all_options, number, kept", [
    (0, "+15555550100", ""), (1, "+15555550100", "+15555550100"), (1, "+1 (555) 555-0100", "+15555550100"),
    (1, "", ""), (1, "no", ""), (1, "5555550100", "")])
def test_signal_is_asked_only_with_all_options_and_an_odd_number_means_no(box, all_options: int, number: str, kept: str) -> None:
    text = (REPO / "install.sh").read_text()
    part = text[text.index("# ---- 4. optional Signal"):text.index("# ---- 4b. optional A2A")]
    env = box.home / "alice.env"
    env.write_text("SIGNAL_ACCOUNT=\nALLOWED_SENDERS=\n")
    done = box(f"""set -euo pipefail; ENV_FILE={env} ALL_OPTIONS={all_options}
step() {{ echo "$*"; }}; info() {{ :; }}; ok() {{ :; }}; warn() {{ echo "$*"; }}; confirm() {{ echo ASKED; }}
ask() {{ case "$1" in SIGNAL_ACCOUNT*) echo "{number}" ;; *) echo "+15555550101:Sam" ;; esac; }}
{part}""")
    assert done.returncode == 0, done.stderr
    assert ("ASKED" in done.stdout) is bool(all_options)
    assert env.read_text() == f"SIGNAL_ACCOUNT={kept}\nALLOWED_SENDERS={'+15555550101:Sam' if kept else ''}\n"


@pytest.mark.parametrize("data, linked", [({}, False), ({"accounts.json": '{"accounts":[{"number":"+15555550199"}]}'}, False),
                                          ({"accounts.json": '{"accounts":[{"number":"+15555550100"}]}'}, True), ({"+15555550100": "{}"}, True)])
def test_signal_cli_isnt_started_for_a_number_that_was_never_linked(tmp_path: Path, data: dict, linked: bool) -> None:
    """It ended at once, once a second. The daemon asks the same question in Python."""
    from alice_speaking.infra.signal_link import never_linked
    for name, text in data.items():
        (tmp_path / name).write_text(text)
    run = (REPO / "sandbox/s6/signal-daemon/run").read_text()
    [ask] = [line for line in run.splitlines() if line.startswith("linked()")]
    done = subprocess.run(["bash", "-c", f"{ask}\nlinked"], env={**os.environ, "SIGNAL_DATA": str(tmp_path), "SIGNAL_ACCOUNT": "+15555550100"})
    assert (done.returncode == 0) is linked
    assert never_linked("+15555550100", "http://localhost:8080", tmp_path) is not linked
    assert not never_linked("+15555550100", "http://10.0.0.9:8080", tmp_path)          # somebody else's signal-cli: can't tell


def test_the_service_starts_by_itself_once_the_number_is_linked(tmp_path: Path) -> None:
    """Until then it waits and says so once in its log."""
    home, stub, log = tmp_path / "home", tmp_path / "bin", tmp_path / "state/daemon/signal-daemon.log"
    stub.mkdir()
    for name, does in {"signal-cli": "echo STARTED", "s6-setuidgid": 'shift; exec "$@"', "chown": ":", "sleep": "exec /bin/sleep 0.05"}.items():
        (stub / name).write_text(f"#!/bin/bash\n{does}\n")
        (stub / name).chmod(0o755)
    text = (REPO / "sandbox/s6/signal-daemon/run").read_text().replace("/state/", f"{tmp_path}/state/").replace("/home/alice/", f"{home}/")
    service = subprocess.Popen(["bash", "-c", text], env={"PATH": f"{stub}:{os.environ['PATH']}", "SIGNAL_ACCOUNT": "+15555550100"})
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            service.wait(1)
        assert log.read_text().count("never linked") == 1 and "STARTED" not in log.read_text()
        data = home / ".local/share/signal-cli/data"
        data.mkdir(parents=True)
        (data / "accounts.json").write_text('{"accounts":[{"number":"+15555550100"}]}')
        assert service.wait(20) == 0 and "STARTED" in log.read_text()
    finally:
        service.kill()


def test_the_long_build_is_announced_only_when_there_is_one(box) -> None:
    text = (REPO / "install.sh").read_text()
    start = text[text.index("# ---- 5. bring up the sandbox"):text.index("# ---- 6. smoke test")]
    script = f"set -euo pipefail; ALICE_ROOT=$PWD; step() {{ :; }}; ok() {{ :; }}; info() {{ echo \"$*\"; }}\n{start}"
    first, again = box(script), box(script)
    assert "10-20 minutes" in first.stdout and "already here" not in first.stdout, first.stderr
    assert "already here" in again.stdout and "10-20 minutes" not in again.stdout, again.stderr
