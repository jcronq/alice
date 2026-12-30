"""``inner/state/activity.json``: what Alice is doing right now.

Feeds the live status line at the top of the chat (alice-console, CozyHem,
status-site). The daemon keeps the state in memory and writes one small
JSON file; ``web_components/alice_chat/activity_view.py`` turns it into what
one viewer may see. Everything is derived in code from the kind of turn, the
running tool and the worker descriptions; no model call is involved.

.. code-block:: json

    {"version": 1, "state": "working", "pid": 123,
     "turn": {"base": "Answering you on Signal",
              "step": "Checking the power readings",
              "step_ended_at": null, "since": 1766300000.0},
     "idle_since": null,
     "jobs": [{"text": "Fixing the MUD take button", "since": 1766299000.0}]}

The file's mtime is the heartbeat: :meth:`ActivityTracker.beat` runs on the
daemon's event loop every few seconds, so a dead or wedged daemon goes stale.

**Privacy.** The text in this file is already safe for the owner's own view;
private things never reach the disk:

* :class:`Origin` says whether a turn is the owner's own (``detail``). Only
  those contribute tool or job descriptions. Everyone else's turns, group
  chats, fireside / table talks and other agents all read
  :data:`OTHER_BASE`, with no steps.
* Descriptions of the owner's turns still have to pass :class:`TextFilter`,
  an allow-list: plain words only, starting with a known verb or project,
  no names, no sensitive topics, nothing that looks like a path, id, command
  or quoted message. Anything else becomes a fixed phrase.

**Never in the way.** Callers only touch memory; a short-lived thread does the
file write. Every public method swallows and logs its own errors.
"""

from __future__ import annotations

import functools
import json
import logging
import os
import pathlib
import re
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Optional

from ..retrieval.cue_query import is_shared_mode

log = logging.getLogger(__name__)

__all__ = [
    "ActivityTracker",
    "OTHER",
    "OTHER_BASE",
    "Origin",
    "TextFilter",
    "job_origin",
    "origin_for",
    "surface_origin",
]

VERSION = 1
FILE_NAME = "activity.json"

STATE_WORKING = "working"
STATE_IDLE = "idle"
STATE_STOPPED = "stopped"

MAX_TEXT = 90
#: Longest description considered at all; more is prose, not a label.
_MAX_RAW = 200
#: Two writes are at least this far apart (bursts of tool calls coalesce).
MIN_WRITE_GAP_S = 0.25
MAX_JOBS = 30

OTHER_BASE = "In another conversation"
PRIVATE_JOB = "A background job"


# ---------------------------------------------------------------------------
# Where a turn came from


@dataclass(frozen=True)
class Origin:
    """``base``: the line for the turn itself. ``detail``: the turn is the
    owner's own, so its (filtered) tool / job descriptions may show.
    ``steps``: fixed per-tool phrases may show (never for other people)."""

    base: str
    detail: bool = False
    steps: bool = False


OTHER = Origin(OTHER_BASE)

_OWNER_BASES = {
    "signal": "Answering you on Signal",
    "cli": "Answering you in the chat",
    "ws": "Answering you in the chat",
    "viewer-chat": "Answering you in the chat",
    "modern-mud": "Answering you in the MUD",
}
#: Transports whose display name comes from Alice's own config, never from
#: the sender (a Discord nickname or an email "From" could say anything).
_CONFIGURED_NAME_KINDS = frozenset({"cli", "ws", "viewer-chat", "modern-mud"})


def owner_name(ctx: Any) -> str:
    user = getattr(getattr(ctx, "_personae", None), "user", None)
    return str(getattr(user, "name", "") or "").strip()


def _owner_record(ctx: Any) -> tuple[str, Any]:
    name = owner_name(ctx)
    return name, (ctx.address_book.lookup_by_id(name) if name else None)


def _is_owner(ctx: Any, kind: str) -> bool:
    name, record = _owner_record(ctx)
    if not name:
        return False
    if kind == "signal":
        channel = ctx._current_reply_channel
        if channel is None or getattr(ctx, "_current_group_acl", None) is not None:
            return False
        sender = ctx.address_book.lookup_by_native("signal", channel.address)
        return sender is not None and record is not None and sender.id == record.id
    if kind in _CONFIGURED_NAME_KINDS:
        shown = str(ctx._current_principal_display_name or "").strip().lower()
        return bool(shown) and shown in {
            name.lower(),
            str(getattr(record, "display_name", "") or name).lower(),
        }
    return False


def origin_for(
    ctx: Any, *, silent: bool = False, voice_mode: Optional[str] = None, prompt: str = ""
) -> Origin:
    """Origin of the turn the daemon is about to run, from its per-turn
    state. Unknown always means :data:`OTHER`."""
    try:
        kind = str(ctx._current_turn_kind or "")
        if kind == "idle_flush":
            return Origin("Tidying up notes")
        if silent:
            return Origin("Tidying up memory")
        if kind == "emergency":
            return Origin("Handling an urgent alert")
        if is_shared_mode(voice_mode):
            return OTHER
        if _is_owner(ctx, kind):
            if voice_mode or "(Speaker" in prompt:
                return _MAYBE_OWNER_VOICE  # the console's speaker-ID note
            base = _OWNER_BASES.get(kind)
            if base:
                return Origin(base, detail=True, steps=True)
    except Exception:  # noqa: BLE001 — status must never break a turn
        log.debug("activity origin failed", exc_info=True)
    return OTHER


#: On the owner's own screen, but the voice isn't certainly theirs.
_MAYBE_OWNER_VOICE = Origin("Answering a voice message")

_FM_FIELD = r"^{}:[ \t]*(\S+)[ \t]*$"
_COZYHEM_MESSAGE = re.compile(r"^\s*\[via CozyHem", re.M)


def _front(front: str, field: str) -> str:
    m = re.search(_FM_FIELD.format(field), front, re.M)
    return m.group(1).strip("\"'").lower() if m else ""


def surface_origin(
    body: str, *, is_chat: bool, thread: Optional[str], owner: str = "jason"
) -> Origin:
    """Origin of a surface turn.

    ``thread``: another principal's own console thread. Fireside and table
    talks have other people talking; a voice that isn't clearly the
    owner's may be anyone in the room."""
    try:
        if not is_chat:
            return Origin("Working through an internal note", steps=True)
        if thread:
            return OTHER
        front = body.split("\n---", 1)[0]
        if is_shared_mode(_front(front, "voice_mode")):
            return OTHER
        # CozyHem has no verified sender: anyone at home can type there.
        message = body.partition("new message:")[2].partition("\nAttachments")[0]
        if _COZYHEM_MESSAGE.search(message):
            return Origin("Answering a message from CozyHem")
        if _front(front, "input") == "voice":
            speaker = _front(front, "speaker")
            if speaker == owner:
                return Origin("Talking with you", detail=True, steps=True)
            if speaker in ("", "short", "unknown", f"probably:{owner}"):
                return _MAYBE_OWNER_VOICE
            return OTHER
        return Origin("Answering you in the chat", detail=True, steps=True)
    except Exception:  # noqa: BLE001
        log.debug("activity surface origin failed", exc_info=True)
        return OTHER


def job_origin(label: Optional[str]) -> Origin:
    """Origin of the turn that handles a finished background job. ``label``:
    its shareable description, ``None`` when the job itself is private."""
    if not label:
        return Origin("Reviewing a finished background job")
    return Origin(f"Reviewing finished work: {label}", detail=True, steps=True)


# ---------------------------------------------------------------------------
# Description → plain text that's safe to show

_VERBS = {
    "add": "adding", "adjust": "adjusting", "analyze": "analyzing", "apply": "applying",
    "ask": "asking", "audit": "auditing", "back": "backing", "build": "building",
    "capture": "capturing", "change": "changing", "check": "checking", "clean": "cleaning",
    "clear": "clearing", "collect": "collecting", "compare": "comparing", "compile": "compiling",
    "commit": "committing", "compute": "computing", "confirm": "confirming", "convert": "converting", "copy": "copying",
    "count": "counting", "create": "creating", "debug": "debugging", "delete": "deleting",
    "deliver": "delivering", "deploy": "deploying",
    "design": "designing", "diagnose": "diagnosing", "download": "downloading", "draft": "drafting",
    "draw": "drawing", "edit": "editing", "examine": "examining", "extract": "extracting",
    "fetch": "fetching", "find": "finding", "finish": "finishing", "fix": "fixing", "gather": "gathering",
    "generate": "generating", "get": "getting", "inspect": "inspecting", "install": "installing",
    "investigate": "investigating", "keep": "keeping", "list": "listing", "load": "loading",
    "locate": "locating", "look": "looking", "make": "making", "mark": "marking", "measure": "measuring",
    "merge": "merging", "monitor": "monitoring", "move": "moving", "open": "opening",
    "paint": "painting", "plan": "planning", "poll": "polling", "prepare": "preparing", "pull": "pulling",
    "push": "pushing", "read": "reading", "rebase": "rebasing", "rebuild": "rebuilding", "record": "recording",
    "redesign": "redesigning", "remove": "removing", "rename": "renaming", "render": "rendering",
    "repaint": "repainting", "replace": "replacing", "rerun": "rerunning", "research": "researching",
    "restart": "restarting", "restore": "restoring", "review": "reviewing", "roll": "rolling",
    "run": "running", "save": "saving", "scan": "scanning", "search": "searching", "see": "seeing",
    "set": "setting", "ship": "shipping", "show": "showing", "start": "starting", "stop": "stopping",
    "summarize": "summarizing", "sync": "syncing", "take": "taking", "test": "testing",
    "tidy": "tidying", "time": "timing", "trace": "tracing", "try": "trying", "tune": "tuning",
    "trigger": "triggering", "turn": "turning", "update": "updating", "upgrade": "upgrading", "upload": "uploading",
    "validate": "validating", "verify": "verifying", "wait": "waiting", "watch": "watching",
    "wire": "wiring", "work": "working", "write": "writing",
}

#: Verbs that are rarely nouns: safe to convert after "and" / "then" / ",".
_CLEAR_VERBS = (
    "add|apply|check|commit|compare|confirm|delete|deploy|find|fix|get|inspect|install|merge|"
    "push|read|remove|rename|rerun|restart|restore|run|see|trigger|try|update|verify|write"
)
_LATER_VERB = re.compile(rf"(\band |\bthen |, )({_CLEAR_VERBS})\b")

#: Proper nouns that may appear. Any other capitalised word is taken for a
#: person's name (or something else private) and hides the description.
_KNOWN_TERMS = frozenset(
    """alice android anthem appletv assistant bazzite cloudflare console cozyhem docker ecobee
    github grafana home hue i ios iphone ipad jellyfin kindle linux lutron mac mitsubishi pico
    playwright plex python radarr roomba signal sonarr spotify unifi ups voice wi-fi wifi
    zigbee monday tuesday wednesday thursday friday saturday sunday january february march april
    may june july august september october november december""".split()
)

# ``\w*nsel\w*``: advice from a professional. Wide on purpose: a word too many
# only makes the line less specific.
_PRIVATE_WORDS = re.compile(
    r"\b(?:\w*nsel\w*|therap\w*|marriage|marital|relationship\w*|divorce\w*|argument|sex\w*|"
    r"medic\w*|doctor\w*|health\w*|diagnos(?:is|es)|prescri\w*|pregnan\w*|hospital\w*|symptom\w*|"
    r"migraine\w*|salar\w*|income|payroll|bank\w*|mortgage|debt\w*|tax(?:es)?|"
    r"passwords?|passphrases?|passkeys?|secrets?|tokens?|credentials?|creds|keys?|pin|"
    r"private\w*|personal\w*|confidential\w*|gifts?|surprise\w*|birthdays?|anniversar\w*|"
    r"messages?|texted|dms?|emails?|inbox|conversations?|chats?\s+with|group|"
    r"wife|husband|spouse|mom|dad|mother|father|brother|sister|son|daughter|kids?|baby|friend\w*|"
    r"he|she|him|her|his|hers|their)\b",
    re.I,
)
#: Command names: a description that names one reads like the command itself.
_COMMAND_WORDS = re.compile(
    r"\b(?:bash|sh|sudo|ssh|scp|rsync|curl|wget|grep|rg|sed|awk|jq|git|gh|npm|npx|node|uv|pip|"
    r"pytest|ruff|mypy|psql|sqlite\w*|systemctl|journalctl|kubectl|chmod|chown|rm|ls|cat|cd|"
    r"tail|head|xargs|ffmpeg|ffprobe|tmux|podman|send_message)\b"
)
_ALLOWED_CHARS = re.compile(r"[A-Za-z0-9 ,.'’:+&()%°–—-]+")
_SENTENCE_CHARS = re.compile(r"[A-Za-z0-9 ,.;:!?'’\"“”+&()%°–—-]+")
#: Words a sentence about work begins with. Anything else that is capitalised
#: there could be a name.
_OPENERS = frozenset(
    """a after all almost already also an and another as at before both but by don done each either
    even every everything few first five for four from good half here how i if in instead it its
    just last later let many more most much my neither never new next no none not nothing now of
    old on once one only or other our same seven several since six so some still ten that the then
    there these they this those three to today together two under until we what when where which
    while why with without yes yet""".split()
)
_ISSUE_REF = re.compile(r"\b(PRs?|pull requests?|issues?|runs?|jobs?|commits?)\s*#?\d+\b", re.I)
_REF_NOUN = {"pr": "PR", "prs": "PRs"}
_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9'’-]*")


class TextFilter:
    """Turns a description into a short safe label, or ``None``."""

    def __init__(self, *, owner: str = "", names: Iterable[str] = ()) -> None:
        self._owner = owner.strip().lower()
        self._names = {
            w.lower()
            for n in names
            for w in re.findall(r"[A-Za-z]{3,}", str(n))
        } - {self._owner} - _KNOWN_TERMS

    def clean(self, raw: Any) -> Optional[str]:
        if not isinstance(raw, str) or not raw.strip() or len(raw) > _MAX_RAW or "\n" in raw.strip():
            return None
        text = " ".join(raw.split()).rstrip(" .")
        text = _ISSUE_REF.sub(lambda m: _REF_NOUN.get(m.group(1).lower(), m.group(1)), text)
        if not _ALLOWED_CHARS.fullmatch(text) or "--" in text:
            return None
        if re.search(r"\w\.\w", re.sub(r"\d\.\d", "", text)) or re.search(r"\d{5,}", text):
            return None  # file.name, host.name, long numbers
        if self._owner:
            text = re.sub(rf"\b{re.escape(self._owner)}['’]s\b", "your", text, flags=re.I)
            text = re.sub(rf"\b{re.escape(self._owner)}\b", "you", text, flags=re.I)
        if _PRIVATE_WORDS.search(text) or _COMMAND_WORDS.search(text):
            return None
        words = _WORD.findall(text)
        if len(words) < 2 or not all(self._word_ok(w, first=i == 0) for i, w in enumerate(words)):
            return None
        return _clip(text)

    def sentences(self, raw: Any) -> Optional[str]:
        """What a job says between its steps → its plain sentences, at most
        two, or ``None``. A sentence with a path, code, an address, a name or
        a private subject is left out whole."""
        if not isinstance(raw, str) or "```" in raw:
            return None
        kept: list[str] = []
        for sentence in re.split(r"(?<=[.!?])\s+|\n+", raw.strip()):
            sentence = " ".join(sentence.split())
            if not 12 <= len(sentence) <= _MAX_RAW:
                continue
            sentence = _ISSUE_REF.sub(
                lambda m: _REF_NOUN.get(m.group(1).lower(), m.group(1)), sentence)
            if self._owner:
                sentence = re.sub(rf"\b{re.escape(self._owner)}['’]s\b", "your", sentence, flags=re.I)
                sentence = re.sub(rf"\b{re.escape(self._owner)}\b", "you", sentence, flags=re.I)
            if self._sentence_ok(sentence):
                kept.append(_cap(sentence))
            if len(kept) == 2:
                break
        return " ".join(kept) or None

    def _sentence_ok(self, text: str) -> bool:
        if not _SENTENCE_CHARS.fullmatch(text) or "--" in text:
            return False
        if re.search(r"\w\.\w", re.sub(r"\d\.\d", "", text)) or re.search(r"\d{5,}", text):
            return False
        if _PRIVATE_WORDS.search(text) or _COMMAND_WORDS.search(text):
            return False
        # "I'll", "it's", "don't": the part before the apostrophe is the word.
        words = [re.sub(r"['’](?:ll|m|ve|d|re|t|s)$", "", w) for w in _WORD.findall(text)]
        if len(words) < 3:
            return False
        first = words[0].lower()
        if first not in _OPENERS and not self._word_ok(words[0], first=True):
            return False
        if first in self._names:
            return False
        return all(self._word_ok(w, first=False) for w in words[1:])

    def _word_ok(self, word: str, *, first: bool) -> bool:
        stem = re.sub(r"['’]s?$", "", word).lower()
        parts = {stem, *stem.split("-")}
        if parts & self._names:
            return False
        if re.search(r"\d", word) and re.search(r"[A-Za-z]", word) and len(stem) >= 6:
            return False  # hashes, handles, serials
        known = stem in _KNOWN_TERMS or stem.rstrip("s") in _KNOWN_TERMS
        acronym = re.fullmatch(r"[A-Z]{2,5}s?", re.sub(r"['’]s?$", "", word)) is not None
        if first:
            # Can't tell a capitalised first word from a name, so it must be
            # a known verb or project.
            return known or acronym or stem in _VERBS or stem in _VERBS.values()
        return known or acronym or not re.search(r"[A-Z]", word)


def _clip(text: str, limit: int = MAX_TEXT) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1].rsplit(" ", 1)[0].rstrip(" ,:-–—") + "…"


def _cap(text: str) -> str:
    return text[:1].upper() + text[1:]


def doing(label: str) -> str:
    """ "Check the power readings" → "Checking the power readings";
    a title ("MUD: quest tidy-up") → "Working on MUD: quest tidy-up"."""
    first, _, rest = label.partition(" ")
    gerund = _VERBS.get(first.lower())
    if gerund and rest:
        rest = _LATER_VERB.sub(lambda m: m.group(1) + _VERBS[m.group(2)], rest)
        return _clip(_cap(f"{gerund} {rest}"))
    if first.lower() in _VERBS.values():
        return _cap(label)
    return f"Working on {label}"


#: Fixed phrase per tool (last segment of an ``mcp__server__tool`` name).
_TOOL_PHRASES = {
    "Bash": "Running a command",
    "BashOutput": "Checking on a running command",
    "Read": "Reading files",
    "Grep": "Searching files",
    "Glob": "Searching files",
    "LS": "Searching files",
    "Edit": "Editing files",
    "MultiEdit": "Editing files",
    "Write": "Writing files",
    "NotebookEdit": "Editing files",
    "write_file": "Writing files",
    "edit_file": "Editing files",
    "WebFetch": "Reading a web page",
    "WebSearch": "Searching the web",
    "Task": "Starting a background job",
    "Agent": "Starting a background job",
    "Skill": "Following a set routine",
    "TodoWrite": "Planning the next steps",
    "send_message": "Sending a reply",
    "append_note": "Writing a note",
    "read_notes": "Reading notes",
    "read_thoughts": "Reading notes",
    "read_memory": "Looking through memory",
    "search_notes": "Looking through her notes",
    "read_directive": "Reviewing instructions",
    "write_directive": "Updating instructions",
    "resolve_surface": "Wrapping up a note",
    "steer_worker": "Updating a background job",
    "list_workers": "Checking on background jobs",
    "call_person": "Making a phone call",
    "end_call": "Ending a phone call",
    "learn_voice": "Learning a voice",
    "conversation_audio": "Playing something",
    "read_config": "Checking settings",
    "write_config": "Changing settings",
    "request_worker_reload": "Preparing a restart",
    "request_cozylobe_reload": "Restarting the house controls",
    "request_host_claude": "Working on another computer",
    "arm_state": "Checking the robot arm",
    "arm_goto": "Moving the robot arm",
    "arm_choreo": "Moving the robot arm",
    "arm_abort": "Stopping the robot arm",
    # Other harnesses' own names, and stand-ins (kernels.harness_tools).
    "bash": "Running a command",
    "read": "Reading files",
    "grep": "Searching files",
    "find": "Searching files",
    "ls": "Searching files",
    "edit": "Editing files",
    "write": "Writing files",
    "BackgroundBash": "Running a command",
    "ReadPdf": "Reading files",
}
#: Only these tools' ``description`` input is written for people to read.
_DESCRIBED_TOOLS = frozenset({"Bash", "BackgroundBash"})


def describe_tool(name: str, tool_input: Any, origin: Origin, text: TextFilter) -> Optional[str]:
    """The step line for one tool call, or ``None`` to keep the turn's own."""
    if not origin.steps:
        return None
    base = str(name or "").rsplit("__", 1)[-1]
    if origin.detail and base in _DESCRIBED_TOOLS and isinstance(tool_input, dict):
        label = text.clean(tool_input.get("description"))
        # Tool descriptions are instructions; without a leading verb it's
        # something else.
        if label and not doing(label).startswith("Working on "):
            return doing(label)
    return _TOOL_PHRASES.get(base)


# ---------------------------------------------------------------------------
# State + file


def _safe(fn: Callable) -> Callable:
    """Log and swallow: a status failure must never reach the turn."""

    @functools.wraps(fn)
    def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            return fn(self, *args, **kwargs)
        except Exception:  # noqa: BLE001
            log.warning("activity status: %s failed", fn.__name__, exc_info=True)
            return None

    return wrapper


def people_names(mind_dir: pathlib.Path, address_book: Any = None) -> list[str]:
    """Everyone Alice knows by name: the address book plus the vault's
    people notes. Their names never appear in the line."""
    names: list[str] = []
    try:
        for p in address_book.all_principals() if address_book is not None else ():
            names += [p.id, p.display_name]
    except Exception:  # noqa: BLE001
        log.debug("activity: address book names unavailable", exc_info=True)
    try:
        names += [
            f.stem for f in (pathlib.Path(mind_dir) / "cortex-memory" / "people").glob("*.md")
        ]
    except OSError:
        pass
    return names


class ActivityTracker:
    """In-memory "what am I doing" + its file. Called from the event loop."""

    def __init__(
        self,
        path: pathlib.Path,
        *,
        owner: str = "",
        names: Iterable[str] = (),
        now: Callable[[], float] = time.time,
    ) -> None:
        self.path = pathlib.Path(path)
        self._now = now
        self._text = TextFilter(owner=owner, names=names)
        self._lock = threading.Lock()
        self._turn: Optional[dict[str, Any]] = None
        self._origin: Origin = OTHER
        self._running: dict[str, Optional[str]] = {}  # tool id -> step line
        self._idle_since = now()
        self._stopped = False
        self._jobs: dict[str, dict[str, Any]] = {}
        self._job_labels: dict[str, Optional[str]] = {}
        self._open_jobs: set[str] = set()  # started in the owner's own turn
        # writer
        self._pending: Optional[bytes] = None
        self._last: Optional[bytes] = None
        self._touch = False
        self._writer: Optional[threading.Thread] = None

    # ── turns ────────────────────────────────────────────────────────

    @_safe
    def start(self) -> None:
        """Daemon startup: replaces whatever a previous process left."""
        self._publish()

    @_safe
    def begin_turn(self, turn_id: str, origin: Origin) -> None:
        self._origin = origin
        self._running.clear()
        self._turn = {
            "id": turn_id, "base": origin.base, "step": None,
            "step_ended_at": None, "since": self._now(),
        }
        self._publish()

    @_safe
    def tool_start(self, tool_id: str, name: str, tool_input: Any) -> None:
        if self._turn is None:
            return
        step = describe_tool(name, tool_input, self._origin, self._text)
        self._running[str(tool_id)] = step
        if step is not None:
            self._set_step(step, None)

    @_safe
    def tool_end(self, tool_id: str) -> None:
        if self._turn is None or str(tool_id) not in self._running:
            return
        self._running.pop(str(tool_id))
        still = [s for s in self._running.values() if s]
        if still:
            self._set_step(still[-1], None)
        elif self._turn["step"]:
            self._set_step(self._turn["step"], self._now())

    def _set_step(self, step: str, ended_at: Optional[float]) -> None:
        assert self._turn is not None
        if (self._turn["step"], self._turn["step_ended_at"]) != (step, ended_at):
            self._turn.update(step=step, step_ended_at=ended_at)
            self._publish()

    @_safe
    def end_turn(self, turn_id: str) -> None:
        if self._turn is None or self._turn["id"] != turn_id:
            return
        self._turn = None
        self._origin = OTHER
        self._running.clear()
        self._idle_since = self._now()
        self._publish()

    # ── background jobs ──────────────────────────────────────────────

    @_safe
    def job_start(self, handle: str, description: str, *, started_at: Optional[float] = None,
                  origin: Optional[Origin] = None, text: Optional[str] = None) -> None:
        """A job inherits its privacy from the turn that starts it. ``origin``: that turn's,
        when it isn't the one running here. ``text``: the line, instead of the description."""
        shareable = origin.detail if origin is not None else self._turn is not None and self._origin.detail
        label = self._text.clean(description) if shareable else None
        if shareable:
            self._open_jobs.add(handle)
        self._job_labels[handle] = label
        while len(self._job_labels) > 200:
            self._job_labels.pop(next(iter(self._job_labels)))
        self._jobs[handle] = {
            "text": text or (doing(label) if label else PRIVATE_JOB),
            "since": started_at if started_at is not None else self._now(),
        }
        self._publish()

    @_safe
    def journal_line(self, handle: str, text: str) -> Optional[str]:
        """What a job just said, fit for the owner's Activity page; ``None``
        for a job from anybody else's turn, or when nothing plain is left."""
        return self._text.sentences(text) if handle in self._open_jobs else None

    @_safe
    def job_end(self, handle: str) -> None:
        self._open_jobs.discard(handle)
        if self._jobs.pop(handle, None) is not None:
            if not self._jobs and self._turn is None:
                self._idle_since = self._now()
            self._publish()

    @_safe
    def origin_of_finished_job(self, handle: str) -> Origin:
        return job_origin(self._job_labels.get(handle))

    # ── heartbeat / shutdown ─────────────────────────────────────────

    @_safe
    def beat(self) -> None:
        if not self._stopped:
            with self._lock:
                self._touch = True
            self._kick()

    @_safe
    def stop(self) -> None:
        self._stopped = True
        self._turn = None
        self._jobs.clear()
        self._publish()
        self.flush(1.0)

    @_safe
    def flush(self, timeout: float = 5.0) -> None:
        """Wait for the writer (shutdown, tests)."""
        writer = self._writer
        if writer is not None:
            writer.join(timeout)

    # ── file ─────────────────────────────────────────────────────────

    def _snapshot(self) -> dict[str, Any]:
        state = (
            STATE_STOPPED if self._stopped
            else STATE_WORKING if self._turn or self._jobs
            else STATE_IDLE
        )
        turn = {k: v for k, v in self._turn.items() if k != "id"} if self._turn else None
        return {
            "version": VERSION,
            "state": state,
            "pid": os.getpid(),
            "turn": turn,
            "idle_since": None if turn or self._jobs else self._idle_since,
            "jobs": sorted(self._jobs.values(), key=lambda j: j["since"])[:MAX_JOBS],
        }

    def _publish(self) -> None:
        data = json.dumps(self._snapshot(), ensure_ascii=False).encode("utf-8")
        with self._lock:
            self._pending = data
        self._kick()

    def _kick(self) -> None:
        with self._lock:
            if self._writer is not None:
                return  # the running writer picks the new state up
            self._writer = threading.Thread(
                target=self._write_loop, name="activity-writer", daemon=True
            )
            writer = self._writer
        try:
            writer.start()
        except Exception:
            with self._lock:
                self._writer = None
            raise

    def _write_loop(self) -> None:
        while True:
            with self._lock:
                data, touch = self._pending, self._touch
                self._pending, self._touch = None, False
                if data is None and not touch:
                    self._writer = None
                    return
            try:
                if data is None and self.path.exists():
                    os.utime(self.path)
                else:
                    data = data or self._last
                    if data is not None:
                        self._write(data)
                        self._last = data
            except Exception as exc:  # noqa: BLE001
                log.warning("activity status write failed: %s", exc)
                # Keep the unwritten state for the next change or beat. The
                # old file must not be touched meanwhile: it would look fresh.
                with self._lock:
                    self._pending = self._pending or data
                    self._writer = None
                return
            if not self._stopped:
                time.sleep(MIN_WRITE_GAP_S)

    def _write(self, data: bytes) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(f".{self.path.name}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            tmp.write_bytes(data)
            os.replace(tmp, self.path)
        finally:
            tmp.unlink(missing_ok=True)
