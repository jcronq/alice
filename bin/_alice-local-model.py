#!/usr/bin/env python3
"""A model on the owner's own computer: what install.sh asks, writes and tries out.

  _alice-local-model.py prepare                  an empty list of models for LiteLLM, outside the repo
  _alice-local-model.py ask                      address, key and name; into that list. Exit 3: without one
  _alice-local-model.py try   MIND               one short message through LiteLLM; how much fits into the
                                                 model; then Alice's list of models. Exit 4: not usable yet
  _alice-local-model.py check                    is the server there, and has it the model?
  _alice-local-model.py settings MIND only|beside   the settings of every part that names a model
  _alice-local-model.py off                      empties the list again

Alice calls the model ``local-model`` everywhere; only LiteLLM's list knows its real name and where it is.
It runs on the owner's computer, before anything of Alice's is there: the standard library only.
Keys are never printed and never put on a command line.
"""
from __future__ import annotations

import getpass
import json
import os
import re
import shlex
import socket
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

#: The name every part of Alice uses. ``litellm/`` in front of it for pi: the provider in pi-models.json.
NAME = "local-model"
PI_NAME = f"litellm/{NAME}"
ENV_FILE = Path(os.environ.get("ALICE_CONFIG") or Path.home() / ".config/alice/alice.env")
LIST = ENV_FILE.parent / "litellm.yaml"
#: The setting with the model server's own key. Compose hands it to LiteLLM.
KEY_NAME = "ALICE_LOCAL_MODEL_KEY"
PROXY = os.environ.get("ALICE_LITELLM_LOCAL_URL", "http://127.0.0.1:4000")
#: Her own computer, seen from inside a container (extra_hosts in docker-compose.yml).
HOST = "host.docker.internal"
#: Where the usual programs listen, if somebody types an address without a port:
#: Ollama, llama.cpp, LM Studio, vLLM.
PORTS = (11434, 8080, 1234, 8000)
#: How much of a conversation the model must be able to hold, in tokens. Where the numbers come from:
#: docs/user/local-model.md, "How large the context window has to be".
SMALLEST, GOOD = 49_152, 65_536
BOLD, RESET = ("\033[1m", "\033[0m") if sys.stdout.isatty() else ("", "")


def say(text: str = "") -> None:
    print(f"    {text}" if text else "", flush=True)


def read_line(prompt: str) -> str:
    if sys.stdin.isatty():
        return input(prompt)
    # Byte by byte, as a shell does it: the lines after this one are for install.sh.
    print(prompt, end="", flush=True)
    line = b""
    while not line.endswith(b"\n"):
        got = os.read(0, 1)
        if not got:
            if line:
                break
            raise EOFError
        line += got
    return line.decode("utf-8", "replace").rstrip("\r\n")


def ask(question: str, default: str = "") -> str:
    return read_line(f"    {question} [{default}]: " if default else f"    {question}: ").strip() or default


def ask_secret(question: str) -> str:
    prompt = f"    {question}: "
    return (getpass.getpass(prompt) if sys.stdin.isatty() else read_line(prompt)).strip()


# ---- files -------------------------------------------------------------------


def write(path: Path, text: str, mode: int) -> None:
    """Whole or not at all, through a link if it is one."""
    path = Path(os.path.realpath(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode), "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def env_set(values: dict) -> None:
    lines = ENV_FILE.read_text(encoding="utf-8").splitlines() if ENV_FILE.exists() else []
    for key, value in values.items():
        at = next((i for i, line in enumerate(lines) if line.startswith(f"{key}=")), None)
        if at is None:
            lines.append(f"{key}={value}")
        else:
            lines[at] = f"{key}={value}"
    write(ENV_FILE, "\n".join(lines).rstrip("\n") + "\n", 0o600)


def env_get(key: str) -> str:
    """As a shell reads it, for what the installer writes."""
    found = ""
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines() if ENV_FILE.exists() else []:
        if line.startswith(f"{key}="):
            found = "".join(shlex.split(line.partition("=")[2], comments=True)[:1])
    return found


HEAD = """\
# The models LiteLLM offers to Alice. install.sh wrote this file; it is yours, and updates
# leave it alone. Alice knows the model as "local-model", whatever its real name is.
# After a change:  docker restart alice-litellm
# Its key, if it has one, is ALICE_LOCAL_MODEL_KEY in alice.env.
# More: docs/user/local-model.md
"""
TAIL = """
litellm_settings:
  drop_params: true        # leave out what the server doesn't know
  request_timeout: 3600    # a long text takes a model at home its time
router_settings:
  disable_cooldowns: true  # with one model, a pause after an error only hides what was wrong
general_settings:
  master_key: os.environ/LITELLM_MASTER_KEY
"""


def write_list(model: str = "", address: str = "") -> None:
    # LiteLLM runs as a user of its own, so everybody may read this. No key in it: that is in alice.env.
    write(LIST, model_list(model, address), 0o644)


def model_list(model: str = "", address: str = "") -> str:
    """LiteLLM's settings. A text in JSON is one in YAML too, so no name can break the file."""
    if not model:
        return f"{HEAD}\nmodel_list: []\n{TAIL}"
    return (f"{HEAD}\nmodel_list:\n"
            f"  - model_name: {NAME}\n"
            f"    litellm_params:\n"
            f"      model: {json.dumps('openai/' + model)}      # openai/ = any server that speaks OpenAI's language\n"
            f"      api_base: {json.dumps(address + '/v1')}\n"
            f"      api_key: os.environ/{KEY_NAME}      # in alice.env, if the server has one\n{TAIL}")


def configured() -> "tuple[str, str, str] | None":
    """(model, address, key) from the list, also if the owner has changed it by hand."""
    text = LIST.read_text(encoding="utf-8") if LIST.exists() else ""

    def value(name: str) -> str:
        m = re.search(rf"(?m)^\s+(?:- )?{name}:\s*(\"(?:[^\"\\]|\\.)*\"|[^\s#]+)", text)
        if not m:
            return ""
        return json.loads(m[1]) if m[1].startswith('"') else m[1].strip("'")

    model = value("model")
    if not model:
        return None
    return model.partition("/")[2] or model, plain_address(value("api_base"))[0], env_get(KEY_NAME)


# ---- the server --------------------------------------------------------------


def plain_address(typed: str) -> "tuple[str, bool]":
    """``http://host:port`` out of what people type, and whether they named a port."""
    text = typed.strip().strip("\"'")
    if not re.match(r"(?i)https?://", text):
        text = "http://" + re.sub(r"^\w*:?//", "", text)
    parts = urllib.parse.urlsplit(text)
    path = re.sub(r"/v1(/(models|chat/completions|completions))?/*$", "", parts.path.rstrip("/"))
    if not parts.hostname:
        raise ValueError("that is no address")
    named = parts.port is not None              # raises ValueError for a port that is none
    return f"{parts.scheme.lower()}://{parts.netloc}{path.rstrip('/')}", named or parts.scheme.lower() == "https"


def is_here(address: str) -> bool:
    host = (urllib.parse.urlsplit(address).hostname or "").lower()
    return host in ("localhost", "::1", "0.0.0.0", HOST) or host.startswith("127.")


def from_container(address: str) -> str:
    """``localhost`` in a container is the container itself."""
    if not is_here(address):
        return address
    parts = urllib.parse.urlsplit(address)
    return f"{parts.scheme}://{HOST}{f':{parts.port}' if parts.port else ''}{parts.path}"


def from_here(address: str) -> str:
    """The other way round. Docker Desktop knows the name on the computer itself too, Linux doesn't."""
    return address.replace(f"//{HOST}", "//127.0.0.1", 1)


def request(url: str, key: str = "", body: "dict | None" = None, timeout: float = 5.0) -> dict:
    headers = {"Accept": "application/json", "User-Agent": "alice-install"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    data = None
    if body is not None:
        headers["Content-Type"], data = "application/json", json.dumps(body).encode()
    # Nothing in between: these are addresses at home.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(urllib.request.Request(url, data, headers), timeout=timeout) as answer:
        got = json.loads(answer.read().decode("utf-8", "replace"))
    return got if isinstance(got, dict) else {}


class NoServer(Exception):
    """Why there is no list of models, for the owner. ``key``: it wants one."""

    def __init__(self, *lines: str, key: bool = False) -> None:
        super().__init__(" ".join(lines))
        self.lines, self.key = lines, key


def offered(address: str, key: str = "") -> "list[str]":
    """The names the server has to offer."""
    here = from_here(address)
    try:
        data = request(here + "/v1/models", key).get("data")
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise NoServer("The server is there, but wants a key" + (", and not this one." if key else "."), key=True) from None
        raise NoServer(f"Something answers there, but it has no list of models ({exc.code}).",
                       "Is it the right port? Ollama: 11434, llama.cpp: 8080, LM Studio: 1234, vLLM: 8000.") from None
    except (ValueError, UnicodeError):
        raise NoServer("Something answers there, but it isn't a model server.",
                       "Is it the right port? Ollama: 11434, llama.cpp: 8080, LM Studio: 1234, vLLM: 8000.") from None
    except OSError as exc:
        why = getattr(exc, "reason", exc)
        if isinstance(why, socket.gaierror):
            raise NoServer("There is no computer by that name. Try its number, such as 192.168.1.50.") from None
        if isinstance(why, ConnectionRefusedError):
            raise NoServer(
                "The computer is there, but nothing listens at that address. Either the model server",
                "isn't running, or the port is another one, or it listens only on that computer itself.",
                "For the last: Ollama needs OLLAMA_HOST=0.0.0.0, llama.cpp --host 0.0.0.0,",
                "LM Studio the switch \"Serve on Local Network\".") from None
        raise NoServer("No answer from there. Is that computer on, in the same network, and is the address",
                       "right? A firewall on it may also keep others out.") from None
    return [str(m["id"]) for m in data or [] if isinstance(m, dict) and m.get("id")] if isinstance(data, list) else []


def find(typed: str, key: str) -> "tuple[str, list[str]]":
    """The server at what was typed. Without a port the usual ones are tried too."""
    address, named = plain_address(typed)
    try:
        return address, offered(address, key)
    except NoServer as first:
        if first.key or named:
            raise
        host = urllib.parse.urlsplit(address)
        for port in PORTS:
            other = f"{host.scheme}://{host.netloc}:{port}"
            try:
                return other, offered(other, key)
            except NoServer as exc:
                if exc.key:
                    raise NoServer(f"There is a server at {other}, but it wants a key.", key=True) from None
        raise


def facts(address: str, key: str, model: str) -> dict:
    """What the server says about the model: ``window`` (tokens), ``tools``, ``vision``, ``kind``. All optional.
    There is no standard for it, so each of the usual programs is asked in its own way."""
    here, out = from_here(address), {}

    def get(path: str, body: "dict | None" = None) -> dict:
        try:
            return request(here + path, key, body)
        except (OSError, ValueError, UnicodeError):
            return {}

    def number(value: object) -> bool:
        return isinstance(value, int) and not isinstance(value, bool) and value > 0

    if get("/api/version").get("version"):
        out["kind"] = "ollama"
        can = get("/api/show", {"model": model}).get("capabilities")
        if isinstance(can, list):
            out["tools"], out["vision"] = "tools" in can, "vision" in can
        # Only a model that is loaded says how much it was given; what it could hold says nothing.
        for m in get("/api/ps").get("models") or []:
            if isinstance(m, dict) and model in (m.get("name"), m.get("model"), str(m.get("name")).partition(":latest")[0]):
                if number(m.get("context_length")):
                    out["window"] = m["context_length"]
        return out
    props = get("/props")
    n_ctx = (props.get("default_generation_settings") or {}).get("n_ctx")
    if number(n_ctx):
        out.update(kind="llama.cpp", window=n_ctx, vision=bool((props.get("modalities") or {}).get("vision")))
        return out
    loaded = get("/api/v0/models/" + urllib.parse.quote(model, safe="")).get("loaded_context_length")
    if number(loaded):
        return {"kind": "lmstudio", "window": loaded}
    for m in get("/v1/models").get("data") or []:
        if isinstance(m, dict) and m.get("id") == model and number(m.get("max_model_len")):
            return {"kind": "vllm", "window": m["max_model_len"]}
    return out


LARGER = {
    "ollama": ("In Ollama it is a setting of the server: OLLAMA_CONTEXT_LENGTH={n}. Set it where Ollama is started,",
               "then start Ollama again."),
    "llama.cpp": ("llama.cpp gets it when it is started: --ctx-size {n}  (with --parallel, that much for each).",),
    "lmstudio": ("In LM Studio it is the \"Context Length\" you choose when you load the model: {n}.",),
    "vllm": ("vLLM gets it when it is started: --max-model-len {n}.",),
}


OLLAMA_SERVICE = Path("/etc/systemd/system/ollama.service")


def ollama_here(address: str) -> "list[str]":
    """Both settings as lines to copy, if Ollama is a service on this very computer (what its own installer
    makes on Linux). The name of the file comes last in the alphabet, so that it counts."""
    if not (is_here(address) and OLLAMA_SERVICE.exists() and urllib.parse.urlsplit(address).port == PORTS[0]):
        return []
    return ["Ollama runs on this computer. Open a second Terminal window, copy these four lines into it",
            "and press Enter. They let it listen for others and make the window large enough:",
            "",
            "F=/etc/systemd/system/ollama.service.d/zz-alice.conf",
            "sudo mkdir -p ${F%/*}",
            f"printf '[Service]\\nEnvironment=OLLAMA_HOST=0.0.0.0 OLLAMA_CONTEXT_LENGTH={GOOD}\\n' | sudo tee $F",
            "sudo systemctl daemon-reload && sudo systemctl restart ollama",
            "",
            "Others in your home network can use your model then too: Ollama has no password.",
            "When that is done, press Enter here."]


# ---- what install.sh calls ---------------------------------------------------


def prepare() -> int:
    if configured() is None:
        write_list()
    env_set({"ALICE_LITELLM_CONFIG": f'"{LIST}"'})
    return 0


def choose(models: "list[str]") -> str:
    if len(models) == 1:
        say(f"It offers one model: {models[0]}")
        return models[0]
    if models:
        say("It offers these models:")
        for n, name in enumerate(models, 1):
            say(f"  {n:>2}  {name}")
    else:
        say("It doesn't say which models it has.")
    while True:
        got = ask("Which one? Its number or its name" if models else "The model's name")
        if got.isdigit() and 1 <= int(got) <= len(models):
            return models[int(got) - 1]
        if got and (not models or got in models):
            return got
        if got and f"{got}:latest" in models:
            return f"{got}:latest"
        say("That isn't in the list." if got else "Please type one.")


def ask_for_model() -> int:
    before = configured()
    say("Where is it? The address of the model server, such as 192.168.1.50:11434.")
    say("If it runs on this computer: localhost:11434")
    last = before[1] if before else ""
    last = last.replace(f"//{HOST}", "//localhost", 1)
    while True:
        typed = ask("Address, or s to go on without it", last)
        if typed.lower() == "s":
            return 3
        try:
            if not typed:
                continue
            address, _ = plain_address(typed)
        except ValueError:
            say("That doesn't look like an address. An example: 192.168.1.50:11434")
            continue
        last, key = typed, ""
        try:
            try:
                address, models = find(typed, key)
            except NoServer as exc:
                if not exc.key:
                    raise
                say(exc.lines[0])
                key = ask_secret("Its key (you don't see it while you type)")
                address, models = find(typed, key)
        except NoServer as exc:
            for line in exc.lines:
                say(line)
            say("Type the address again, or press Enter to try the same one once more.")
            continue
        break
    say(f"Found a model server at {address}")
    model = choose(models)
    if not key:
        say("Has the server a key (a password for programs)? Most at home have none: just press Enter.")
        key = ask_secret("Key")
    write_list(model, from_container(address))
    if key or env_get(KEY_NAME):
        env_set({KEY_NAME: shlex.quote(key)})       # a shell reads that file
    return 0


def why_not(answer: str, address: str) -> "list[str]":
    """LiteLLM's error in plain words, if it is one of the usual ones."""
    low = answer.lower()
    if re.search(r"connection ?error|cannot connect|connect call failed|connection refused|name or service|timed? ?out", low):
        if is_here(address):
            return ["Alice runs in a container, and from there this computer's model server can't be reached:",
                    "it listens only to programs directly on the computer. Let it listen for others too.",
                    *(ollama_here(address) or [
                        "Ollama needs OLLAMA_HOST=0.0.0.0, llama.cpp --host 0.0.0.0. A firewall can also be in the way."])]
        return ["Your computer reaches the server, but Alice's container doesn't. If you typed a name, try",
                "the number instead (192.168…): a container doesn't know all the names your computer knows."]
    if "jinja" in low:
        return ["llama.cpp has to be started with --jinja, or the model can't use tools, and Alice needs them."]
    if re.search(r"(does not|doesn't|not) support (tools|tool|function)", low):
        return ["This model can't use tools, and Alice does everything with tools. Choose another one."]
    if re.search(r"\b401\b|\b403\b|unauthorized|invalid api key|authentication", low):
        return ["The server wants a key, or another one."]
    return []


def message() -> "tuple[bool, str]":
    """One short message, with a tool beside it, because Alice never comes without. (Did it answer, what)"""
    body = {
        "model": NAME, "max_tokens": 1000,
        "messages": [{"role": "user", "content": "Say hello in one short sentence."}],
        "tools": [{"type": "function", "function": {
            "name": "look_up_time", "description": "The time now. Only if somebody asks for it.",
            "parameters": {"type": "object", "properties": {}}}}],
    }
    key = env_get("LITELLM_MASTER_KEY")
    try:
        got = request(PROXY + "/v1/chat/completions", key, body, timeout=float(os.environ.get("ALICE_TRY_SECONDS", "600")))
        said = got["choices"][0]["message"]
    except urllib.error.HTTPError as exc:
        text = exc.read().decode("utf-8", "replace")
        try:
            text = str(json.loads(text)["error"]["message"])
        except (ValueError, KeyError, TypeError):
            pass
        return False, text
    except (OSError, ValueError) as exc:
        return False, f"LiteLLM itself doesn't answer ({type(exc).__name__})."
    except (KeyError, IndexError, TypeError):
        return False, "The answer wasn't one."
    text = " ".join(str(said.get("content") or "").split())
    if text:
        return True, text[:200]
    if said.get("tool_calls"):
        return True, "(it used a tool, which is fine too)"
    if said.get("reasoning_content"):
        return True, "(it only thought aloud, but it works)"
    return False, "The answer was empty."


def try_it(mind: Path) -> int:
    found = configured()
    if found is None:
        say("No model is set up.")
        return 4
    model, address, key = found
    say(f"Sending {model} one short message. The first one can take minutes, while the model is loaded…")
    good, text = message()
    if not good:
        say(f"{BOLD}It didn't answer.{RESET}")
        for line in why_not(text, address):
            say(line)
        text = text.replace(key, "…") if key else text
        say("What came back: " + " ".join(text.split())[:300])
        return 4
    say(f"{BOLD}It answered:{RESET} {text}")
    known = facts(address, key, model)
    if known.get("tools") is False:
        say("But Ollama says that this model can't use tools, and Alice does everything with tools.")
        say("Choose another one, please.")
        return 4
    window = known.get("window")
    more = ollama_here(address) if known.get("kind") == "ollama" else []
    more = more or [line.format(n=GOOD) for line in LARGER.get(known.get("kind", ""), ())]
    if window is None:
        say("How much can the model hold at once, its context window? The server doesn't say. It is a")
        say(f"setting of the server, in tokens. Alice needs {SMALLEST}, better {GOOD} or more.")
        for line in more:
            say(line)
        while window is None:
            typed = re.sub(r"[ .,_']", "", ask("Context window in tokens", str(GOOD))).lower()
            if re.fullmatch(r"\d+k?", typed):
                window = int(typed.rstrip("k")) * (1024 if typed.endswith("k") else 1)
    if window < SMALLEST:
        say(f"{BOLD}But it holds only {window} tokens at once, and Alice needs at least {SMALLEST}{RESET}, better {GOOD}:")
        say("her instructions and tools alone fill a large part of that.")
        for line in more:
            say(line)
        return 4
    say(f"It holds {window} tokens at once." + ("" if window >= GOOD else f" That is enough, but tight; {GOOD} is better."))
    pi_models(mind, model, window, bool(known.get("vision")))
    env_set({"ALICE_LOCAL_MODEL": "on"})
    return 0


def pi_models(mind: Path, model: str, window: int, vision: bool) -> None:
    """The model in the list pi reads (kernels/pi/models_staging.py). What else is in it stays."""
    path = mind / "config/pi-models.json"
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    provider = data.setdefault("providers", {}).setdefault("litellm", {})
    provider.update(baseUrl="http://alice-litellm:4000/v1", api="openai-completions",
                    # The name of the variable, not the key: the mind is a git repository.
                    apiKey="$LITELLM_MASTER_KEY",
                    compat={"supportsStore": False, "supportsDeveloperRole": False,
                            "supportsReasoningEffort": False, "maxTokensField": "max_tokens"})
    entry = {"id": NAME, "name": f"{model} (your own)", "reasoning": False,
             "input": ["text", "image"] if vision else ["text"], "contextWindow": window, "maxTokens": 8192,
             "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0}}
    provider["models"] = [m for m in provider.get("models") or [] if m.get("id") != NAME] + [entry]
    write(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n", 0o644)


def settings(mind: Path, how: str) -> int:
    """``only``: every part uses this model. ``beside``: an account talks, this one does the small things."""
    values = {name: NAME for name in ("LITELLM_LABEL_MODEL", "LITELLM_NARRATOR_MODEL", "LITELLM_FACE_CAPTION_MODEL",
                                      "ALICE_CORRECTION_CASCADE_MODEL")}
    values["LITELLM_QWEN_MODEL"] = f"openai/{NAME}"       # goes through LiteLLM's library, which wants to know whose language
    if how == "only":
        values["ALICE_AUTH_MODE"] = "local"
        values.update({name: PI_NAME for name in (
            "ALICE_RUN_SUMMARY_MODEL", "ALICE_VIEWER_NARRATIVE_MODEL", "ALICE_VIEWER_BUCKET_MODEL",
            "ALICE_AGENT_DEFAULT_MODEL", "ALICE_AGENT_REVIEWER_MODEL", "ALICE_DESIGN_REVIEWER_MODEL",
            "ALICE_SPEAKING_PERISSUE_MODEL", "ALICE_SPEAKING_REVIEW_MODEL", "ALICE_THINKING_PERISSUE_MODEL",
            "ALICE_THINKING_STATUS_MODEL")})
        values.update({name: f"pi-mono:{NAME}" for name in (
            "ALICE_THINKING_RUNTIME_LABEL", "ALICE_SPEAKING_RUNTIME_LABEL", "ALICE_REVIEWER_RUNTIME_LABEL",
            "ALICE_DESIGN_REVIEWER_RUNTIME_LABEL")})
        path = mind / "config/alice.config.json"
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        speaking = data.setdefault("speaking", {})
        window = next(m["contextWindow"] for m in json.loads((mind / "config/pi-models.json").read_text(encoding="utf-8"))
                      ["providers"]["litellm"]["models"] if m["id"] == NAME)
        # She sums a long conversation up herself before pi has to, which does it 16,384 tokens before the end.
        speaking["context_compaction_threshold"] = (window - 16_384) * 7 // 8
        speaking.setdefault("privacy_check", {"model": PI_NAME, "timeout_seconds": 60})
        write(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n", 0o644)
    env_set(values)
    return 0


def check() -> int:
    found = configured()
    if found is None:
        say(f"{LIST} names no model.")
        return 1
    model, address, key = found
    try:
        models = offered(address, key)
    except NoServer as exc:
        say(f"Your model server at {address} can't be used right now:")
        for line in exc.lines:
            say(line)
        return 1
    if models and model not in models and f"{model}:latest" not in models:
        say(f"The server at {address} doesn't have {model} any more. It has: {', '.join(models[:8])}")
        return 1
    print(f"{model} at {address}")
    return 0


def main(args: "list[str]") -> int:
    try:
        if args == ["prepare"]:
            return prepare()
        if args == ["ask"]:
            return ask_for_model()
        if args == ["check"]:
            return check()
        if args == ["off"]:
            write_list()
            env_set({KEY_NAME: ""})
            return 0
        if len(args) == 2 and args[0] == "try":
            return try_it(Path(args[1]))
        if len(args) == 3 and args[0] == "settings" and args[2] in ("only", "beside"):
            return settings(Path(args[1]), args[2])
    except (EOFError, KeyboardInterrupt):
        print()
        return 130
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
