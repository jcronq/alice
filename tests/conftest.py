"""Shared pytest fixtures for the alice-speaking test suite."""

from __future__ import annotations

import ipaddress
import os
import pathlib
import socket
import socketserver
import traceback

import pytest

# Forge repo slugs have no built-in default (fail-loud); give the suite a
# fixed set *before* modules that resolve them at import time are loaded.
os.environ.setdefault("ALICE_FORGE_REPOS", "jcronq/cozyhem-engine,jcronq/alice")
os.environ.setdefault("ALICE_FORGE_REPO", "jcronq/alice")
# Never hit the Anthropic models API from tests (model.yml alias resolver).
os.environ.setdefault("ALICE_MODEL_ALIAS_OFFLINE", "1")
os.environ.setdefault("ALICE_BUG_FIX_REPO", "jcronq/modern-mud")
os.environ.setdefault("ALICE_TRUSTED_AUTHORS", "jcronq")
os.environ.setdefault("ALICE_BUG_FIX_TRUSTED_REPORTERS", "cronqj")
# A console started by a test must not attend to this machine's real phone calls.
os.environ.pop("ALICE_CONSOLE_CALLS_DIR", None)
os.environ.pop("ALICE_CONSOLE_TEXT_DIR", None)

# Shutting down a server waits for its loop to look, every half second: for a few hundred
# tests that start one, minutes.
socketserver.BaseServer.serve_forever.__defaults__ = (0.01,)

from alice_speaking.infra.config import Config, SPEAKING_DEFAULTS  # noqa: E402
from alice_speaking.domain.principals import (  # noqa: E402
    AddressBook,
    PrincipalChannel,
    PrincipalRecord,
)


@pytest.fixture(autouse=True)
def _isolate_status_dir(tmp_path_factory, monkeypatch):
    """Point ``status-reply`` thread writes at a tmp dir for every test.

    Code paths that post to a status-site thread (e.g. the bug-fix
    dispatcher's default poster) would otherwise append to the real
    ``~/alice-mind/inner/status/threads``.
    """
    monkeypatch.setenv("STATUS_DIR", str(tmp_path_factory.mktemp("status-dir-isolation")))
    yield


ROOT = str(pathlib.Path(__file__).resolve().parents[1])
NO_PROXY_THERE = 4                              # the port, see conftest.py at the top


def _on_this_machine(host: object) -> bool:
    host = host.decode() if isinstance(host, bytes) else host
    if not host or host == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(str(host).split("%")[0])
    except ValueError:
        return False
    return ip.is_loopback or ip.is_unspecified


@pytest.fixture(autouse=True)
def _nobody_outside_is_asked(monkeypatch):
    """No test reaches the internet or the house. Most code takes a failed connection calmly
    and nobody would notice, so the test itself fails, at its end. (Its child processes
    only get the proxy that isn't there, from the conftest.py at the top.)"""
    asked = set()

    def outside(who: str) -> None:
        ours = [f"{f.filename.rsplit('/', 1)[-1]}:{f.lineno}" for f in traceback.extract_stack()
                if "/site-packages/" not in f.filename and f.filename.startswith(ROOT)]
        asked.add(f"{who} (from {ours[-3] if len(ours) > 2 else 'a library'})")

    lookup = socket.getaddrinfo

    def getaddrinfo(host, *a, **kw):
        if not _on_this_machine(host):
            outside(str(host))
            raise socket.gaierror(socket.EAI_NONAME, "not from a test")
        return lookup(host, *a, **kw)

    def checked(connect):
        def f(self, address):
            if self.family in (socket.AF_INET, socket.AF_INET6) and (
                    not _on_this_machine(address[0]) or address[1] == NO_PROXY_THERE):
                outside("somebody through the proxy" if address[1] == NO_PROXY_THERE else f"{address[0]}:{address[1]}")
                raise ConnectionRefusedError("not from a test")
            return connect(self, address)
        return f

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    for name in ("connect", "connect_ex"):
        monkeypatch.setattr(socket.socket, name, checked(getattr(socket.socket, name)))
    yield
    assert not asked, f"the test asked somebody outside this machine: {sorted(asked)}"


@pytest.fixture(autouse=True)
def _no_live_calls_folder(monkeypatch):
    """The daemon's half of a phone call may not open this machine's real folder:
    it would replace ``wake.sock`` and rewrite ``policy.json`` under a running Alice."""
    from alice_speaking import calls

    live = {pathlib.Path("/state/calls"), pathlib.Path.home() / ".local/state/alice/calls"}
    init = calls.Calls.__init__

    def checked(self, *, folder, **kw):
        assert pathlib.Path(folder).resolve() not in {p.resolve() for p in live}, "a test on the live calls folder"
        init(self, folder=folder, **kw)

    monkeypatch.setattr(calls.Calls, "__init__", checked)
    yield


@pytest.fixture(autouse=True)
def _no_live_text_folder(monkeypatch):
    """The same for text conversations, and her real messages are never read."""
    from alice_speaking import signal_outbound, text_talk

    live = {pathlib.Path("/state/text"), pathlib.Path.home() / ".local/state/alice/text"}
    init = text_talk.TextTalks.__init__

    def checked(self, *, folder, outbound=None, **kw):
        assert pathlib.Path(folder).resolve() not in {p.resolve() for p in live}, "a test on the live text folder"
        init(self, folder=folder, outbound=None if outbound == signal_outbound.DEFAULT_LOG_PATH else outbound, **kw)

    monkeypatch.setattr(text_talk.TextTalks, "__init__", checked)
    yield


@pytest.fixture(autouse=True)
def _no_model_reads_outgoing_messages(monkeypatch):
    """The privacy check of group messages is on by default; no test may ask the
    real model. Everything may go unless a test says otherwise."""
    from alice_speaking.outbound_privacy import judge

    async def go(model, question):
        return '{"verdict":"go","file_asked":true}'

    monkeypatch.setattr(judge, "_ask", go)
    yield


@pytest.fixture(autouse=True)
def _isolate_cue_event_log(tmp_path_factory, monkeypatch):
    """Send vault-lookup events to a tmp file for every test.

    Any test that runs a lookup used to append to the real
    ``~/alice-mind/inner/state/cue-runner-events.jsonl``; most rows in the
    live log were test fixtures.
    """
    from alice_speaking.retrieval import cue_runner

    monkeypatch.setattr(
        cue_runner,
        "_CUE_EVENT_PATH",
        tmp_path_factory.mktemp("cue-events") / "cue-runner-events.jsonl",
    )
    yield


@pytest.fixture(autouse=True)
def _isolate_gh_rate_limit_backoff(tmp_path_factory, monkeypatch):
    """Redirect the shared gh rate-limit backoff file to a per-test tmp path.

    Issue #786 M4. Without this, a test that triggers a real (or
    fake-with-429-shape) ``gh`` error would write to
    ``/state/worker/gh-rate-limit-backoff.json``, poisoning the
    production state for every subsequent test AND for the live
    speaking daemon running on the same host. The rate-limit module
    resolves the env var lazily on each call so the redirect is
    effective throughout the test's lifetime.
    """
    monkeypatch.setenv(
        "ALICE_GH_RATE_LIMIT_BACKOFF_PATH",
        str(tmp_path_factory.mktemp("gh-rate-limit") / "backoff.json"),
    )
    yield


@pytest.fixture(autouse=True)
def _isolate_pi_models_staging(tmp_path_factory, monkeypatch):
    """Redirect kernels.pi.models_staging at tmp paths for every test.

    The PiKernel.run() integration stages
    ``~/alice-mind/config/pi-models.json`` → ``~/.pi/agent/models.json``
    at the start of each run. Without this fixture, any test that
    actually invokes ``PiKernel.run()`` would touch the real user's
    home directory. Tests that need to exercise staging directly
    pass explicit ``source=``/``dest=`` kwargs to the helper, which
    take priority over these env vars.
    """
    isolation_dir = tmp_path_factory.mktemp("pi-models-isolation")
    # Source path that doesn't exist → staging no-ops cleanly.
    monkeypatch.setenv(
        "ALICE_PI_MODELS_JSON", str(isolation_dir / "absent-source.json")
    )
    # Dest under tmp → even if a test writes a source, output is
    # contained.
    monkeypatch.setenv("PI_AGENT_DIR", str(isolation_dir / "pi-agent"))
    # MCP bridge config: absent → PiKernel never probes real servers.
    monkeypatch.setenv(
        "ALICE_PI_MCP_CONFIG", str(isolation_dir / "absent-mcp-servers.json")
    )
    yield


@pytest.fixture(autouse=True)
def _reset_alice_prompts_default_loader():
    """Reset the prompts package-level loader after every test.

    Tests that mutate the singleton (via :func:`prompts.set_default_loader`
    or :func:`alice_thinking.wake._install_prompt_loader`) used to leak
    state into subsequent tests — the ``test_prompts.py`` cases that
    rely on the placeholder personae (``"the operator"``) failed when
    a thinking-wake test ran first and replaced the loader with one
    pointing at a tmp-dir override path.
    """
    import prompts as _prompts

    yield
    _prompts._default_loader = None


@pytest.fixture(autouse=True)
def _a2a_allow_all_content_classifier(monkeypatch):
    """Default A2A transports in tests to an allow-all content classifier.

    Production fails closed when no classifier is wired, which would
    block every inbound in the many tests that construct
    ``A2ATransport`` without one. Only injected when the caller omits
    ``content_classifier``; ``tests/test_a2a_content_filter.py`` passes
    it explicitly (including ``None``) to exercise the real behaviour.
    No live LLM is ever called.
    """
    try:
        from alice_speaking.infra.a2a_content_filter import Verdict
        from alice_speaking.transports.a2a import A2ATransport
    except ImportError:  # minimal builds without a2a-sdk
        yield
        return

    class _AllowAll:
        async def classify(self, text: str) -> Verdict:
            return Verdict("allow", "none", 0.0)

    original = A2ATransport.__init__

    def _init(self, *args, **kwargs):
        kwargs.setdefault("content_classifier", _AllowAll())
        original(self, *args, **kwargs)

    monkeypatch.setattr(A2ATransport, "__init__", _init)
    yield


@pytest.fixture
def cfg(tmp_path: pathlib.Path) -> Config:
    return make_cfg(tmp_path)


def make_cfg(tmp_path: pathlib.Path) -> Config:
    """Minimal Config for tests. All paths live under tmp_path so tests
    can't stomp on real state."""
    mind_dir = tmp_path / "mind"
    state_dir = tmp_path / "state"
    mind_dir.mkdir()
    state_dir.mkdir()
    return Config(
        signal_api="http://127.0.0.1:8080",
        signal_account="+15550000000",
        oauth_token="dummy",
        work_dir=mind_dir,
        mind_dir=mind_dir,
        state_dir=state_dir,
        signal_log_path=state_dir / "signal.log",
        offset_path=state_dir / "offset",
        seen_path=state_dir / "seen",
        turn_log_path=mind_dir / "inner" / "state" / "speaking-turns.jsonl",
        event_log_path=state_dir / "speaking.log",
        principals_path=mind_dir / "config" / "principals.yaml",
        allowed_senders_fallback={
            "+15555550100": "Owner",
            "+15555550101": "Friend",
        },
        speaking=dict(SPEAKING_DEFAULTS),
    )


@pytest.fixture
def address_book() -> AddressBook:
    """Standard two-principal address book matching the legacy
    ALLOWED_SENDERS fixture: Owner on signal+cli, Friend on signal only."""
    return AddressBook(
        [
            PrincipalRecord(
                id="owner",
                display_name="Owner",
                channels=[
                    PrincipalChannel(
                        transport="signal",
                        address="+15555550100",
                        durable=True,
                        preferred=True,
                    ),
                    PrincipalChannel(transport="cli", address="1000", durable=False),
                ],
            ),
            PrincipalRecord(
                id="friend",
                display_name="Friend",
                channels=[
                    PrincipalChannel(
                        transport="signal",
                        address="+15555550101",
                        durable=True,
                        preferred=True,
                    ),
                ],
            ),
        ]
    )


@pytest.fixture(autouse=True)
def _isolate_sm_dispatcher_mind_dirs(tmp_path_factory, monkeypatch):
    """Point the SM dispatcher's live-mind dirs at tmp for every test.

    ``alice_forge.dispatcher.run`` defaults ``notes_dir`` /
    ``triage_surface_dir`` / ``research_dir`` to
    ``/home/alice/alice-mind/...`` and the deferral check reads
    ``gh_state_mirror.GH_STATE_DIR``. Tests that omitted those kwargs
    wrote fixture hints (``sm-needs-study-issue912/913``, "Design task"
    / "design this") into the real inbox on every suite run, and read
    live gh-state notes that changed their outcome. Defaults are now
    resolved at call time, so patching the constants here is enough;
    ``guard_live_mind_write`` is the tripwire if anything slips past.
    """
    from alice_forge import gh_state_mirror
    from alice_forge.dispatcher import constants

    root = tmp_path_factory.mktemp("sm-mind-isolation")
    monkeypatch.setattr(gh_state_mirror, "GH_STATE_DIR", root / "gh-state")
    monkeypatch.setattr(gh_state_mirror, "LOG_FILE", root / "gh-state-mirror.log")
    monkeypatch.setattr(constants, "NEEDS_STUDY_HINT_DIR", root / "notes")
    monkeypatch.setattr(constants, "TRIAGE_SURFACE_DIR", root / "surface")
    monkeypatch.setattr(constants, "RESEARCH_NOTES_DIR", root / "research")
    yield
