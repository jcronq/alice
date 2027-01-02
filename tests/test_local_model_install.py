"""An install with nothing but a model on the owner's own computer: no Claude, no ChatGPT."""

from __future__ import annotations

import http.server
import importlib.util
import json
import os
import pathlib
import re
import shutil
import subprocess
import threading
from pathlib import Path

import pytest
import yaml

from alice_speaking.outbound_privacy.judge import _ask as ask_for_real      # conftest puts a stand-in there
from core.config.model import load as load_model_config
from kernels.pi.plan_errors import classify

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "bin/_alice-local-model.py"
_spec = importlib.util.spec_from_file_location("alice_local_model", SCRIPT)
local = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(local)


class Server:
    """A model server, and LiteLLM too: both speak the same language."""

    def __init__(self, models=("big:30b", "small:8b"), *, window=65_536, kind="llama.cpp", key="", tools=True, error="") -> None:
        self.messages: list[dict] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_a) -> None: ...

            def say(self, status: int, body: dict) -> None:
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                if key and self.headers.get("authorization") != f"Bearer {key}":
                    return self.say(401, {})
                self.say(*{
                    "/v1/models": (200, {"data": [{"id": m} for m in models]}),
                    "/props": (200, {"default_generation_settings": {"n_ctx": window}}) if kind == "llama.cpp" else (404, {}),
                    "/api/version": (200, {"version": "1"}) if kind == "ollama" else (404, {}),
                    "/api/ps": (200, {"models": [{"name": m, "context_length": window} for m in models]}),
                }.get(self.path, (404, {})))

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                if self.path == "/api/show":
                    return self.say(200, {"capabilities": ["completion", *(["tools"] if tools else [])]})
                outer.messages.append({**body, "authorization": self.headers.get("authorization")})
                if error:
                    return self.say(500, {"error": {"message": error}})
                self.say(200, {"choices": [{"message": {"role": "assistant", "content": "Hello there!"}}]})

        self._http = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._http.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self._http.serve_forever, daemon=True).start()

    def __enter__(self) -> "Server":
        return self

    def __exit__(self, *_exc) -> None:
        self._http.shutdown()
        self._http.server_close()


@pytest.fixture
def owner(tmp_path: Path):
    """The script as install.sh calls it, in an empty home. ``answers`` are typed in, one a line."""
    (tmp_path / "mind/config").mkdir(parents=True)
    (tmp_path / "mind/config/alice.config.json").write_text('{"speaking": {"soul_pages": true}}')
    conf = tmp_path / ".config/alice"
    conf.mkdir(parents=True)
    (conf / "alice.env").write_text("LITELLM_MASTER_KEY=sk-test\n")

    def run(*args: str, answers: tuple[str, ...] = (), proxy: str = "") -> subprocess.CompletedProcess:
        return subprocess.run(
            ["python3", str(SCRIPT), *args], input="".join(f"{a}\n" for a in answers), text=True, capture_output=True,
            timeout=60, env={"PATH": os.environ["PATH"], "HOME": str(tmp_path), "ALICE_LITELLM_LOCAL_URL": proxy})

    run.home, run.mind, run.env, run.list = tmp_path, tmp_path / "mind", conf / "alice.env", conf / "litellm.yaml"
    return run


# ─── the address, and what is asked ──────────────────────────────────


@pytest.mark.parametrize("typed, address, port", [
    ("192.0.2.5:11434", "http://192.0.2.5:11434", True),
    (" http://192.0.2.5:11434/ ", "http://192.0.2.5:11434", True),
    ("http://192.0.2.5:11434/v1", "http://192.0.2.5:11434", True),
    ("http://192.0.2.5:11434/v1/", "http://192.0.2.5:11434", True),
    ("http://192.0.2.5:8000/v1/chat/completions", "http://192.0.2.5:8000", True),
    ("HTTPS://models.example/llm/v1/", "https://models.example/llm", True),
    ("workstation", "http://workstation", False),
])
def test_addresses_as_people_type_them(typed: str, address: str, port: bool) -> None:
    assert local.plain_address(typed) == (address, port)


def test_this_computer_has_another_name_inside_the_container() -> None:
    assert local.from_container("http://localhost:11434") == "http://host.docker.internal:11434"
    assert local.from_container("http://127.0.0.1:8080/x") == "http://host.docker.internal:8080/x"
    assert local.from_container("http://192.0.2.5:11434") == "http://192.0.2.5:11434"
    litellm = yaml.safe_load((REPO / "sandbox/docker-compose.yml").read_text())["services"]["litellm"]
    assert "host.docker.internal:host-gateway" in litellm["extra_hosts"]
    assert local.KEY_NAME in litellm["environment"]


def test_the_list_is_written_for_litellm_and_the_key_is_not_in_it(owner) -> None:
    assert owner("prepare").returncode == 0
    assert yaml.safe_load(owner.list.read_text())["model_list"] == []
    with Server(key="it's $ecret") as server:
        done = owner("ask", answers=(f"localhost:{server.port}/v1/", "it's $ecret", "1"))
    assert done.returncode == 0, done.stdout + done.stderr
    assert " 1  big:30b" in done.stdout and "2  small:8b" in done.stdout and "$ecret" not in done.stdout
    data = yaml.safe_load(owner.list.read_text())
    assert data["model_list"] == [{"model_name": "local-model", "litellm_params": {
        "model": "openai/big:30b", "api_base": f"http://host.docker.internal:{server.port}/v1",
        "api_key": "os.environ/ALICE_LOCAL_MODEL_KEY"}}]
    # LiteLLM's image runs as a user of its own, and has to read this file.
    assert owner.list.stat().st_mode & 0o777 == 0o644 and "$ecret" not in owner.list.read_text()
    assert owner.env.stat().st_mode & 0o777 == 0o600
    shown = subprocess.run(["bash", "-c", f'. {owner.env}; printf "%s|%s" "$ALICE_LOCAL_MODEL_KEY" "$ALICE_LITELLM_CONFIG"'],
                           capture_output=True, text=True, env={"PATH": os.environ["PATH"]})
    assert shown.stdout == f"it's $ecret|{owner.list}"


def test_without_an_answer_it_says_why_and_one_can_go_on_without(owner) -> None:
    with Server() as server:
        gone = server.port
    done = owner("ask", answers=(f"127.0.0.1:{gone}", "http://:x", "s"))
    assert done.returncode == 3
    assert "nothing listens at that address" in done.stdout and "OLLAMA_HOST=0.0.0.0" in done.stdout
    assert "doesn't look like an address" in done.stdout
    assert not owner.list.exists()


# ─── trying it out ───────────────────────────────────────────────────


def chosen(owner, server: Server) -> None:
    assert owner("prepare").returncode == 0
    assert owner("ask", answers=(server.url, "big:30b", "")).returncode == 0


def test_one_message_goes_out_and_the_model_gets_into_alices_list(owner) -> None:
    with Server() as server:
        chosen(owner, server)
        done = owner("try", str(owner.mind), proxy=server.url)
        [message] = server.messages
        assert owner("check").stdout.strip() == f"big:30b at http://host.docker.internal:{server.port}"
    assert done.returncode == 0 and "Hello there!" in done.stdout, done.stdout + done.stderr
    assert message["model"] == "local-model" and message["tools"] and message["authorization"] == "Bearer sk-test"
    text = (owner.mind / "config/pi-models.json").read_text()
    provider = json.loads(text)["providers"]["litellm"]
    assert provider["models"][0]["id"] == "local-model" and provider["models"][0]["contextWindow"] == 65_536
    # The mind is a git repository, perhaps with a remote: the name of the key, not the key.
    assert provider["apiKey"] == "$LITELLM_MASTER_KEY" and "sk-test" not in text
    assert "ALICE_LOCAL_MODEL=on" in owner.env.read_text()
    assert owner("check").returncode == 1


@pytest.mark.parametrize("server, says", [
    ({"window": 4096}, "holds only 4096 tokens"),
    ({"window": 4096, "kind": "ollama"}, "OLLAMA_CONTEXT_LENGTH=65536"),
    ({"kind": "ollama", "tools": False}, "can't use tools"),
    ({"error": "OpenAIException - Connection error."}, "Let it listen for others too"),
    ({"error": "tools param requires --jinja flag"}, "started with --jinja"),
])
def test_what_doesnt_work_is_said_and_nothing_is_switched_on(owner, server: dict, says: str) -> None:
    with Server(**server) as running:
        chosen(owner, running)
        done = owner("try", str(owner.mind), proxy=running.url)
    assert done.returncode == 4 and says in done.stdout, done.stdout + done.stderr
    assert "ALICE_LOCAL_MODEL=on" not in owner.env.read_text()
    assert not (owner.mind / "config/pi-models.json").exists()


def test_ollama_as_a_service_here_gets_lines_to_copy(tmp_path: Path, monkeypatch) -> None:
    """Both settings at once, for somebody who has never edited a service."""
    monkeypatch.setattr(local, "OLLAMA_SERVICE", tmp_path / "ollama.service")
    here = "http://host.docker.internal:11434"
    assert "OLLAMA_HOST=0.0.0.0" in " ".join(local.why_not("Connection error.", here))      # no service: in general
    (tmp_path / "ollama.service").write_text("")
    lines = local.why_not("Connection error.", here)
    commands = "\n".join(line for line in lines if re.match(r"F=|sudo|printf", line))
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/sudo").write_text('#!/bin/sh\nexec "$@"\n')
    (tmp_path / "bin/systemctl").write_text(f'#!/bin/sh\necho "$@" >> {tmp_path}/calls\n')
    for name in ("sudo", "systemctl"):
        (tmp_path / "bin" / name).chmod(0o755)
    subprocess.run(["bash", "-ec", commands.replace("/etc/systemd", str(tmp_path))], check=True, capture_output=True,
                   env={"PATH": f"{tmp_path}/bin:{os.environ['PATH']}"})
    assert (tmp_path / "system/ollama.service.d/zz-alice.conf").read_text() == (
        "[Service]\nEnvironment=OLLAMA_HOST=0.0.0.0 OLLAMA_CONTEXT_LENGTH=65536\n")
    assert (tmp_path / "calls").read_text().split() == ["daemon-reload", "restart", "ollama"]
    assert not local.ollama_here("http://192.0.2.5:11434") and not local.ollama_here("http://localhost:8080")


@pytest.mark.parametrize("typed, window", [("", 65_536), ("128k", 131_072), ("100,000", 100_000)])
def test_a_server_that_doesnt_say_how_much_fits(owner, typed: str, window: int) -> None:
    with Server(kind="other") as server:
        chosen(owner, server)
        done = owner("try", str(owner.mind), proxy=server.url, answers=(typed,))
    assert done.returncode == 0, done.stdout + done.stderr
    models = json.loads((owner.mind / "config/pi-models.json").read_text())["providers"]["litellm"]["models"]
    assert models[0]["contextWindow"] == window


def test_other_models_in_the_list_stay(owner) -> None:
    path = owner.mind / "config/pi-models.json"
    path.write_text(json.dumps({"providers": {"x": {"models": []}, "litellm": {"models": [{"id": "mine"}]}}}))
    local.pi_models(owner.mind, "big:30b", 65_536, True)
    local.pi_models(owner.mind, "big:30b", 65_536, True)
    data = json.loads(path.read_text())["providers"]
    assert "x" in data and [m["id"] for m in data["litellm"]["models"]] == ["mine", "local-model"]


# ─── the settings of every part ──────────────────────────────────────

#: Experiments are run by Claude Code. Without an account they are switched off (alice_thinking/wake.py).
NEEDS_CLAUDE = {"ALICE_EXPERIMENT_SUBAGENT_MODEL"}


def test_every_part_that_names_a_model_names_this_one(owner) -> None:
    """A part that is added to the compose file later must not go on asking for a Claude model."""
    local.pi_models(owner.mind, "big:30b", 65_536, False)
    owner.env.write_text((REPO / "config/alice.env.example").read_text())
    assert owner("settings", str(owner.mind), "only").returncode == 0
    lines = dict(re.findall(r"(?m)^(\w+)=(.*)$", owner.env.read_text()))
    compose = yaml.safe_load((REPO / "sandbox/docker-compose.yml").read_text())["services"]["alice"]["environment"]
    names = {n for n in compose if n.endswith("_MODEL")} - NEEDS_CLAUDE
    assert len(names) > 10
    assert {n: lines[n] for n in names if not lines[n].endswith("local-model")} == {}
    assert lines["ALICE_AUTH_MODE"] == "local"
    speaking = json.loads((owner.mind / "config/alice.config.json").read_text())["speaking"]
    assert speaking["soul_pages"] is True and speaking["privacy_check"]["model"] == "litellm/local-model"
    assert 28_000 < speaking["context_compaction_threshold"] < 65_536 - 16_384


def test_beside_an_account_only_the_small_jobs_change(owner) -> None:
    before = (REPO / "config/alice.env.example").read_text()
    owner.env.write_text(before)
    config = (owner.mind / "config/alice.config.json").read_text()
    assert owner("settings", str(owner.mind), "beside").returncode == 0
    changed = set(owner.env.read_text().splitlines()) - set(before.splitlines())
    assert {line.split("=")[0] for line in changed} == {
        "LITELLM_QWEN_MODEL", "LITELLM_LABEL_MODEL", "LITELLM_NARRATOR_MODEL", "LITELLM_FACE_CAPTION_MODEL",
        "ALICE_CORRECTION_CASCADE_MODEL"}
    assert (owner.mind / "config/alice.config.json").read_text() == config


@pytest.mark.parametrize("args, speaking, thinking", [
    (("local", "local-thinking"), ("pi", "litellm/local-model"), ("pi", "litellm/local-model")),
    (("subscription", "local-thinking"), ("subscription", None), ("pi", "litellm/local-model")),
    (("subscription", ""), ("subscription", None), ("subscription", None)),
])
def test_the_model_file(tmp_path: Path, args: tuple, speaking: tuple, thinking: tuple) -> None:
    subprocess.run([str(REPO / "bin/_alice-model-yml.sh"), args[0], str(tmp_path), args[1]], check=True)
    got = load_model_config(tmp_path)
    assert got.thinking.enabled is False
    for spec, (backend, model) in ((got.speaking, speaking), (got.thinking, thinking)):
        assert spec.backend == backend and (model is None or spec.model == model)


# ─── install.sh ──────────────────────────────────────────────────────

DOCKER = """#!/bin/bash
echo "$*" >> "$HOME/calls"
case "$1" in inspect) echo "healthy 0" ;; esac
"""


@pytest.fixture
def installer(tmp_path: Path):
    """The part of install.sh about the model, with a made-up docker. Typed answers as for ``owner``."""
    root, home = tmp_path / "alice", tmp_path / "home"
    for name in ("bin", "config", "sandbox"):
        shutil.copytree(REPO / name, root / name, ignore=shutil.ignore_patterns("__pycache__", "docker-compose.override.yml"))
    (home / "mind/config").mkdir(parents=True)
    (home / "programs").mkdir()
    (home / "programs/docker").write_text(DOCKER)
    (home / "programs/docker").chmod(0o755)
    env = home / ".config/alice/alice.env"
    env.parent.mkdir(parents=True)
    shutil.copy(REPO / "config/alice.env.example", env)
    text = (REPO / "install.sh").read_text()
    helpers = text[text.index("# ---- output helpers"):text.index("ALL_OPTIONS=0")]
    model = text[text.index("# ---- 3. Claude authentication"):text.index("# ---- 4. optional Signal")]
    app = text[text.index('if [ "$NEW_INSTALL" = 1 ]; then'):text.index("# ---- 5. bring up the sandbox")]

    def run(*answers: str, proxy: str = "", new: int = 1) -> subprocess.CompletedProcess:
        script = (f"set -euo pipefail; ALICE_ROOT={root} ENV_FILE={env} NEW_INSTALL={new} ALICE_MIND_DIR={home}/mind "
                  f"UNFINISHED={home}/unfinished\nset -a; . $ENV_FILE; set +a\n{helpers}\n{model}\n{app}\necho GOES-ON")
        return subprocess.run(["bash", "-c", script], input="".join(f"{a}\n" for a in answers), text=True, capture_output=True,
                              timeout=90, env={"HOME": str(home), "PATH": f"{home}/programs:{os.environ['PATH']}",
                                               "ALICE_LITELLM_LOCAL_URL": proxy})

    run.env, run.mind, run.list, run.calls = env, home / "mind", env.parent / "litellm.yaml", home / "calls"
    return run


def value(env: Path, name: str) -> str:
    return dict(re.findall(r"(?m)^(\w+)=(.*)$", env.read_text())).get(name, "")


def test_no_is_the_default_and_then_all_is_as_before(installer) -> None:
    done = installer("", "1", "sk-ant-oat01-made-up", "Robin")
    assert "GOES-ON" in done.stdout, done.stdout + done.stderr
    assert not installer.list.exists() and "litellm" not in (installer.calls.read_text() if installer.calls.exists() else "")
    assert value(installer.env, "ALICE_LITELLM_CONFIG") == "" and value(installer.env, "ALICE_LOCAL_MODEL") == ""
    assert yaml.safe_load((installer.mind / "config/model.yml").read_text())["thinking"]["backend"] == "subscription"


def test_only_ones_own_model_and_again(installer) -> None:
    with Server() as server:
        done = installer("y", server.url, "1", "", "", "Robin", proxy=server.url)
        assert "GOES-ON" in done.stdout and "No account needed" in done.stdout, done.stdout + done.stderr
        assert "Claude subscription (default)" not in done.stdout
        calls = installer.calls.read_text()
        assert "compose up -d litellm" in calls and "compose up -d alice" not in calls
        # The key LiteLLM was started with is the one Alice gets.
        assert value(installer.env, "LITELLM_MASTER_KEY").startswith("sk-")
        assert server.messages[0]["authorization"] == f"Bearer {value(installer.env, 'LITELLM_MASTER_KEY')}"
        assert value(installer.env, "ALICE_PORTS") == "local" and installer.env.read_text().count("LITELLM_MASTER_KEY=") == 1
        assert yaml.safe_load((installer.mind / "config/model.yml").read_text())["speaking"]["model"] == "litellm/local-model"

        files = (installer.env, installer.list, *(installer.mind / "config").iterdir())
        before = [f.read_bytes() for f in files]
        installer.calls.unlink()
        again = installer(proxy=server.url, new=0)
        assert "GOES-ON" in again.stdout and "Already set up: big:30b" in again.stdout, again.stdout + again.stderr
        assert [f.read_bytes() for f in files] == before
        assert not installer.calls.exists() and len(server.messages) == 1


def test_broken_off_before_the_question_about_an_account(installer) -> None:
    with Server() as server:
        first = installer("y", server.url, "1", "", "y", proxy=server.url)           # closed at the account
        assert "GOES-ON" not in first.stdout
        again = installer("", "Robin", proxy=server.url)
    assert "GOES-ON" in again.stdout and "No account needed" in again.stdout, again.stdout + again.stderr
    assert value(installer.env, "ALICE_AUTH_MODE") == "local"


def test_beside_an_account(installer) -> None:
    with Server() as server:
        done = installer("y", server.url, "1", "", "y", "1", "sk-ant-oat01-made-up", "Robin", proxy=server.url)
    assert "GOES-ON" in done.stdout, done.stdout + done.stderr
    models = yaml.safe_load((installer.mind / "config/model.yml").read_text())
    assert (models["speaking"]["backend"], models["thinking"]["model"]) == ("subscription", "litellm/local-model")
    assert value(installer.env, "ALICE_AUTH_MODE") == ""


def test_a_model_that_doesnt_answer_leads_back_to_the_account(installer) -> None:
    with Server(error="boom") as server:
        done = installer("y", server.url, "1", "", "", "s", "1", "sk-ant-oat01-made-up", "Robin", proxy=server.url)
        assert len(server.messages) == 2                                   # Enter: once more
    assert "GOES-ON" in done.stdout and "What came back: boom" in done.stdout, done.stdout + done.stderr
    assert yaml.safe_load(installer.list.read_text())["model_list"] == []
    assert value(installer.env, "ALICE_LOCAL_MODEL") == "" and not (installer.mind / "config/pi-models.json").exists()


def test_with_nobody_there_to_answer_it_stops(installer) -> None:
    with Server(error="boom") as server:
        done = installer("y", server.url, "1", "", proxy=server.url)
        assert len(server.messages) == 1
    assert done.returncode == 1 and "Stopped." in done.stdout


def test_giving_up_on_another_model_keeps_the_old_one(installer) -> None:
    with Server() as server:
        installer("y", server.url, "1", "", "", "Robin", proxy=server.url)
    before = installer.list.read_text()
    with Server(error="boom") as other:
        done = installer("y", other.url, "2", "a-key", "s", proxy=other.url, new=0)
    assert "GOES-ON" in done.stdout and "It stays as it was" in done.stdout, done.stdout + done.stderr
    assert installer.list.read_text() == before and value(installer.env, "ALICE_LOCAL_MODEL_KEY") == ""


# ─── parts that took an account for granted ──────────────────────────


@pytest.mark.parametrize("error, kind", [
    ("500: litellm.InternalServerError: OpenAIException - Connection error.", "own_away"),
    ("401: litellm.AuthenticationError: OpenAIException - invalid api key", "own_away"),
    ("400: request (70000 tokens) exceeds the available context size (65536 tokens)", "own_too_long"),
    ("something else", None),
])
def test_she_doesnt_blame_chatgpt_for_ones_own_model(error: str, kind) -> None:
    problem = classify(error, "litellm/local-model")
    assert (problem.kind if problem else None) == kind
    assert problem is None or "ChatGPT" not in problem.message()


@pytest.mark.asyncio
@pytest.mark.parametrize("answer, stop", [('{"verdict": "go"}', False), ("well, perhaps", None)])
async def test_the_privacy_check_asks_ones_own_model(monkeypatch, answer: str, stop) -> None:
    from alice_speaking.outbound_privacy import judge as mod
    from core import llm_client

    asked = {}

    async def complete(self, prompt: str, *, system_prompt: str = "") -> str:
        asked.update(model=self._model, prompt=prompt)
        return answer

    monkeypatch.setattr(mod, "_ask", ask_for_real)
    monkeypatch.setattr(llm_client.LLMClient, "complete_text", complete)
    question = mod.judge(mod.Question(message="Dinner at 7?", readers="a group"), model="litellm/local-model")
    if stop is None:
        with pytest.raises(mod.NoVerdict):
            await question
    else:
        assert (await question).stop is stop
    assert asked["model"] == "local-model" and "Dinner at 7?" in asked["prompt"]


def test_the_viewer_needs_no_claude_account_for_a_model_on_pi(monkeypatch, tmp_path: pathlib.Path) -> None:
    from core.config.model import BackendSpec
    from viewer import narrative

    for name in ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ALICE_CONFIG", str(tmp_path / "none"))
    assert narrative._ensure_auth(BackendSpec(backend="pi", harness="pi-mono")).mode == "pi"
    assert narrative._ensure_auth(BackendSpec()).mode == "none"


@pytest.mark.parametrize("mode, code", [("local", 3), ("", 0)])
def test_github_work_is_off_without_an_account(tmp_path: pathlib.Path, mode: str, code: int) -> None:
    text = (REPO / "bin/_alice-github-configured").read_text()
    body = text[text.index("<<'PY'\n") + 6:text.rindex("PY")].replace("/home/alice/alice/src", str(REPO / "src"))
    done = subprocess.run(["python3", "-c", body], capture_output=True, text=True, env={
        "PATH": os.environ["PATH"], "HOME": str(tmp_path), "ALICE_AUTH_MODE": mode, "ALICE_FORGE_REPOS": "robin/alice"})
    assert done.returncode == code and ("Claude account" in done.stdout) is bool(code)
