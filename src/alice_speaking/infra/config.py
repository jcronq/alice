"""Loads Alice's runtime configuration.

Two sources, by design:
- ``alice.env``: secrets + environment-level wiring (signal account, API endpoint,
  OAuth token, paths). Already exists; shared with the legacy bash bridge.
- ``alice.config.json`` (in alice-mind): behavioral knobs Alice can self-tune.
  Optional in phase 1 — defaults kick in when absent.

A third source is loaded by the daemon directly (not the Config object):
``principals.yaml`` (in alice-mind/config/) — the address book / ACL.
See :mod:`alice_speaking.principals`.
"""

from __future__ import annotations

import json
import os
import pathlib
from dataclasses import dataclass, field
from typing import Any

from ..signal_dispatch import (
    SignalDispatchConfig,
    SignalDispatchConfigError,
    from_mapping as _signal_dispatch_from_mapping,
)
from .a2a_peers import A2APeersConfig, load as _load_a2a_peers
from .a2a_content_filter import (
    CLASSIFIER_ENDPOINT as A2A_CLASSIFIER_ENDPOINT,
    CLASSIFIER_MODEL as A2A_CLASSIFIER_MODEL,
)


DEFAULT_ALICE_ENV = pathlib.Path.home() / ".config" / "alice" / "alice.env"
DEFAULT_MIND_DIR = pathlib.Path.home() / "alice-mind"
DEFAULT_STATE_DIR = pathlib.Path("/state/worker")
# CLI transport socket. Lives in the container's local filesystem (not on
# a bind-mounted volume) — bind mounts from macOS / Rancher Desktop are
# served via virtiofs/9p, which doesn't support AF_UNIX socket files
# (bind() returns EPERM). The socket is ephemeral anyway: the daemon
# unlinks any stale path and rebinds on every restart. Override with
# ALICE_CLI_SOCKET in alice.env or the environment.
DEFAULT_CLI_SOCKET = pathlib.Path("/tmp/alice.sock")

# Fallback speaking-hemisphere config, applied when alice.config.json is absent
# or omits fields. Matches the defaults in HEMISPHERES.md.
SPEAKING_DEFAULTS: dict[str, Any] = {
    "model": "",
    "always_thinking": True,
    "working_context_token_budget": 2000,
    "rate_limit_policy": {
        "retry": True,
        "notify_user_after_seconds": 30,
    },
    "proactive_messages_allowed": True,
    "quiet_hours": {
        "start": "22:00",
        "end": "07:00",
        "timezone": "America/New_York",
    },
    # How many recent turns from speaking-turns.jsonl to inject as the Layer 2
    # bootstrap preamble when Layer 1 (session_id resume) fails or is missing.
    # See design-unified-context-compaction.md.
    "context_bootstrap_turns": 20,
    # Pi-mono resumes its persisted session (``--session <id>``) when the
    # transcript is on disk. When it isn't (cold start, compaction roll,
    # purged / rejected transcript, unwritable session dir) TurnRunner
    # starts a fresh pi session primed with the turn_log tail; this sets
    # how many turns back. Default 10. Hot-reloadable.
    "pi_mono_preamble_turns": 10,
    # When the post-turn context size (= last internal API call's prompt
    # size, read from ``usage.iterations[-1]``) exceeds this value, flag
    # the session for compaction. On the next event, run a summary turn,
    # roll the session, and inject the summary + tail(5) turns as preamble.
    # 750K is well past the published 200K Opus 4.7 limit — Anthropic
    # appears to extend via prompt caching, so we leave generous headroom
    # rather than fire on phantom pressure.
    "context_compaction_threshold": 750_000,
    # Session-close flush protocol (issue #373; design:
    # cortex-memory/research/2026-04-29-session-close-flush-design.md).
    # When a conversational (transport, address) pair has been quiet
    # for this many minutes the idle watcher fires one silent
    # session-close flush turn that writes any open observations to
    # inner/notes/ for Thinking to drain. Hot-reloadable: read on
    # every poll cycle. Default 10 minutes matches the design.
    "session_close_timeout_minutes": 10,
    # Mid-turn stitch acknowledgement emoji. When a Signal follow-up
    # arrives while Alice is mid-turn for that same channel, the producer
    # diverts it into the active turn's context inbox instead of starting
    # a new turn. Without a visible ack, the sender has no signal that
    # the follow-up was caught until Alice's reply lands (which can be a
    # minute or more away). The transport fires this emoji as a reaction
    # on the inbound message at stitch time (⏳ = queued); once the turn
    # actually reads it (steer drained, or it starts the next turn) the
    # reaction is replaced with 👀. Set to "" to disable the ⏳.
    # Fire-and-forget — never blocks the stitch.
    "inbound_stitch_ack_emoji": "\u23f3",
    # How far out somebody stands (``core/note_rings.yaml``), by principal id: a note is shown only if the ring of
    # everybody who reads the answer reaches the note's. Not listed: the owner and the ``private_principals``
    # below are ``parents``. Being listed here opens the notes to nobody: that is ``private_principals``.
    "people_rings": {},
    # Cue runner — pre-turn FTS retrieval against cortex-index.db.
    # See alice_speaking.retrieval.cue_runner. Default to disabled
    # so a fresh deploy doesn't query the DB until Jason flips this
    # in alice.config.json. Phase 2 reranker is gated separately.
    "cue_runner": {
        "enabled": False,
        # Advisory safety gate: the cue runner should NOT be enabled
        # without observability=True. Before flipping enabled=True,
        # confirm cue-runner-events.jsonl is being written (48h burn-in
        # per cortex-memory/research/2026-07-21-cue-runner-observability-design.md).
        # This key is currently informational — build_cue_context() reads
        # it to gate the JSONL write, but does NOT hard-refuse to run
        # when enabled=True + observability=False. Enforced structural
        # check is a follow-up.
        "observability": True,
        # Principal ids (principals.yaml) whose direct messages may bring
        # private notes into the prompt. An agent acting for one of them
        # counts too. The status site's own Chat tab needs no entry; group
        # chats and everyone else never get a lookup. See
        # retrieval.cue_query.
        "private_principals": [],
        # Empty string defaults to ~/alice-mind/inner/state/cortex-index.db
        # at call time. Override here if the indexer DB lives elsewhere.
        "db_path": "",
        # Top-N cut. Calibrated to 3 on 2026-05-06 (eval at
        # cortex-memory/research/2026-05-06-cue-runner-eval.md §10): top-3
        # raised precision from 0.30 to 0.39 and F1 from 0.363 to 0.376
        # vs top-5, with 40% fewer noise tokens injected per turn.
        "top_n": 3,
        # Leave out notes that match more weakly than this (BM25; tuned on a
        # vault of ~7,500 notes, a small vault needs a lower value). Rises
        # for messages of more than 8 searchable words.
        "min_score": 14.0,
        # Consecutive lines of the best passage shown per note.
        "per_note_line_cap": 3,
        "packet_token_ceiling": 1000,
        "timeout_ms": 500,
        # Optional LLM reranker. Default off — ranking is full-text search
        # only. The model name is intentionally a
        # config field so the swap to qwen3-4b via LiteLLM is a config
        # change. v1 honours this via the Anthropic SDK; see
        # alice_speaking.retrieval.cue_runner._call_reranker for the
        # swap path.
        "reranker": {
            "enabled": False,
            "model": "",
            # Default to the in-container LiteLLM proxy when present so
            # flipping `enabled: True` works without an explicit endpoint
            # override. Empty string preserves the legacy default for
            # dev/test where the proxy isn't running.
            "litellm_endpoint": os.environ.get("LITELLM_BASE_URL", ""),
            "timeout_ms": 1500,
        },
    },
    # Signal voice calls. ``allow``: principal ids (principals.yaml) of the
    # people who may call her and whom she may call; everyone else is turned
    # away. She doesn't call during the quiet hours here unless it is urgent.
    # Needs the web console and a program built from source, see
    # docs/components/signal_calls.md and alice_speaking.calls.
    "calls": {
        "enabled": False,
        "allow": [],
        # After a call she writes them what was decided and what is open.
        "minutes": True,
        # Behind the quick one she has a session of her own for each conversation, from the moment
        # the line opens. Off until it has been tried. See docs/components/talk_session.md.
        "own_session": False,
        # Ids of those whose calls are private until they say that somebody is there.
        "private": [],
        # Books, music and sounds in a conversation (docs/components/conversation_audio.md): for whom, and
        # the folders on the console's machine they may come from. Nothing outside them can be played.
        "audio": {"for": [], "books": [], "music": [], "sounds": []},
        # She says so shortly before, then hangs up.
        "max_minutes": 60,
        "quiet_hours": {
            "start": "23:00",
            "end": "08:00",
            "timezone": "America/New_York",
        },
    },
    # Text conversations for programs on this machine, quick answers included. Off
    # until there is a socket (in a folder of its own, best under /run/user/<uid>)
    # and somebody listed by principal id. ``numbers``: the names an app may send,
    # and the change that wakes her. See docs/components/text_talk.md.
    "text_talk": {
        "socket": "",
        "allow": [],
        "quick": True,
        "numbers": {},
    },
    # Finished jobs and thoughts of hers get a copy of her session, so that nobody waits for
    # her meanwhile. Off until it has been tried. Counts from the next one on, also switched
    # back. See docs/components/session_fork.md and alice_speaking.session_fork.
    "session_fork": False,
    # Everybody but the owner and the ``private_principals`` above. ``lock``: in a turn for
    # one of them she only talks: reply, react, look something up on the web, look at files
    # they sent. Off: nothing is refused, and the event log gets who and which tool. Read
    # when the daemon starts. ``allow``: person id -> what else, of ``send.request`` (pass a
    # request on to the owner), ``notes.add``, ``library.look``, ``library.add`` (films and
    # series) and ``books.ask``. See alice_speaking.other_people.
    "other_people": {"lock": False, "allow": {}},
    # Where films, series and books for them come from. Empty: she has no tools for it. Only
    # with the lock above. Read when the daemon starts. See docs/components/media_wishes.md.
    "media": {},
    # A small model reads what others will read before it goes out, and stops
    # it if it gives something private away. Each ``on``, ``watch`` (send it,
    # but tell the owner what would have been stopped) or ``off``: ``groups``;
    # ``direct``: everybody but the owner and the ``private_principals`` above;
    # ``household``: those, unless it answers their own message; ``partners``:
    # other households' Alices (alice_speaking.links), ``on`` if it isn't set. Hot-reloadable.
    # See alice_speaking.outbound_privacy.
    "privacy_check": {
        "groups": "on",
        "direct": "off",
        "household": "off",
        # Empty: the one that did best, see docs/components/outbound_privacy.md.
        "model": "",
        "timeout_seconds": 5,
    },
    # Soul pages: short texts in the mind (``soul/``) about who Alice is and
    # how she is with whoever she is talking to, which she keeps up herself.
    # Hot-reloadable. New minds switch it on in their alice.config.json; off
    # here, so that an update doesn't change how somebody's Alice behaves.
    # See alice_speaking.soul.
    "soul_pages": False,
    # Pages: documents the owner and Alice write together in the app. ``false``
    # takes them out of it, and she isn't told of them. Hot-reloadable.
    # See core.pages and docs/components/pages.md.
    "pages": True,
    # Self-merge policy (issue #784). Gate the auto-merge path on a
    # /code-review run so the pipeline catches diffs that pass CI but
    # still carry dead code / off-by-ones / subtle regressions.
    # ``require_agent_review: False`` disables the gate entirely
    # (pre-#784 behaviour). ``review_effort`` is the agent's effort
    # level; ``auto_apply_findings`` applies fixes via
    # ``/code-review --fix`` when findings are low-risk; a timeout
    # greater than ``review_timeout_seconds`` logs + proceeds with
    # merge to avoid blocking the pipeline on a stuck agent. See
    # alice_forge.self_merge for the policy module.
    "self_merge": {
        "require_agent_review": True,
        "review_effort": "low",
        "auto_apply_findings": True,
        "review_timeout_seconds": 300,
    },
}


@dataclass
class Config:
    # From alice.env
    signal_api: str
    # Empty string when Signal is disabled (no SIGNAL_ACCOUNT in alice.env).
    # The daemon skips SignalClient/SignalTransport construction in that case
    # and the CLI / Discord transports run on their own.
    signal_account: str
    # Empty string when no token is in alice.env or the env. The Claude
    # Code SDK falls back to ~/.claude/.credentials.json (the entrypoint
    # symlinks it from the host), so this isn't strictly required.
    oauth_token: str
    work_dir: pathlib.Path

    # Paths (derived, overridable)
    mind_dir: pathlib.Path
    state_dir: pathlib.Path
    signal_log_path: pathlib.Path
    offset_path: pathlib.Path
    seen_path: pathlib.Path
    turn_log_path: pathlib.Path
    event_log_path: pathlib.Path

    # Address book / ACL — path to principals.yaml plus the parsed
    # ALLOWED_SENDERS env var, kept around as the synth-fallback input
    # when the YAML doesn't exist yet. Once a deploy authors
    # principals.yaml, ``allowed_senders_fallback`` becomes irrelevant.
    principals_path: pathlib.Path = field(
        default_factory=lambda: DEFAULT_MIND_DIR / "config" / "principals.yaml"
    )
    allowed_senders_fallback: dict[str, str] = field(default_factory=dict)

    # CLI transport
    cli_enabled: bool = True
    cli_socket_path: pathlib.Path = field(default_factory=lambda: DEFAULT_CLI_SOCKET)

    # Discord transport — optional. When ``discord_bot_token`` is empty
    # the daemon skips construction; existing deploys without Discord
    # configured keep working.
    discord_bot_token: str = ""

    # Gmail transport — optional. Uses an app password for both IMAP and
    # SMTP. Empty address or password disables the transport.
    gmail_address: str = ""
    gmail_app_password: str = ""
    gmail_imap_host: str = "imap.gmail.com"
    gmail_imap_port: int = 993
    gmail_smtp_host: str = "smtp.gmail.com"
    gmail_smtp_port: int = 465
    gmail_mailbox: str = "INBOX"
    gmail_poll_seconds: float = 30.0

    # API-key auth mode. When ``anthropic_base_url`` or ``anthropic_api_key``
    # is set, core.auth picks "api" mode and routes the CLI through
    # this endpoint instead of the default Claude subscription flow. Used
    # for LiteLLM proxies (or direct Anthropic API).
    anthropic_base_url: str = ""
    anthropic_api_key: str = ""
    anthropic_auth_token: str = ""

    # Viewer-chat transport — optional. Local HTTP loopback ingress
    # that the viewer's chat panel POSTs to (and subscribes to via SSE).
    # Defaults are on so a fresh deploy picks up the viewer chat
    # automatically; flip ``viewer_chat_enabled`` off to revert.
    viewer_chat_enabled: bool = True
    viewer_chat_host: str = "127.0.0.1"
    viewer_chat_port: int = 8181
    viewer_chat_principal: str = "jason"
    viewer_chat_principal_display_name: str = "Jason"

    # WebSocket gateway transport — optional. Token-authenticated TCP
    # WebSocket listener that fronts a CLI-style session protocol so
    # off-host clients (iOS app, browser tools, custom desktops) can
    # talk to Alice without ``docker exec``. Defaults are "disabled
    # unless an operator opts in by setting the bearer token env var" —
    # binding without auth is refused. See alice_speaking.transports.ws.
    ws_gateway_enabled: bool = False
    ws_gateway_host: str = "0.0.0.0"
    ws_gateway_port: int = 8765
    ws_gateway_token_env: str = "ALICE_WS_GATEWAY_TOKEN"
    ws_gateway_path: str = "/cli"

    # CozyHem event subscriber — optional. The speaking-side subscriber
    # opens a long-lived SSE connection to this URL and turns each frame
    # into a typed :class:`CozyHemEvent` for the dispatcher. Off unless
    # the env var ``COZYHEM_EVENTS_URL`` names a server.
    cozyhem_events_url: str = ""

    # A2A transport — optional. When ``a2a_enabled`` is False the daemon
    # skips construction. A2A lets external (Google A2A protocol)
    # agents submit tasks to Alice over HTTP/JSON-RPC; the worker
    # exposes a port that compose maps to the host.
    a2a_enabled: bool = False
    # Opt-in: treat Signal "Note to Self" messages (sync'd sentMessage whose
    # destination is our own account) as inbound. Needed when Alice is a
    # linked device on the owner's own number. See signal_rpc loop guards.
    signal_note_to_self: bool = False
    # Build SignalTransport for outbound only and skip the
    # receive-loop task. Used on tenants that share a Signal
    # account with a gateway peer (the gateway polls receive;
    # this tenant just sends through the same signal-cli RPC).
    signal_outbound_only: bool = False
    a2a_port: int = 7878
    # Where partners dial in (:mod:`alice_speaking.links`), while the owner has that on:
    # ``ALICE_LINK_PORT``, else the A2A port, which the container publishes anyway and
    # which is free while A2A is off. None: A2A has it.
    link_port: int | None = 7878
    a2a_host: str = "0.0.0.0"
    # Single shared principal for all A2A traffic in v1. Operator points
    # an upstream proxy (oauth2-proxy / Caddy / etc.) at the worker port
    # and fronts it with whatever auth their org uses; per-caller
    # principal lookup is a follow-up.
    a2a_principal: str = "a2a"
    # URL advertised on the agent card at /.well-known/agent-card.json.
    # Empty defaults to ``http://<a2a_host>:<a2a_port>/`` — fine for
    # local dev. Set to the public URL when fronted by a reverse proxy.
    a2a_external_url: str = ""
    # Symmetric A2A peering — path to ``a2a-peers.yaml`` + parsed
    # result. When no file + no ``ALICE_A2A_IDENTITY_TOKEN`` the
    # daemon runs the Phase-1 inbound-only shape (catch-all principal,
    # no outbound auth). See :mod:`alice_speaking.infra.a2a_peers`.
    a2a_peers_path: pathlib.Path = field(
        default_factory=lambda: DEFAULT_MIND_DIR / "config" / "a2a-peers.yaml"
    )
    a2a_peers: A2APeersConfig = field(default_factory=A2APeersConfig)
    # Inbound A2A content filter — LOCAL model only (hosted providers'
    # terms forbid NSFW/illegal classification). Empty model → no
    # classifier → filtered peers fail closed. See
    # :mod:`alice_speaking.infra.a2a_content_filter`.
    a2a_content_filter_model: str = A2A_CLASSIFIER_MODEL
    a2a_content_filter_endpoint: str = A2A_CLASSIFIER_ENDPOINT

    # Behavior (from alice.config.json, falls back to SPEAKING_DEFAULTS)
    speaking: dict[str, Any] = field(default_factory=lambda: dict(SPEAKING_DEFAULTS))

    # Signal sender-based dispatch — forward specific inbound Signal
    # senders to a peer Alice over A2A JSON-RPC instead of handling
    # them locally. Parsed from the top-level ``signal.dispatch`` block
    # in ``alice.config.json``. Default = no forwards (feature off,
    # preserves existing behaviour). Hot-reloaded via the same path as
    # the speaking dict — on reload the daemon rebuilds Config and
    # every ``_produce`` iteration re-reads ``ctx.cfg.signal_dispatch``.
    # See :mod:`alice_speaking.signal_dispatch`.
    signal_dispatch: SignalDispatchConfig = field(
        default_factory=SignalDispatchConfig
    )
    # Signal group-chat allowlist — group ids from ``signal.groups`` in
    # ``alice.config.json``. Messages from any other group are dropped.
    # Empty (default) = group chat off. See :mod:`alice_speaking.signal_group`.
    signal_groups: tuple[str, ...] = ()


def _load_env_file(path: pathlib.Path) -> dict[str, str]:
    if not path.is_file():
        raise FileNotFoundError(f"alice.env not found at {path}")
    result: dict[str, str] = {}
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        result[key.strip()] = value.strip().strip('"').strip("'")
    return result


def _deep_merge(defaults: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge ``user`` into ``defaults``. Where both sides
    have a dict at the same key, recurse; otherwise ``user`` wins.

    Prevents partial user config (e.g.
    ``{"cue_runner": {"enabled": true}}``) from wiping the rest of the
    defaults' sub-dict. Never mutates either input — always returns a
    fresh dict — so subsequent loads in the same process aren't
    contaminated by an earlier load's user overrides.
    """
    merged = dict(defaults)
    for key, value in user.items():
        base = merged.get(key)
        if isinstance(value, dict) and isinstance(base, dict):
            merged[key] = _deep_merge(base, value)
        else:
            merged[key] = value
    return merged


def _parse_allowed_senders(raw: str) -> dict[str, str]:
    """Parse the legacy ``ALLOWED_SENDERS`` env var into a ``{number: name}``
    mapping. Used as the synth-fallback input for the address book when
    ``principals.yaml`` is absent.

    Format: ``"+15555550100:Owner,+15555550101:Friend"``.
    """
    senders: dict[str, str] = {}
    for pair in raw.split(","):
        pair = pair.strip()
        if not pair or ":" not in pair:
            continue
        number, _, name = pair.partition(":")
        number = number.strip()
        name = name.strip()
        if number and name:
            senders[number] = name
    return senders


def load() -> Config:
    env_path = pathlib.Path(os.environ.get("ALICE_CONFIG", DEFAULT_ALICE_ENV))
    env = _load_env_file(env_path)

    # alice.env holds secrets + long-lived identity; compose injects
    # container-level wiring (SIGNAL_API, STATE_DIR, SIGNAL_LOG_FILE) as
    # environment vars. Prefer the env file for secrets, env vars for wiring.
    def from_any(key: str, default: str | None = None) -> str | None:
        return env.get(key) or os.environ.get(key) or default

    signal_api = from_any("SIGNAL_API", "http://127.0.0.1:8080") or ""
    # Signal is opt-in. When SIGNAL_ACCOUNT is unset, the daemon skips the
    # transport entirely; CLI + Discord still work standalone.
    signal_account = from_any("SIGNAL_ACCOUNT", "") or ""
    # Claude OAuth token: prefer alice.env, fall back to the symlinked
    # ~/.claude/.credentials.json that the entrypoint maintains. Empty
    # here means "let the SDK find it on disk."
    oauth_token = from_any("CLAUDE_CODE_OAUTH_TOKEN", "") or ""
    # API-key mode (LiteLLM or direct Anthropic API). All three optional;
    # presence of base_url or api_key flips core.auth into "api" mode.
    anthropic_base_url = from_any("ANTHROPIC_BASE_URL", "") or ""
    anthropic_api_key = from_any("ANTHROPIC_API_KEY", "") or ""
    anthropic_auth_token = from_any("ANTHROPIC_AUTH_TOKEN", "") or ""
    allowed = _parse_allowed_senders(from_any("ALLOWED_SENDERS", "") or "")
    work_dir = pathlib.Path(
        from_any("WORK_DIR", str(DEFAULT_MIND_DIR)) or str(DEFAULT_MIND_DIR)
    )

    mind_dir = pathlib.Path(from_any("ALICE_MIND_DIR", str(work_dir)) or str(work_dir))
    state_dir = pathlib.Path(
        from_any("STATE_DIR", str(DEFAULT_STATE_DIR)) or str(DEFAULT_STATE_DIR)
    )
    signal_log = pathlib.Path(
        from_any("SIGNAL_LOG_FILE")
        or str(state_dir.parent / "daemon" / "signal-daemon.log")
    )

    speaking = dict(SPEAKING_DEFAULTS)
    signal_dispatch = SignalDispatchConfig()
    signal_groups: tuple[str, ...] = ()
    config_json = mind_dir / "config" / "alice.config.json"
    if config_json.is_file():
        try:
            parsed = json.loads(config_json.read_text())
            # Deep-merge so a user's partial sub-dict (e.g.
            # ``{"cue_runner": {"enabled": true}}``) doesn't wipe the
            # rest of the defaults' cue_runner keys. Recurses through
            # nested sub-dicts too (cue_runner.reranker,
            # quiet_hours, rate_limit_policy).
            speaking = _deep_merge(speaking, parsed.get("speaking") or {})
        except json.JSONDecodeError as exc:
            raise ValueError(f"{config_json} is not valid JSON: {exc}") from exc
        # Signal sender-based dispatch. Lives under ``signal.dispatch``
        # — a top-level key alongside ``speaking`` rather than nested
        # inside it because signal is a transport concern, not a
        # kernel-behaviour knob. Missing block → empty forwards (feature
        # off). See :mod:`alice_speaking.signal_dispatch`.
        signal_block = parsed.get("signal") if isinstance(parsed, dict) else None
        if isinstance(signal_block, dict):
            dispatch_block = signal_block.get("dispatch")
            if dispatch_block is not None and not isinstance(dispatch_block, dict):
                raise ValueError(
                    f"{config_json}: 'signal.dispatch' must be a mapping "
                    f"(got {type(dispatch_block).__name__})"
                )
            try:
                signal_dispatch = _signal_dispatch_from_mapping(dispatch_block)
            except SignalDispatchConfigError as exc:
                raise ValueError(f"{config_json}: {exc}") from exc
            from ..signal_group import normalize_group_ids

            signal_groups = normalize_group_ids(signal_block.get("groups"))

    cli_enabled_raw = (from_any("ALICE_CLI_ENABLED", "1") or "1").strip().lower()
    cli_enabled = cli_enabled_raw not in {"0", "false", "no", "off", ""}
    cli_socket_path = pathlib.Path(
        from_any("ALICE_CLI_SOCKET", str(DEFAULT_CLI_SOCKET)) or str(DEFAULT_CLI_SOCKET)
    )

    principals_path = pathlib.Path(
        from_any("ALICE_PRINCIPALS_FILE", str(mind_dir / "config" / "principals.yaml"))
        or str(mind_dir / "config" / "principals.yaml")
    )

    discord_bot_token = (from_any("DISCORD_BOT_TOKEN", "") or "").strip()
    gmail_address = (from_any("GMAIL_ADDRESS", "") or "").strip().lower()
    gmail_app_password = (from_any("GMAIL_APP_PASSWORD", "") or "").replace(
        " ", ""
    ).strip()
    gmail_imap_host = (
        from_any("GMAIL_IMAP_HOST", "imap.gmail.com") or "imap.gmail.com"
    ).strip()
    gmail_smtp_host = (
        from_any("GMAIL_SMTP_HOST", "smtp.gmail.com") or "smtp.gmail.com"
    ).strip()
    gmail_mailbox = (from_any("GMAIL_MAILBOX", "INBOX") or "INBOX").strip()
    try:
        gmail_imap_port = int(from_any("GMAIL_IMAP_PORT", "993") or "993")
    except ValueError:
        gmail_imap_port = 993
    try:
        gmail_smtp_port = int(from_any("GMAIL_SMTP_PORT", "465") or "465")
    except ValueError:
        gmail_smtp_port = 465
    try:
        gmail_poll_seconds = float(
            from_any("GMAIL_POLL_SECONDS", "30") or "30"
        )
    except ValueError:
        gmail_poll_seconds = 30.0

    viewer_chat_enabled_raw = (
        from_any("ALICE_VIEWER_CHAT_ENABLED", "1") or "1"
    ).strip().lower()
    viewer_chat_enabled = viewer_chat_enabled_raw not in {"0", "false", "no", "off", ""}
    viewer_chat_host = (
        from_any("ALICE_VIEWER_CHAT_HOST", "127.0.0.1") or "127.0.0.1"
    ).strip()
    try:
        viewer_chat_port = int(
            from_any("ALICE_VIEWER_CHAT_PORT", "8181") or "8181"
        )
    except ValueError:
        viewer_chat_port = 8181
    viewer_chat_principal = (
        from_any("ALICE_VIEWER_CHAT_PRINCIPAL", "jason") or "jason"
    ).strip()
    viewer_chat_principal_display_name = (
        from_any("ALICE_VIEWER_CHAT_PRINCIPAL_DISPLAY_NAME", "Jason") or "Jason"
    ).strip()

    cozyhem_events_url = (from_any("COZYHEM_EVENTS_URL", "") or "").strip()

    # WebSocket gateway: opt-in via the token env var. Operator points
    # the env var name they want via ``ALICE_WS_GATEWAY_TOKEN_ENV`` (rare
    # — the default name is the documented one). The transport itself
    # reads the actual secret out of ``os.environ`` at start time so
    # rotation works without touching this config object.
    ws_gateway_token_env = (
        from_any("ALICE_WS_GATEWAY_TOKEN_ENV", "ALICE_WS_GATEWAY_TOKEN")
        or "ALICE_WS_GATEWAY_TOKEN"
    ).strip()
    # Gateway is enabled iff the configured env var is set + non-empty.
    # Operator turns it on by exporting ``ALICE_WS_GATEWAY_TOKEN=<secret>``
    # — no second toggle to forget. ``ALICE_WS_GATEWAY_ENABLED`` is
    # supported as an explicit kill-switch (set to ``0`` to force off
    # even when the token is exported).
    ws_token_value = (
        os.environ.get(ws_gateway_token_env) or env.get(ws_gateway_token_env, "")
    ).strip()
    ws_gateway_kill_raw = (
        from_any("ALICE_WS_GATEWAY_ENABLED", "1") or "1"
    ).strip().lower()
    ws_gateway_kill = ws_gateway_kill_raw in {"0", "false", "no", "off"}
    ws_gateway_enabled = bool(ws_token_value) and not ws_gateway_kill
    ws_gateway_host = (
        from_any("ALICE_WS_GATEWAY_HOST", "0.0.0.0") or "0.0.0.0"
    ).strip()
    try:
        ws_gateway_port = int(from_any("ALICE_WS_GATEWAY_PORT", "8765") or "8765")
    except ValueError:
        ws_gateway_port = 8765
    ws_gateway_path = (from_any("ALICE_WS_GATEWAY_PATH", "/cli") or "/cli").strip()
    if not ws_gateway_path.startswith("/"):
        ws_gateway_path = "/" + ws_gateway_path

    a2a_enabled_raw = (from_any("ALICE_A2A_ENABLED", "0") or "0").strip().lower()
    a2a_enabled = a2a_enabled_raw in {"1", "true", "yes", "on"}
    signal_note_to_self = (
        (from_any("SIGNAL_NOTE_TO_SELF", "0") or "0").strip().lower()
        in {"1", "true", "yes", "on"}
    )
    signal_outbound_only = (
        (from_any("SIGNAL_OUTBOUND_ONLY", "0") or "0").strip().lower()
        in {"1", "true", "yes", "on"}
    )
    try:
        a2a_port = int(from_any("ALICE_A2A_PORT", "7878") or "7878")
    except ValueError:
        a2a_port = 7878
    link_port = a2a_port if not a2a_enabled else None
    if (raw := (from_any("ALICE_LINK_PORT", "") or "").strip()).isdigit() and 0 < int(raw) < 65536:
        link_port = int(raw)
    a2a_host = (from_any("ALICE_A2A_HOST", "0.0.0.0") or "0.0.0.0").strip()
    a2a_principal = (from_any("ALICE_A2A_PRINCIPAL", "a2a") or "a2a").strip()
    a2a_external_url = (from_any("ALICE_A2A_EXTERNAL_URL", "") or "").strip()

    a2a_peers_path = pathlib.Path(
        from_any("ALICE_A2A_PEERS_FILE", str(mind_dir / "config" / "a2a-peers.yaml"))
        or str(mind_dir / "config" / "a2a-peers.yaml")
    )
    # Let the loader's ValueError propagate — the module docstring
    # promises "startup fails loudly" on malformed YAML, and silently
    # falling back to empty peers meant a token-env typo would boot
    # the daemon with every inbound request mapped to the catch-all
    # principal. If this blocks a deploy, fix the YAML / env var; the
    # exception message names the file + the offending field.
    # Resolve peer token env vars against alice.env as well as the
    # process environment (non-blank alice.env values win, same as
    # ``from_any``). Without the file half, a token added to alice.env
    # only took effect after a container recreate; now a speaking
    # hot-reload is enough.
    a2a_peers = _load_a2a_peers(
        a2a_peers_path,
        env={**os.environ, **{k: v for k, v in env.items() if v}},
    )

    a2a_content_filter_model = (
        from_any("ALICE_A2A_CONTENT_FILTER_MODEL", A2A_CLASSIFIER_MODEL) or ""
    ).strip()
    a2a_content_filter_endpoint = (
        from_any("ALICE_A2A_CONTENT_FILTER_ENDPOINT", A2A_CLASSIFIER_ENDPOINT)
        or A2A_CLASSIFIER_ENDPOINT
    ).strip()

    return Config(
        signal_api=signal_api,
        signal_account=signal_account,
        oauth_token=oauth_token,
        anthropic_base_url=anthropic_base_url,
        anthropic_api_key=anthropic_api_key,
        anthropic_auth_token=anthropic_auth_token,
        work_dir=work_dir,
        mind_dir=mind_dir,
        state_dir=state_dir,
        signal_log_path=signal_log,
        offset_path=state_dir / "offset",
        seen_path=state_dir / "seen-timestamps",
        turn_log_path=mind_dir / "inner" / "state" / "speaking-turns.jsonl",
        event_log_path=pathlib.Path(
            from_any("SPEAKING_EVENT_LOG") or str(state_dir / "speaking.log")
        ),
        principals_path=principals_path,
        allowed_senders_fallback=allowed,
        speaking=speaking,
        signal_dispatch=signal_dispatch,
        signal_groups=signal_groups,
        cli_enabled=cli_enabled,
        cli_socket_path=cli_socket_path,
        discord_bot_token=discord_bot_token,
        gmail_address=gmail_address,
        gmail_app_password=gmail_app_password,
        gmail_imap_host=gmail_imap_host,
        gmail_imap_port=gmail_imap_port,
        gmail_smtp_host=gmail_smtp_host,
        gmail_smtp_port=gmail_smtp_port,
        gmail_mailbox=gmail_mailbox,
        gmail_poll_seconds=gmail_poll_seconds,
        viewer_chat_enabled=viewer_chat_enabled,
        viewer_chat_host=viewer_chat_host,
        viewer_chat_port=viewer_chat_port,
        viewer_chat_principal=viewer_chat_principal,
        viewer_chat_principal_display_name=viewer_chat_principal_display_name,
        a2a_enabled=a2a_enabled,
        signal_note_to_self=signal_note_to_self,
        signal_outbound_only=signal_outbound_only,
        a2a_port=a2a_port,
        link_port=link_port,
        a2a_host=a2a_host,
        a2a_principal=a2a_principal,
        a2a_external_url=a2a_external_url,
        a2a_peers_path=a2a_peers_path,
        a2a_peers=a2a_peers,
        a2a_content_filter_model=a2a_content_filter_model,
        a2a_content_filter_endpoint=a2a_content_filter_endpoint,
        cozyhem_events_url=cozyhem_events_url,
        ws_gateway_enabled=ws_gateway_enabled,
        ws_gateway_host=ws_gateway_host,
        ws_gateway_port=ws_gateway_port,
        ws_gateway_token_env=ws_gateway_token_env,
        ws_gateway_path=ws_gateway_path,
    )
