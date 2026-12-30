"""Memory worker — one cadence tick.

Mirrors the structure of :mod:`alice_thinking.wake` (the generative
hemisphere) so operators reading either entry point see the same
shape: argparse, config overrides, :class:`EventLogger`, one body
of work, structured exit code. Phase 1 only wires the bookkeeping
loop — Stage B/C/D bodies land in phases 2–4.

What this entry point does:

1. Touch the liveness probe so the container HEALTHCHECK sees a
   fresh mtime (same pattern as thinking's wake — see
   ``sandbox/Dockerfile`` HEALTHCHECK comment).
2. Load ``memory_worker.*`` overrides from ``alice.config.json``.
3. Replay the write-ahead journal so any in-flight mutation from a
   crashed prior wake is verified or skipped before new work runs.
4. File the new notes (Stage B), before anything that costs time, then the
   thalamus intake.
5. Read the vault once (:mod:`.vault_index`) and give that to all that
   follows: corrections, Stage C, Stage D.
6. SM v2 task-index reindex (issue #781 — the task index drifts whenever
   ``task.yaml`` is written out-of-band; this wake rebuilds the index on a
   2h sub-cadence, configurable via
   ``memory_worker.task_reindex_interval_seconds``).
7. Emit ``memory_worker_heartbeat`` and touch :data:`COMPLETE_FILENAME`:
   a whole run went through. :mod:`alice_thinking.memory_worker_stall`
   says so when that hasn't happened for two hours.

After each step there is a ``memory_worker_stage`` event with how long it
took and what comes ``next``: if a run is stuck or killed, the last one
in the log names the step.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
import time
from typing import Any, Callable, Optional

from core.events import EventLogger

from . import (
    correction_cascade as cascade_mod,
    correction_cascade_auto_propagate as autoprop_mod,
    journal,
    stage_b,
    stage_c,
    stage_d,
    thalamus,
    vault_index,
)

# ``task reindex`` is run from this wake on a slower sub-cadence than
# the main 30-min loop (default every 2h). The reindex is cheap (<1s
# for ~900 tasks on local disk per #781 smoke test) but there's no
# gain from running it every tick — the store only drifts when a
# writer bypasses :mod:`alice_forge.task_store`. See issue #781.
TASK_REINDEX_INTERVAL_SECONDS_DEFAULT = 2 * 60 * 60  # 2h
TASK_REINDEX_STAMP_FILENAME = "task-reindex-last-ran"


DEFAULT_MIND = pathlib.Path("/home/alice/alice-mind")
DEFAULT_LOG = pathlib.Path("/state/worker/memory-worker.log")
DEFAULT_STATE_DIR = pathlib.Path("/state/worker")
DEFAULT_CADENCE_MINUTES = 30

#: In the state dir, touched when a run has come to its end. The liveness file only says that one began.
COMPLETE_FILENAME = "memory-worker-complete"
DEFAULT_JOURNAL_PATH = pathlib.Path(
    "/home/alice/alice-mind/inner/state/memory-worker-journal.jsonl"
)
DEFAULT_STAGE_D_MODEL = "local"
DEFAULT_STAGE_D_API_TIER_ENABLED = False


#: Liveness file the container HEALTHCHECK probes for memory-worker
#: wedges. Same pattern as
#: :data:`alice_thinking.wake.THINKING_LIVENESS_PATH`: touched at
#: the start of each tick, BEFORE any vault reads, so a wake stuck
#: in journal replay shows up as a stuck mtime in the supervisor's
#: staleness window. The HEALTHCHECK wiring lands when the
#: memory-worker service is added to ``sandbox/Dockerfile``'s probe
#: in a follow-up; for now the file is written so the wiring is a
#: pure additive change in that PR.
MEMORY_WORKER_LIVENESS_PATH = pathlib.Path("/state/worker/memory-worker-alive")


def _touch_liveness(path: pathlib.Path) -> None:
    """Touch the liveness file. Swallows FileNotFoundError only.

    Extracted as a function so the unit test can pass a tmp_path
    override. Other OSErrors (PermissionError, read-only FS, etc.)
    are NOT swallowed — those are real failures we want surfaced.
    """
    try:
        path.touch()
    except FileNotFoundError:
        pass


def _load_config(mind: pathlib.Path) -> dict[str, Any]:
    """Pull ``memory_worker.*`` from ``alice.config.json``.

    Returns ``{}`` (so callers get module defaults) when the file
    is missing, unreadable, or doesn't contain a
    ``memory_worker`` block.
    """
    cfg_path = mind / "config" / "alice.config.json"
    if not cfg_path.is_file():
        return {}
    try:
        blob = json.loads(cfg_path.read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    section = (blob or {}).get("memory_worker") or {}
    return section if isinstance(section, dict) else {}


def _resolve_journal_path(cfg: dict[str, Any]) -> pathlib.Path:
    """Resolve the journal path, expanding ``~`` if present.

    Config-provided strings are user-edited and routinely contain a
    leading ``~`` — expand it here rather than at every call site.
    """
    raw = cfg.get("journal_path") or str(DEFAULT_JOURNAL_PATH)
    return pathlib.Path(str(raw)).expanduser()


class _Steps:
    """Runs the steps of one wake. One that raises is noted, and the next has its turn."""

    ORDER = ("replay", "stage_b", "thalamus", "read_vault", "corrections", "stage_c", "stage_d", "task_reindex")

    def __init__(self, emitter: EventLogger) -> None:
        self._emitter = emitter
        self._began = time.monotonic()
        self.errors: dict[str, Optional[str]] = {}

    def run(self, name: str, do: Callable[[], Any], otherwise: Callable[[str], Any]) -> Any:
        began = time.monotonic()
        error: Optional[str] = None
        try:
            out = do()
        except Exception as exc:  # noqa: BLE001 — telemetry-only path
            error = f"{type(exc).__name__}: {exc}"
            out = otherwise(error)
        self.errors[name] = error
        after = self.ORDER[self.ORDER.index(name) + 1:]
        self._emitter.emit(
            "memory_worker_stage", stage=name, seconds=round(time.monotonic() - began, 2),
            next=after[0] if after else "heartbeat", error=error,
        )
        return out

    @property
    def seconds(self) -> float:
        return round(time.monotonic() - self._began, 2)


def main() -> int:
    # Liveness heartbeat — fires BEFORE argparse / config / replay.
    # Same rationale as :func:`alice_thinking.wake.main`: a wake
    # that dies before this line is caught by the HEALTHCHECK
    # staleness window; a wake that hangs in replay later gets one
    # more chance on the next cadence tick.
    _touch_liveness(MEMORY_WORKER_LIVENESS_PATH)

    parser = argparse.ArgumentParser(
        description="One memory-worker cadence tick (Phase 1 scaffold)."
    )
    parser.add_argument("--mind", default=str(DEFAULT_MIND), help="alice-mind path")
    parser.add_argument("--log", default=str(DEFAULT_LOG), help="event log path")
    parser.add_argument(
        "--state-dir",
        default=str(DEFAULT_STATE_DIR),
        help="Worker state dir (must be writable).",
    )
    parser.add_argument(
        "--journal",
        default=None,
        help=(
            "Override the journal path. Defaults to "
            "memory_worker.journal_path in alice.config.json, "
            "falling back to ~/alice-mind/inner/state/"
            "memory-worker-journal.jsonl."
        ),
    )
    parser.add_argument(
        "--echo", action="store_true", help="also echo events to stderr"
    )
    args = parser.parse_args()

    mind = pathlib.Path(args.mind)
    cfg = _load_config(mind)

    # Disabled-in-config short-circuit. Same shape as the
    # ``github_watcher.enabled`` gate Speaking honors — operators
    # can pin the service to a no-op without removing the s6 unit.
    if cfg.get("enabled", True) is False:
        # No event, no work — let the supervisor's next tick decide
        # whether config has changed.
        return 0

    journal_path = (
        pathlib.Path(args.journal).expanduser()
        if args.journal
        else _resolve_journal_path(cfg)
    )

    emitter = EventLogger(pathlib.Path(args.log), echo=args.echo)

    # Phase 3: register Stage C verifiers BEFORE replay so any
    # pending atomize/archive/dedupe-merge/orphan-link entries from a
    # crashed prior wake can be validated against the live vault
    # state. Without this, replay falls back to the Phase 1 stubs and
    # marks every Stage C op ``skipped``.
    stage_c.register_verifiers(mind)
    # Phase 4: same wiring for Stage D's ``recombination`` op — replay
    # confirms the synthesis file landed AND the audit row exists
    # before marking the journal entry committed.
    stage_d.register_verifiers(mind)

    # Issue #853: a raise from any of these used to kill the whole wake.
    steps = _Steps(emitter)

    # Any in-flight mutation from a crashed prior wake is verified or
    # skipped before new work runs.
    report = steps.run("replay", lambda: journal.replay(journal_path), lambda _e: journal.ReplayReport())

    # Phase 2: Stage B inbox drain. Deterministic routing; no LLM
    # calls. Each note's vault write + journal commit must succeed
    # before the note is atomic-renamed into ``.consumed/`` — a
    # writer raising leaves the note in the inbox for the next
    # tick's retry. Stage B operates on ``mind`` directly (the
    # vault root), not on ``--state-dir``.
    drain = steps.run(
        "stage_b", lambda: stage_b.run(mind, journal_path=journal_path), lambda _e: stage_b.DrainReport(errors=1)
    )

    # Phase 2b: Thalamus intake drain. Same 30-min cadence as the
    # inner/notes drain above. Applies the coalescing / aggregation
    # rules from the thalamus relay design to
    # ``inner/thalamus/intake/`` and produces filtered/dropped
    # decisions in the sibling directories. No-op when the thalamus
    # directory tree is absent (deployments that haven't rolled out
    # the Phase 1 scaffold yet). See
    # ``research/2026-06-02-thalamus-relay-layer.md`` §2.4 and
    # ``research/2026-08-07-agent-home-automation-integration-architecture.md`` §2.2.
    thalamus_report = steps.run("thalamus", lambda: thalamus.run(mind), lambda _e: thalamus.ThalamusReport(errors=1))

    # From here on the vault as Stage B left it. ``None`` if it couldn't
    # be read: each step then tries for itself.
    index = steps.run("read_vault", lambda: vault_index.VaultIndex(mind / "cortex-memory"), lambda _e: None)

    # Corrections drain on EVERY wake (not gated to Stage C) instead of
    # piling up between nightly Stage C runs: 191 did over 18h before
    # this. Per-file vault locks are acquired inside
    # :func:`autoprop_mod.auto_propagate`. ``trigger="periodic_wake"``
    # makes the source identifiable in events.jsonl; Stage C's own call
    # site keeps the default ``"stage_c"``. Nothing found: no event.
    steps.run("corrections", lambda: _propagate_corrections(mind, index), lambda _e: None)

    # Phase 3: Stage C vault grooming. UNION trigger over structural
    # debt + decay + orphan + broken-link signals; incremental cap
    # per category keeps wake budget bounded.
    groom = steps.run(
        "stage_c", lambda: stage_c.run(mind, journal_path=journal_path, index=index), lambda _e: stage_c.StageCReport()
    )

    # Phase 4: Stage D recombination. Runs after Stage C so any
    # atomize/dedupe that touched a research note this cycle is
    # already reflected in the candidate set's frontmatter timestamps.
    synth = steps.run(
        "stage_d",
        lambda: stage_d.run(mind, journal_path=journal_path, index=index),
        lambda e: stage_d.StageDReport(skipped_reason=f"exception: {e}"),
    )

    # Phase 5: SM v2 task-index fsck / reindex (#781). The task store's
    # ``index.jsonl`` drifts whenever a task.yaml is written by a
    # crashed wake, hand-edited, or migrated — #781 observed a ~33%
    # miss rate on a 912-task store. We rebuild the index on a 2h
    # sub-cadence so the drift never grows into a day-scale backlog
    # without demanding operator attention. See
    # :func:`_maybe_reindex_tasks` for the gate and stamp-file logic.
    state_dir = pathlib.Path(args.state_dir)
    reindex_result = steps.run(
        "task_reindex",
        lambda: _maybe_reindex_tasks(mind=mind, state_dir=state_dir, cfg=cfg),
        lambda e: {"ran": True, "status": "error", "error": e},
    )

    # Phases 6/7/8 (state_db derive, sm_seed, gh_poll) were lifted out
    # of this wake and into the dedicated ``alice-gh-poll`` s6 service
    # (issue #853). They had been running at the end of the wake, so a
    # Stage D decay pre-pass that overran the memory-worker's outer
    # ``timeout --kill-after=60 600`` wrapper SIGKILLed the wake before
    # any of them ran — the status-site Overview went blank because
    # ``derive_runs`` had zero rows. See
    # :mod:`alice_state_db.gh_poll_wake` for the new dispatcher.

    # Heartbeat phase: precedence is the heaviest stage that actually
    # ran (D > C > B). ``stage_d.ran`` is True iff a pair was selected
    # this cycle — null-result outcomes still count, because Stage D
    # *did* think this cycle (it just didn't ship).
    if synth.ran:
        heartbeat_phase = "stage_d"
    elif groom.ran:
        heartbeat_phase = "stage_c"
    else:
        heartbeat_phase = "stage_b"

    emitter.emit(
        "memory_worker_heartbeat",
        phase=heartbeat_phase,
        journal_path=str(journal_path),
        cadence_minutes=int(cfg.get("cadence_minutes", DEFAULT_CADENCE_MINUTES)),
        stage_d_model=str(cfg.get("stage_d_model", DEFAULT_STAGE_D_MODEL)),
        stage_d_api_tier_enabled=bool(
            cfg.get("stage_d_api_tier_enabled", DEFAULT_STAGE_D_API_TIER_ENABLED)
        ),
        **report.to_dict(),
        **{f"stage_b_{k}": v for k, v in drain.to_dict().items()},
        stage_b_error=steps.errors["stage_b"],
        **{f"thalamus_{k}": v for k, v in thalamus_report.to_dict().items()},
        thalamus_error=steps.errors["thalamus"],
        **{f"stage_c_{k}": v for k, v in groom.to_dict().items()},
        stage_c_ran=bool(groom.ran),
        stage_c_error=steps.errors["stage_c"],
        **{f"stage_d_{k}": v for k, v in synth.to_dict().items()},
        stage_d_ran=bool(synth.ran),
        stage_d_error=steps.errors["stage_d"],
        corrections_error=steps.errors["corrections"],
        **{f"task_reindex_{k}": v for k, v in reindex_result.items()},
        seconds=steps.seconds,
    )
    _touch_liveness(state_dir / COMPLETE_FILENAME)

    return 0


def _propagate_corrections(mind: pathlib.Path, index: Optional[vault_index.VaultIndex]) -> None:
    most = stage_c._load_stage_c_config(mind).cap("corrections")
    if not most:
        return
    found = cascade_mod.detect_corrections(mind, index)
    if found.total_unpropagated > 0:
        autoprop_mod.auto_propagate(mind, found, trigger="periodic_wake", index=index, max_notes=most)


def _maybe_reindex_tasks(
    *,
    mind: pathlib.Path,
    state_dir: pathlib.Path,
    cfg: dict[str, Any],
) -> dict[str, Any]:
    """Run ``task reindex`` on a slow sub-cadence from the memory-worker.

    Gated by a stamp file at ``state_dir / TASK_REINDEX_STAMP_FILENAME``;
    the interval defaults to
    :data:`TASK_REINDEX_INTERVAL_SECONDS_DEFAULT` but can be overridden
    via ``memory_worker.task_reindex_interval_seconds`` in
    ``alice.config.json``. Setting the override to ``0`` or a negative
    number disables the hook entirely (the stamp is never written and
    the status in the heartbeat is ``"disabled"``).

    Returned dict is flattened into the heartbeat event with a
    ``task_reindex_`` prefix so operators can grep for it in
    events.jsonl without decoding a nested blob.
    """
    interval = int(
        cfg.get(
            "task_reindex_interval_seconds",
            TASK_REINDEX_INTERVAL_SECONDS_DEFAULT,
        )
    )
    if interval <= 0:
        return {"ran": False, "status": "disabled"}

    stamp_path = state_dir / TASK_REINDEX_STAMP_FILENAME
    now = time.time()
    if stamp_path.is_file():
        try:
            last = stamp_path.stat().st_mtime
        except OSError:
            last = 0.0
        if now - last < interval:
            return {
                "ran": False,
                "status": "throttled",
                "seconds_until_due": int(interval - (now - last)),
            }

    # Import late so a broken task store can't wedge the memory-worker
    # service startup — a reindex failure is contained to this phase.
    try:
        from alice_forge.task_store import TaskStore

        tasks_dir = mind / "inner" / "tasks"
        store = TaskStore(tasks_dir)
        report = store.reindex()
    except Exception as exc:  # noqa: BLE001 — never kill the wake
        return {
            "ran": True,
            "status": "error",
            "error": f"{type(exc).__name__}: {exc}",
        }

    # Only bump the stamp on a successful run so a throttled interval
    # doesn't suppress the next retry after a transient failure.
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        stamp_path.touch()
    except OSError:
        # Stamp-file write failure is non-fatal — the reindex succeeded
        # and the next tick will retry the stamp. Worst case we reindex
        # on every wake, which is still ~1s of work.
        pass

    return {
        "ran": True,
        "status": "ok" if not report.errors else "errors",
        "scanned": report.scanned,
        "written": report.written,
        "errors": len(report.errors),
        "added": len(report.added),
        "removed": len(report.removed),
        "changed": len(report.changed),
    }


if __name__ == "__main__":
    sys.exit(main())
