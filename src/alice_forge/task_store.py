"""SM v2 task store — file operations over ``inner/tasks/``.

Issue #375 ships this layer so the SM v2 state machine gets producers
wired to real workflows. The store is a thin wrapper around the on-disk
shape that already exists (task-0001 ... task-0018 written by hand
during the design sessions):

    inner/tasks/
        index.jsonl                 # one line per task (status snapshot)
        task-NNNN/
            task.yaml               # canonical metadata
            transitions.jsonl       # append-only state-change log

The contract:

* **Atomic writes.** ``task.yaml`` is written through a tempfile +
  ``os.rename`` so a crash can't corrupt the canonical record.
* **Append-only locking.** Both ``transitions.jsonl`` and
  ``index.jsonl`` are appended under an ``fcntl.flock`` on the index
  file so concurrent invocations (Speaking + Thinking + ad-hoc CLI)
  can't interleave writes. The index file doubles as the lock —
  one lock for the whole store.
* **Transition validation.** Edges enforced per SM v2 design
  (see ``cortex-memory/research/2026-05-11-idea-task-state-machine-v2.md``).
  The graph is forgiving in two places: legacy state ``review`` is
  accepted on read (task-0001 has it) and ``building → done`` with
  ``--merge-ref`` is permitted as the self-merge shortcut Jason's
  feedback codified ("PRs are a git log of work, not a review queue").

This module is kernel-agnostic. The CLI (``bin/task``) and the
Speaking-side auto-fix wiring both call it; pi-coding-agent will too
once the dispatcher integration ships there.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import pathlib
import re
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Iterator, Mapping, Optional


log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# State machine

# Canonical SM v2 states. Order matters only for documentation; the
# set is what gets validated against.
VALID_STATES: frozenset[str] = frozenset(
    {
        "draft",
        "selected",
        "building",
        "reviewing",
        "blocked",
        "validating",
        "done",
        "rejected",
    }
)

# Legacy state ``review`` appears in task-0001's transitions.jsonl —
# from the original v1 design before ``reviewing`` was settled on. We
# accept it on read for compatibility but never write it.
LEGACY_STATES: frozenset[str] = frozenset({"review"})

# Terminal states — no outgoing transitions allowed.
TERMINAL_STATES: frozenset[str] = frozenset({"done", "rejected"})

# Adjacency list of valid transitions per SM v2 design doc.
# ``building → done`` with a ``merge_ref`` is added as the self-merge
# shortcut (see module docstring). The plain ``building → done``
# without a merge_ref is still rejected.
VALID_TRANSITIONS: dict[str, frozenset[str]] = {
    "draft": frozenset({"selected", "rejected"}),
    "selected": frozenset({"building", "rejected"}),
    # ``building → done`` is the self-merge shortcut; handled as a
    # special-case in ``_check_transition`` so the ``--merge-ref``
    # requirement actually fires. Not listed here to keep the
    # ordinary adjacency lookup honest.
    "building": frozenset({"reviewing", "blocked", "rejected"}),
    "reviewing": frozenset({"done", "validating", "building", "rejected"}),
    "blocked": frozenset({"building", "rejected"}),
    "validating": frozenset({"done", "building", "blocked"}),
    # Legacy: tolerate edges out of ``review`` so an in-flight task
    # that pre-dates the rename can still be advanced.
    "review": frozenset({"reviewing", "building", "rejected"}),
    # Terminal states — empty set; transitions out are rejected.
    "done": frozenset(),
    "rejected": frozenset(),
}


#: On tasks the PreToolUse hook registers, one per background job.
JOB_TAG = "auto-registered"
#: Where such a task may be when its job ends; later states mean somebody
#: works with the task itself.
JOB_OPEN_STATES: frozenset[str] = frozenset({"draft", "selected", "building"})

#: On what the owner asked for: the top of the console's Activity page
#: (``status_site/sources/asked.py``).
REQUEST_TAG = "asked-by-jason"
REQUEST_FILE = "request.jsonl"
REQUEST_FIELDS = ("words", "will_have", "left", "waits_for", "line", "job", "link")
REQUEST_MOVES = {
    "working": "building",
    "written": "reviewing",
    "live": "done",
    "dropped": "rejected",
}


def _path(current: str, goal: str) -> list[str]:
    """The states to go through from ``current`` to ``goal`` (shortest)."""
    if current == goal:
        return []
    paths = [[current]]
    seen = {current}
    while paths:
        path = paths.pop(0)
        for nxt in sorted(VALID_TRANSITIONS.get(path[-1], ())):
            if nxt == goal:
                return [*path[1:], nxt]
            if nxt not in seen and nxt in {"selected", "building", "reviewing"}:
                seen.add(nxt)
                paths.append([*path, nxt])
    raise InvalidTransition(f"cannot get from {current!r} to {goal!r}")


# ---------------------------------------------------------------------------
# Errors


class TaskStoreError(Exception):
    """Base class for all task-store failures."""


class TaskNotFound(TaskStoreError):
    """No task directory matching the given id."""


class InvalidTransition(TaskStoreError):
    """Requested ``from → to`` is not a valid SM v2 edge."""


class InvalidState(TaskStoreError):
    """Requested status is not a recognised SM v2 state."""


# ---------------------------------------------------------------------------
# Schema


@dataclass
class TaskRecord:
    """In-memory shape of a task. Mirrors ``task.yaml`` fields.

    Optional fields default to ``None`` so we can round-trip records
    that pre-date a field addition without losing data.

    Waiting-on-you (``kind=woy``) tasks add five optional scalars —
    ``kind``, ``verb``, ``target``, ``context``, ``external`` — plus
    an ``snooze_until`` timestamp used to temporarily hide an item
    from the WoY tier. Records that don't carry them (every pre-woy
    task) round-trip untouched: :meth:`to_yaml_dict` drops the fields
    when they're ``None`` and :func:`_record_from_dict` reads them
    out of the YAML when they're present.
    """

    id: str
    title: str
    status: str
    created: str
    updated: str
    actor: str = "speaking"
    artifact_type: str = "code"
    source: str = "speaking"
    tags: list[str] = field(default_factory=list)
    artifact_ref: Optional[str] = None
    merge_ref: Optional[str] = None
    kind: Optional[str] = None
    verb: Optional[str] = None
    target: Optional[str] = None
    context: Optional[str] = None
    external: Optional[bool] = None
    snooze_until: Optional[str] = None
    chip_set: Optional[str] = None
    extra: dict[str, Any] = field(default_factory=dict)

    def to_yaml_dict(self) -> dict[str, Any]:
        """Render to the dict shape that ``task.yaml`` serialises.

        Optional fields are dropped when ``None`` to keep on-disk
        records minimal — matches task-0001's hand-written shape.
        """
        out: dict[str, Any] = {
            "id": self.id,
            "title": self.title,
            "created": self.created,
            "updated": self.updated,
            "status": self.status,
            "actor": self.actor,
            "artifact_type": self.artifact_type,
            "source": self.source,
            "tags": list(self.tags),
        }
        if self.artifact_ref is not None:
            out["artifact_ref"] = self.artifact_ref
        if self.merge_ref is not None:
            out["merge_ref"] = self.merge_ref
        if self.kind is not None:
            out["kind"] = self.kind
        if self.verb is not None:
            out["verb"] = self.verb
        if self.target is not None:
            out["target"] = self.target
        if self.context is not None:
            out["context"] = self.context
        if self.external is not None:
            out["external"] = self.external
        if self.snooze_until is not None:
            out["snooze_until"] = self.snooze_until
        if self.chip_set is not None:
            out["chip_set"] = self.chip_set
        for k, v in self.extra.items():
            out.setdefault(k, v)
        return out


@dataclass
class ReindexReport:
    """Result of a :meth:`TaskStore.reindex` call.

    Reported on both dry-run and committing paths so operators can
    diff the before/after without having to grep ``index.jsonl``.
    """

    scanned: int
    written: int
    errors: list[dict[str, Any]]
    added: list[str]
    removed: list[str]
    changed: list[str]
    before_count: int
    after_count: int
    dry_run: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "scanned": self.scanned,
            "written": self.written,
            "errors": list(self.errors),
            "added": list(self.added),
            "removed": list(self.removed),
            "changed": list(self.changed),
            "before_count": self.before_count,
            "after_count": self.after_count,
            "dry_run": self.dry_run,
        }


def _index_entry_from_record(record: "TaskRecord") -> dict[str, Any]:
    """Shape of a single ``index.jsonl`` row written by reindex.

    Per #781: id, title, status, actor, artifact_type, created,
    updated, tags. Kept as a free function so callers that want to
    build the canonical row shape (e.g. a future ``_append_index``
    unification) have one reference.
    """
    return {
        "id": record.id,
        "title": record.title,
        "status": record.status,
        "actor": record.actor,
        "artifact_type": record.artifact_type,
        "created": record.created,
        "updated": record.updated,
        "tags": list(record.tags),
    }


# ---------------------------------------------------------------------------
# Time + ids


def _utc_now_iso() -> str:
    """Return current time as an ISO-8601 string with timezone.

    Format matches task-0001's ``2026-05-11T21:33:00-04:00`` shape
    (offset, not literal ``Z``), but we emit UTC by default since
    Speaking and Thinking can run in different containers. Callers
    can override via ``now=`` for tests.
    """
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


_TASK_ID_RE = re.compile(r"^task-(\d{4,})$")


def _parse_task_id(task_id: str) -> int:
    """Return the integer suffix of a ``task-NNNN`` id."""
    m = _TASK_ID_RE.match(task_id)
    if not m:
        raise TaskStoreError(f"invalid task id: {task_id!r}")
    return int(m.group(1))


def _format_task_id(n: int) -> str:
    """Format an integer as ``task-NNNN`` (zero-padded to 4)."""
    return f"task-{n:04d}"


def _match_parent_owner(path: pathlib.Path) -> None:
    """When running as root, chown ``path`` to its parent dir's owner.

    The task store is shared: the ``alice`` container writes it as uid
    1000, while the ``alice-status`` container (console Done / Dismiss /
    Snooze buttons) runs as root. A root-owned ``index.jsonl`` or
    ``task.yaml`` would lock the uid-1000 writers out (index is 0600),
    so every file/dir root creates or replaces here inherits the owner
    of the directory it lives in. No-op for non-root callers.
    """
    if os.geteuid() != 0:
        return
    parent = os.stat(path.parent)
    st = os.lstat(path)
    if (st.st_uid, st.st_gid) != (parent.st_uid, parent.st_gid):
        os.chown(path, parent.st_uid, parent.st_gid)


def _mkdir_owned(path: pathlib.Path) -> None:
    """``mkdir -p`` that chowns each newly created level (see
    :func:`_match_parent_owner`)."""
    missing: list[pathlib.Path] = []
    p = path
    while not p.exists():
        missing.append(p)
        if p.parent == p:
            break
        p = p.parent
    path.mkdir(parents=True, exist_ok=True)
    for d in reversed(missing):
        _match_parent_owner(d)


# ---------------------------------------------------------------------------
# Store


class TaskStore:
    """File operations over a single ``inner/tasks/`` directory.

    Instantiate once per process — the constructor establishes the
    root path but doesn't open any file handles. Per-call methods
    acquire a flock on ``index.jsonl`` for the duration of any
    write, so multiple ``TaskStore`` instances pointed at the same
    directory are safe (different processes too).
    """

    def __init__(self, root: pathlib.Path | str) -> None:
        self.root = pathlib.Path(root)

    # ------------------------------------------------------------------
    # Internal helpers

    @property
    def index_path(self) -> pathlib.Path:
        return self.root / "index.jsonl"

    def _task_dir(self, task_id: str) -> pathlib.Path:
        return self.root / task_id

    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        """Hold an ``fcntl.flock`` on ``index.jsonl`` for the duration
        of the ``with`` block.

        Creates the index file if missing so the lock has something
        to bite. Releases on exception.
        """
        _mkdir_owned(self.root)
        if not self.index_path.exists():
            self.index_path.touch(exist_ok=True)
            _match_parent_owner(self.index_path)
        with open(self.index_path, "a+") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    @staticmethod
    def _atomic_write_text(path: pathlib.Path, text: str) -> None:
        """Write ``text`` to ``path`` via tempfile + rename.

        ``os.rename`` within the same directory is atomic on POSIX,
        so a crash leaves either the old file intact or the new file
        complete — never a half-written file.

        Replacing an existing file keeps its mode (new files keep
        ``mkstemp``'s 0600, the mode every store-written file has had
        so far); as root the result is chowned to the parent dir's
        owner so a root writer never leaves a root-owned file behind.
        """
        _mkdir_owned(path.parent)
        try:
            prior_mode: Optional[int] = os.stat(path).st_mode & 0o7777
        except FileNotFoundError:
            prior_mode = None
        fd, tmp = tempfile.mkstemp(
            dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w") as fh:
                fh.write(text)
            if prior_mode is not None:
                os.chmod(tmp, prior_mode)
            _match_parent_owner(pathlib.Path(tmp))
            os.rename(tmp, path)
        except Exception:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp)
            raise

    def _append_transition(self, task_id: str, entry: Mapping[str, Any]) -> None:
        """Append one line to ``<task>/transitions.jsonl``; a file
        created by root is chowned to the task dir's owner."""
        path = self._task_dir(task_id) / "transitions.jsonl"
        with open(path, "a") as fh:
            fh.write(json.dumps(entry) + "\n")
        _match_parent_owner(path)

    @staticmethod
    def _yaml_dump(data: Mapping[str, Any]) -> str:
        """Serialise a task.yaml dict.

        Uses PyYAML when available (preferred for round-tripping),
        falls back to a hand-rolled emitter that matches task-0001's
        hand-written shape: scalar keys unquoted, strings quoted only
        when they contain colons/special chars, lists inline with
        square brackets, ISO timestamps quoted.
        """
        try:
            import yaml as _yaml
        except ImportError:  # pragma: no cover — yaml is a hard dep in pyproject
            return _yaml_dump_fallback(data)
        return _yaml.safe_dump(
            dict(data), sort_keys=False, default_flow_style=False, allow_unicode=True
        )

    # ------------------------------------------------------------------
    # Read paths

    def load(self, task_id: str) -> TaskRecord:
        """Load a task by id. Raises :class:`TaskNotFound`."""
        yaml_path = self._task_dir(task_id) / "task.yaml"
        if not yaml_path.is_file():
            raise TaskNotFound(task_id)
        text = yaml_path.read_text()
        data = _parse_yaml_lenient(text)
        return _record_from_dict(data)

    def transitions(self, task_id: str) -> list[dict[str, Any]]:
        """Return the parsed transitions.jsonl lines, oldest first."""
        path = self._task_dir(task_id) / "transitions.jsonl"
        if not path.is_file():
            return []
        out: list[dict[str, Any]] = []
        for line in path.read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            out.append(json.loads(line))
        return out

    def iter_index(self) -> Iterator[dict[str, Any]]:
        """Yield index.jsonl entries oldest first."""
        if not self.index_path.is_file():
            return
        for line in self.index_path.read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            yield json.loads(line)

    def list(
        self,
        *,
        status: Optional[str] = None,
        tag: Optional[str] = None,
        actor: Optional[str] = None,
        open_only: bool = False,
    ) -> list[dict[str, Any]]:
        """Filtered task summary read from ``index.jsonl``.

        ``open_only=True`` is sugar for ``status not in {done, rejected}`` —
        the common "what's in flight" query. Other filters AND together.
        """
        out: list[dict[str, Any]] = []
        for entry in self.iter_index():
            if status is not None and entry.get("status") != status:
                continue
            if open_only and entry.get("status") in {"done", "rejected"}:
                continue
            if tag is not None and tag not in (entry.get("tags") or []):
                continue
            if actor is not None and entry.get("actor") != actor:
                continue
            out.append(entry)
        return out

    def find_by_tag(self, tag: str) -> Optional[dict[str, Any]]:
        """Return the most-recently-updated open entry carrying ``tag``.

        Used by the auto-fix dispatcher to look up a task by
        ``<repo>#<N>`` at each transition point. Returns ``None`` if
        no open match exists — the caller decides whether that's a
        no-op or an error.
        """
        candidates = [
            entry
            for entry in self.iter_index()
            if tag in (entry.get("tags") or [])
            and entry.get("status") not in {"done", "rejected"}
        ]
        if not candidates:
            return None
        candidates.sort(key=lambda e: e.get("updated", ""), reverse=True)
        return candidates[0]

    # ------------------------------------------------------------------
    # Write paths

    def _next_id(self) -> str:
        """Allocate the next ``task-NNNN`` id by scanning existing dirs.

        Called under the index lock; safe against concurrent ``create``.
        """
        max_n = 0
        if self.root.is_dir():
            for child in self.root.iterdir():
                if not child.is_dir():
                    continue
                m = _TASK_ID_RE.match(child.name)
                if m:
                    n = int(m.group(1))
                    if n > max_n:
                        max_n = n
        return _format_task_id(max_n + 1)

    def create(
        self,
        *,
        title: str,
        actor: str = "speaking",
        artifact_type: str = "code",
        source: str = "speaking",
        tags: Optional[Iterable[str]] = None,
        reason: Optional[str] = None,
        now: Optional[str] = None,
        kind: Optional[str] = None,
        verb: Optional[str] = None,
        target: Optional[str] = None,
        context: Optional[str] = None,
        external: Optional[bool] = None,
        chip_set: Optional[str] = None,
    ) -> TaskRecord:
        """Allocate a new ``task-NNNN/`` with status=draft.

        Writes task.yaml, transitions.jsonl (single ``null → draft``
        line), and appends an index.jsonl entry. Returns the loaded
        :class:`TaskRecord`.

        ``kind`` opts the task into a sibling taxonomy — today only
        ``woy`` is recognised (Waiting-on-you items; ``external`` auto
        defaults to ``True``) but the field is free-form so future
        slices can add their own without re-touching the store. The
        other four scalars (``verb``, ``target``, ``context``,
        ``external``) flow through to ``task.yaml`` when set.

        ``chip_set`` keys which chip pair the WoY renderer attaches
        to a ``kind=woy`` row: ``"todo"`` (Done / Snooze, the default)
        for action items Jason will either do or defer, ``"approval"``
        (Accept / Reject) for the design-review subcase where Alice
        drafted something and needs explicit sign-off. Unknown values
        raise :class:`TaskStoreError`. Silently dropped for non-woy
        tasks — chips only attach to the WoY tier today.
        """
        if actor not in {"speaking", "thinking", "jason", "alice"}:
            raise TaskStoreError(f"invalid actor: {actor!r}")
        ts = now or _utc_now_iso()
        tags_list = sorted(set(tags or []))
        # ``kind=woy`` items are user-side actions by default.
        if kind == "woy" and external is None:
            external = True
        # Validate + default ``chip_set``. Only kind=woy carries chips
        # in the renderer today; silently drop the field on non-woy
        # tasks so authors can't attach meaningless action vocabulary.
        if chip_set is not None and chip_set not in {"todo", "approval"}:
            raise TaskStoreError(
                f"invalid chip_set: {chip_set!r} (expected 'todo' or 'approval')"
            )
        if kind == "woy" and chip_set is None:
            chip_set = "todo"
        if kind != "woy":
            chip_set = None

        with self._locked():
            task_id = self._next_id()
            record = TaskRecord(
                id=task_id,
                title=title,
                status="draft",
                created=ts,
                updated=ts,
                actor=actor,
                artifact_type=artifact_type,
                source=source,
                tags=tags_list,
                kind=kind,
                verb=verb,
                target=target,
                context=context,
                external=external,
                chip_set=chip_set,
            )
            task_dir = self._task_dir(task_id)
            task_dir.mkdir(parents=True, exist_ok=False)
            _match_parent_owner(task_dir)
            self._atomic_write_text(
                task_dir / "task.yaml", self._yaml_dump(record.to_yaml_dict())
            )
            transition = {
                "ts": ts,
                "from": None,
                "to": "draft",
                "actor": actor,
                "reason": reason or f"Task created by {actor}",
            }
            self._append_transition(task_id, transition)
            self._append_index(record)
        return record

    def update(
        self,
        task_id: str,
        *,
        status: str,
        actor: str = "speaking",
        reason: Optional[str] = None,
        merge_ref: Optional[str] = None,
        validation_evidence: Optional[str] = None,
        unblocked_by: Optional[str] = None,
        now: Optional[str] = None,
    ) -> TaskRecord:
        """Transition a task to ``status``.

        Validates the edge against :data:`VALID_TRANSITIONS`. Required
        sidecar fields per SM v2 (``unblocked_by`` for ``→ blocked``,
        ``validation_evidence`` for ``validating → done``) are enforced.

        Appends a transitions.jsonl line, rewrites task.yaml atomically,
        updates the index entry. The whole sequence runs under the
        index lock.
        """
        if status not in VALID_STATES:
            raise InvalidState(
                f"unknown status {status!r}; "
                f"expected one of {sorted(VALID_STATES)}"
            )
        ts = now or _utc_now_iso()
        with self._locked():
            record = self.load(task_id)
            self._check_transition(
                record.status, status, merge_ref=merge_ref
            )
            # Validate sidecar requirements
            if status == "blocked" and not unblocked_by:
                raise TaskStoreError(
                    "→ blocked requires --unblocked-by (SM v2 §Required Transition Fields)"
                )
            if record.status == "validating" and status == "done" and not validation_evidence:
                raise TaskStoreError(
                    "validating → done requires --validation-evidence"
                )

            # Mutate the in-memory record
            record.status = status
            record.updated = ts
            if merge_ref is not None:
                record.merge_ref = merge_ref

            # Persist task.yaml
            self._atomic_write_text(
                self._task_dir(task_id) / "task.yaml",
                self._yaml_dump(record.to_yaml_dict()),
            )

            # Append transitions.jsonl
            transition: dict[str, Any] = {
                "ts": ts,
                "from": self._previous_status(task_id),
                "to": status,
                "actor": actor,
                "reason": reason or f"Transition to {status}",
            }
            if merge_ref is not None:
                transition["merge_ref"] = merge_ref
            if validation_evidence is not None:
                transition["validation_evidence"] = validation_evidence
            if unblocked_by is not None:
                transition["unblocked_by"] = unblocked_by
            self._append_transition(task_id, transition)

            # Refresh index — the simplest correct approach is to
            # re-read and rewrite the file under the lock. The index
            # is small (one line per task) so the rewrite cost is
            # negligible at our scale.
            self._rewrite_index_replacing(record)
        return record

    def rename(self, task_id: str, title: str, *, tags: Iterable[str]) -> TaskRecord:
        """Another title and other tags, and no trace of the old ones: neither is in the transitions."""
        with self._locked():
            record = self.load(task_id)
            record.title, record.tags = title, sorted(set(tags))
            self._atomic_write_text(self._task_dir(task_id) / "task.yaml", self._yaml_dump(record.to_yaml_dict()))
            self._rewrite_index_replacing(record)
        return record

    def close(
        self,
        task_id: str,
        *,
        reason: Optional[str] = None,
        merge_ref: Optional[str] = None,
        actor: str = "speaking",
        now: Optional[str] = None,
    ) -> TaskRecord:
        """Sugar for ``update(status="done")``."""
        return self.update(
            task_id,
            status="done",
            actor=actor,
            reason=reason or "Closed",
            merge_ref=merge_ref,
            now=now,
        )

    def woy_close(
        self,
        task_id: str,
        *,
        outcome: str,
        actor: str = "jason",
        reason: Optional[str] = None,
        now: Optional[str] = None,
    ) -> TaskRecord:
        """Terminal transition for a ``kind=woy`` task.

        ``outcome`` is ``"done"`` (Jason completed the action) or
        ``"rejected"`` (Jason dropped it). Bypasses the SM v2 adjacency
        table because the WoY taxonomy has no design/build/review
        middle — a WoY item is either open or closed. The full edge
        still lands in ``transitions.jsonl`` for audit.

        Raises :class:`TaskStoreError` if the task isn't kind=woy or is
        already terminal; the callers (``handle_woy_action`` /
        ``handle_woy_task_action``) treat those as idempotent no-ops.
        """
        if outcome not in {"done", "rejected"}:
            raise TaskStoreError(
                f"woy_close outcome must be 'done' or 'rejected', not {outcome!r}"
            )
        ts = now or _utc_now_iso()
        with self._locked():
            record = self.load(task_id)
            if (record.kind or "").lower() != "woy":
                raise TaskStoreError(
                    f"woy_close refused: task {task_id} is not kind=woy "
                    f"(kind={record.kind!r})"
                )
            if record.status in TERMINAL_STATES:
                # Idempotent: already closed, just return the record.
                return record
            prior_status = record.status
            record.status = outcome
            record.updated = ts
            # Clear the snooze when closing so a re-opened item (not
            # supported today, but defensive) doesn't resurrect with
            # a stale snooze_until.
            record.snooze_until = None
            self._atomic_write_text(
                self._task_dir(task_id) / "task.yaml",
                self._yaml_dump(record.to_yaml_dict()),
            )
            transition = {
                "ts": ts,
                "from": prior_status,
                "to": outcome,
                "actor": actor,
                "reason": reason or f"WoY {outcome}",
                "action": "woy_close",
            }
            self._append_transition(task_id, transition)
            self._rewrite_index_replacing(record)
        return record

    def job_close(
        self,
        task_id: str,
        *,
        outcome: str,
        reason: str,
        merge_ref: Optional[str] = None,
        actor: str = "speaking",
        now: Optional[str] = None,
    ) -> Optional[TaskRecord]:
        """End a task that was registered automatically for one job.

        Such a task only mirrors its job, so it ends when the job does:
        ``done`` when the job finished (a pull request is recorded when
        there is one, and isn't required), ``rejected`` when it failed, was
        stopped or left no trace of how it ended. Returns ``None``, and
        changes nothing, for a task somebody has taken over: one without
        the tag, one asked for by the owner, or one that has moved past
        ``building``.
        """
        if outcome not in TERMINAL_STATES:
            raise TaskStoreError(f"job_close outcome must be done or rejected, not {outcome!r}")
        ts = now or _utc_now_iso()
        with self._locked():
            record = self.load(task_id)
            if (
                JOB_TAG not in record.tags
                or REQUEST_TAG in record.tags
                or record.status not in JOB_OPEN_STATES
            ):
                return None
            prior = record.status
            record.status = outcome
            record.updated = ts
            if merge_ref:
                record.merge_ref = merge_ref
            self._atomic_write_text(
                self._task_dir(task_id) / "task.yaml",
                self._yaml_dump(record.to_yaml_dict()),
            )
            entry: dict[str, Any] = {
                "ts": ts, "from": prior, "to": outcome, "actor": actor,
                "reason": reason, "action": "job_close",
            }
            if merge_ref:
                entry["merge_ref"] = merge_ref
            self._append_transition(task_id, entry)
            self._rewrite_index_replacing(record)
        return record

    # ------------------------------------------------------------------
    # What the owner asked for (tag :data:`REQUEST_TAG`)

    def request_note(
        self, task_id: str, fields: Mapping[str, Any], *, now: Optional[str] = None
    ) -> None:
        """Append one row to the request's ``request.jsonl``: any of
        :data:`REQUEST_FIELDS`. The newest value of a field counts; ``line``
        (progress) and ``job`` add up. The Activity page reads it."""
        unknown = set(fields) - set(REQUEST_FIELDS)
        if unknown:
            raise TaskStoreError(f"unknown request fields: {sorted(unknown)}")
        with self._locked():
            if REQUEST_TAG not in self.load(task_id).tags:
                raise TaskStoreError(f"{task_id} is not a request (no {REQUEST_TAG} tag)")
            path = self._task_dir(task_id) / REQUEST_FILE
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"ts": now or _utc_now_iso(), **fields}, ensure_ascii=False) + "\n")
            _match_parent_owner(path)

    def request_move(
        self,
        task_id: str,
        target: str,
        *,
        reason: Optional[str] = None,
        merge_ref: Optional[str] = None,
        actor: str = "speaking",
    ) -> TaskRecord:
        """Take a request to ``working`` / ``written`` / ``live`` /
        ``dropped`` through whatever states lie between."""
        goal = REQUEST_MOVES.get(target)
        if goal is None:
            raise InvalidState(f"unknown step {target!r}; one of {sorted(REQUEST_MOVES)}")
        record = self.load(task_id)
        if REQUEST_TAG not in record.tags:
            raise TaskStoreError(f"{task_id} is not a request (no {REQUEST_TAG} tag)")
        for status in _path(record.status, goal):
            record = self.update(
                task_id,
                status=status,
                actor=actor,
                reason=reason or f"request: {target}",
                merge_ref=merge_ref if status == goal else None,
                validation_evidence=(reason or "live") if status == "done" else None,
            )
        return record

    def snooze(
        self,
        task_id: str,
        *,
        until: str,
        actor: str = "speaking",
        reason: Optional[str] = None,
        now: Optional[str] = None,
    ) -> TaskRecord:
        """Set ``snooze_until`` on a task without a state transition.

        Snoozing is purely a presentation hint — the WoY renderer hides
        a task until ``until`` has passed, but the SM state doesn't
        change (snoozed drafts stay draft). An audit line lands in
        ``transitions.jsonl`` with ``from`` == ``to`` == the current
        state so the history is still complete.

        ``until`` should be an ISO-8601 string; we don't validate the
        format here (the renderer parses it lazily) but a trailing
        timezone offset or ``Z`` is expected. Setting ``until = ""`` /
        ``None`` clears the snooze.
        """
        ts = now or _utc_now_iso()
        with self._locked():
            record = self.load(task_id)
            if record.status in TERMINAL_STATES:
                raise InvalidTransition(
                    f"cannot snooze terminal task {task_id} "
                    f"(status={record.status!r})"
                )
            record.snooze_until = until or None
            record.updated = ts
            self._atomic_write_text(
                self._task_dir(task_id) / "task.yaml",
                self._yaml_dump(record.to_yaml_dict()),
            )
            audit = {
                "ts": ts,
                "from": record.status,
                "to": record.status,
                "actor": actor,
                "reason": reason or (f"Snooze until {until}" if until else "Snooze cleared"),
                "action": "snooze",
                "snooze_until": until or None,
            }
            self._append_transition(task_id, audit)
            self._rewrite_index_replacing(record)
        return record

    # ------------------------------------------------------------------
    # Internal — index + validation

    def _previous_status(self, task_id: str) -> Optional[str]:
        """Return the most recent ``to`` from transitions.jsonl, or
        ``None`` if the only entry was the creation row."""
        trans = self.transitions(task_id)
        if len(trans) < 2:
            # First real transition (the initial null→draft is at idx 0,
            # so the previous status is the status BEFORE the call that
            # just appended). The caller has already validated the edge
            # against the record's pre-update status, so we use that.
            if not trans:
                return None
            return trans[-1].get("to")
        return trans[-1].get("to")

    def _check_transition(
        self, current: str, target: str, *, merge_ref: Optional[str]
    ) -> None:
        """Raise :class:`InvalidTransition` if ``current → target``
        isn't an allowed edge."""
        if current in TERMINAL_STATES:
            raise InvalidTransition(
                f"cannot transition out of terminal state {current!r}"
            )
        # Self-merge shortcut: building → done is allowed when a
        # merge_ref is provided. Captures the "I opened a draft
        # PR and merged it myself" path Jason's feedback codified.
        # Handled before the adjacency lookup so the ``--merge-ref``
        # requirement actually fires (otherwise the edge would
        # silently pass when the kwarg is omitted).
        if current == "building" and target == "done":
            if merge_ref:
                return
            raise InvalidTransition(
                "building → done requires --merge-ref (PR or commit URL)"
            )
        allowed = VALID_TRANSITIONS.get(current)
        if allowed is None:
            raise InvalidTransition(
                f"unknown current state {current!r} — has this task been "
                f"migrated to SM v2 yet?"
            )
        if target not in allowed:
            raise InvalidTransition(
                f"{current!r} → {target!r} is not a valid SM v2 edge; "
                f"allowed from {current!r}: {sorted(allowed)}"
            )

    def _append_index(self, record: TaskRecord) -> None:
        """Append a fresh entry to ``index.jsonl``. Called from
        :meth:`create` under the lock."""
        entry = {
            "id": record.id,
            "title": record.title,
            "status": record.status,
            "created": record.created,
            "updated": record.updated,
            "tags": list(record.tags),
        }
        with open(self.index_path, "a") as fh:
            fh.write(json.dumps(entry) + "\n")

    # ------------------------------------------------------------------
    # Reindex / fsck (issue #781)

    def reindex(self, *, dry_run: bool = False) -> ReindexReport:
        """Walk ``task-*/task.yaml`` and rebuild ``index.jsonl`` from
        scratch.

        Rationale: creation/update code paths keep ``index.jsonl`` in
        sync, but out-of-band mutations (hand-edits, migrations, crashed
        wakes, the hand-written task-0001 preamble) leave the index
        trailing reality. #781 observed 608/912 tasks indexed — a ~33%
        miss rate. This routine is the authoritative resync.

        Behaviour:

        * Walks every ``task-NNNN/`` under :attr:`root` and tries to
          load ``task.yaml``. Each successful record contributes one
          index entry with ``id``, ``title``, ``status``, ``actor``,
          ``artifact_type``, ``created``, ``updated``, ``tags``.
        * Malformed / missing ``task.yaml`` is recorded as an error in
          the returned report AND emitted to stderr — never silently
          dropped. Operators decide what to do with the orphan
          directory; this routine does NOT rename or delete anything.
        * ``dry_run=True`` returns the full before/after diff without
          touching ``index.jsonl``.
        * ``dry_run=False`` writes the new index atomically (tempfile
          + ``os.rename`` within the tasks dir) while holding the
          same ``fcntl.flock`` as ``create``/``update`` — concurrent
          CLI calls queue cleanly.
        """
        # Collect current index snapshot under the lock so a concurrent
        # ``update`` can't race us into a stale baseline.
        with self._locked():
            before_entries = list(self.iter_index())
            before_by_id = {e.get("id"): e for e in before_entries if e.get("id")}

            new_entries: list[dict[str, Any]] = []
            errors: list[dict[str, Any]] = []

            if self.root.is_dir():
                task_dirs = sorted(
                    child
                    for child in self.root.iterdir()
                    if child.is_dir() and _TASK_ID_RE.match(child.name)
                )
            else:
                task_dirs = []

            for task_dir in task_dirs:
                task_id = task_dir.name
                yaml_path = task_dir / "task.yaml"
                if not yaml_path.is_file():
                    errors.append(
                        {
                            "id": task_id,
                            "path": str(yaml_path),
                            "reason": "missing task.yaml",
                        }
                    )
                    continue
                try:
                    data = _parse_yaml_lenient(yaml_path.read_text())
                    record = _record_from_dict(data)
                except Exception as exc:  # noqa: BLE001 — surface every failure
                    errors.append(
                        {
                            "id": task_id,
                            "path": str(yaml_path),
                            "reason": f"malformed task.yaml: {exc}",
                        }
                    )
                    continue
                new_entries.append(_index_entry_from_record(record))

            # Diff vs. prior index for the dry-run report.
            new_by_id = {e["id"]: e for e in new_entries}
            added_ids = sorted(set(new_by_id) - set(before_by_id))
            removed_ids = sorted(set(before_by_id) - set(new_by_id))
            changed_ids: list[str] = []
            for tid in sorted(set(before_by_id) & set(new_by_id)):
                if before_by_id[tid] != new_by_id[tid]:
                    changed_ids.append(tid)

            report = ReindexReport(
                scanned=len(task_dirs),
                written=len(new_entries),
                errors=errors,
                added=added_ids,
                removed=removed_ids,
                changed=changed_ids,
                before_count=len(before_entries),
                after_count=len(new_entries),
                dry_run=dry_run,
            )

            if not dry_run:
                body = (
                    "\n".join(json.dumps(e) for e in new_entries) + "\n"
                    if new_entries
                    else ""
                )
                self._atomic_write_text(self.index_path, body)

        return report

    def _rewrite_index_replacing(self, record: TaskRecord) -> None:
        """Re-emit index.jsonl with ``record``'s entry refreshed.

        Other entries pass through untouched. If ``record.id`` isn't
        present, append it (defensive — shouldn't happen since
        ``create`` always appends).
        """
        entries: list[dict[str, Any]] = list(self.iter_index())
        new_entry = {
            "id": record.id,
            "title": record.title,
            "status": record.status,
            "created": record.created,
            "updated": record.updated,
            "tags": list(record.tags),
        }
        replaced = False
        for i, entry in enumerate(entries):
            if entry.get("id") == record.id:
                entries[i] = new_entry
                replaced = True
                break
        if not replaced:
            entries.append(new_entry)
        body = "\n".join(json.dumps(e) for e in entries) + "\n"
        self._atomic_write_text(self.index_path, body)


# ---------------------------------------------------------------------------
# YAML helpers


def _record_from_dict(data: Mapping[str, Any]) -> TaskRecord:
    """Build a :class:`TaskRecord` from a parsed task.yaml dict.

    Unknown keys land in ``extra`` so we round-trip them on update.

    WoY fields (``kind`` / ``verb`` / ``target`` / ``context`` /
    ``external`` / ``snooze_until``) read through to their typed
    slots when present; absent → ``None``. ``external`` is coerced
    through Python's truthiness (YAML gives us real ``bool`` /
    ``None``, but a hand-written ``"true"`` string also parses).
    """
    known = {
        "id",
        "title",
        "status",
        "created",
        "updated",
        "actor",
        "artifact_type",
        "source",
        "tags",
        "artifact_ref",
        "merge_ref",
        "kind",
        "verb",
        "target",
        "context",
        "external",
        "snooze_until",
        "chip_set",
    }
    extra = {k: v for k, v in data.items() if k not in known}

    def _opt_str(key: str) -> Optional[str]:
        v = data.get(key)
        return None if v is None else str(v)

    external_raw = data.get("external")
    if external_raw is None:
        external_val: Optional[bool] = None
    elif isinstance(external_raw, bool):
        external_val = external_raw
    else:
        external_val = str(external_raw).strip().lower() in {"1", "true", "yes", "y"}

    return TaskRecord(
        id=str(data["id"]),
        title=str(data.get("title", "")),
        status=str(data.get("status", "draft")),
        created=str(data.get("created", "")),
        updated=str(data.get("updated", "")),
        actor=str(data.get("actor", "speaking")),
        artifact_type=str(data.get("artifact_type", "code")),
        source=str(data.get("source", "speaking")),
        tags=list(data.get("tags") or []),
        artifact_ref=data.get("artifact_ref"),
        merge_ref=data.get("merge_ref"),
        kind=_opt_str("kind"),
        verb=_opt_str("verb"),
        target=_opt_str("target"),
        context=_opt_str("context"),
        external=external_val,
        snooze_until=_opt_str("snooze_until"),
        chip_set=_opt_str("chip_set"),
        extra=extra,
    )


def _parse_yaml_lenient(text: str) -> dict[str, Any]:
    """Parse a small YAML document.

    Tries PyYAML first. Falls back to a tiny key:value parser that
    handles the subset used by task-0001 (strings, simple lists,
    quoted scalars). The fallback exists so the CLI can run in
    minimal environments without yaml installed — but the runtime
    always has it (it's a hard dep).
    """
    try:
        import yaml as _yaml

        data = _yaml.safe_load(text)
        if not isinstance(data, dict):
            raise TaskStoreError("task.yaml must be a YAML mapping")
        return data
    except ImportError:  # pragma: no cover
        return _yaml_parse_fallback(text)


def _yaml_parse_fallback(text: str) -> dict[str, Any]:
    """Last-resort YAML parser for environments without pyyaml."""
    out: dict[str, Any] = {}
    for line in text.splitlines():
        line = line.rstrip()
        if not line or line.startswith("#"):
            continue
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if value.startswith("[") and value.endswith("]"):
            inner = value[1:-1]
            items = [
                p.strip().strip('"').strip("'") for p in inner.split(",") if p.strip()
            ]
            out[key] = items
        else:
            out[key] = value
    return out


def _yaml_dump_fallback(data: Mapping[str, Any]) -> str:  # pragma: no cover
    """Last-resort YAML emitter for environments without pyyaml."""
    lines: list[str] = []
    for k, v in data.items():
        if isinstance(v, list):
            inner = ", ".join(json.dumps(item) for item in v)
            lines.append(f"{k}: [{inner}]")
        elif isinstance(v, str):
            lines.append(f"{k}: {json.dumps(v)}")
        else:
            lines.append(f"{k}: {v}")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Default-root resolution


def default_root() -> pathlib.Path:
    """Resolve the default ``inner/tasks/`` directory.

    Priority:

    1. ``TASKS_DIR`` env var.
    2. ``ALICE_MIND_DIR/inner/tasks`` if ``ALICE_MIND_DIR`` is set.
    3. ``~/alice-mind/inner/tasks`` — the canonical container path.

    The CLI surfaces ``--root`` to override at invocation time; this
    function is the fallback when nothing's specified.
    """
    if "TASKS_DIR" in os.environ:
        return pathlib.Path(os.environ["TASKS_DIR"])
    if "ALICE_MIND_DIR" in os.environ:
        return pathlib.Path(os.environ["ALICE_MIND_DIR"]) / "inner" / "tasks"
    return pathlib.Path.home() / "alice-mind" / "inner" / "tasks"
