"""Structured worker-report contract for background sub-agent dispatches.

Shape adopted from Jason's self-directed-agents test-to-completion kit
(https://github.com/jcronq/self-directed-agents). Four pieces live
here:

* :data:`WORKER_REPORT_PREAMBLE` — the instructions block the daemon
  prepends to every background sub-agent dispatch. Carries the
  "read PROJECT_PROFILE.md first" directive, the baseline-counts /
  reproduce-before-fix clauses (with the sub-30-LOC tactical carve-out
  per ``feedback_sm_tactical_threshold``), and the REQUIRED-REPORT
  trailing JSON schema the worker must emit at the end of its run.
* :func:`wrap_instructions` — prepend the preamble onto the raw
  instructions text the caller passed to the dispatch tool.
* :func:`parse_worker_report` / :func:`validate_worker_report` —
  extract the trailing JSON block from the worker's final text and
  check it against the required-field matrix (keyed on
  ``kind: code | config | research``).
* :func:`write_pending_verify_note` — drop a fleeting note into
  ``inner/notes/`` tagged ``pending-verify`` when the report is
  missing / invalid so Speaking's next turn can triage.

The preamble is intentionally textual-only — no templating, no
placeholders — so a worker reading the rendered prompt can see
exactly what it owes back. If the shape ever needs to drift per
dispatch (e.g. research-only tasks that genuinely can't produce a
commit SHA), the ``kind`` field in the trailing JSON is the escape
hatch rather than a conditional preamble.
"""

from __future__ import annotations

import datetime
import json
import logging
import re
from pathlib import Path
from typing import Any, Optional

from core import effort
from core.note_fields import NOBODY_KNOWS, NoteFields


log = logging.getLogger("alice_speaking.worker_report")


# Sub-30-LOC code / sub-15-LOC config diffs are tactical per
# ``feedback_sm_tactical_threshold``; the worker is permitted to skip
# the baseline capture when the diff fits inside those bounds. The
# full-suite-after gate still applies — tactical != "no tests."
TACTICAL_CODE_LOC_THRESHOLD = 30
TACTICAL_CONFIG_LOC_THRESHOLD = 15


WORKER_REPORT_PREAMBLE = f"""\
# Worker protocol — read before starting

FIRST: read `PROJECT_PROFILE.md` at the top of the repo you're
working in. It tells you how to run tests, where the daemon lives,
how to deploy, which ports are in use, and which invariants are
non-negotiable. If the file does not exist, write a one-sentence
note at the end of your report flagging the gap and proceed with
best judgement.

## Baseline counts

These two paragraphs are for the levels Solid and Autonomous (your
level is under "Effort level" below). At Spike and Prototype the tests
your level asks for are enough: put their counts, and what you tried
yourself, into `live_verified`, and set `baseline_suite` and
`full_suite_after` to null unless you ran the whole suite.

Before changing code, run the test suite and record the pass / fail
/ errors / skipped counts as `baseline_suite` in the REQUIRED-REPORT
block below. The acceptance gate is `full_suite_after.failed == 0`
AND `full_suite_after.errors == 0`.

Tactical carve-out: for diffs under {TACTICAL_CODE_LOC_THRESHOLD}
LOC of code (or under {TACTICAL_CONFIG_LOC_THRESHOLD} LOC of config)
you may skip the baseline capture — but the full-suite-after gate
still applies. Set `baseline_suite: null` and note the LOC count in
`lessons` so the skip is auditable.

## Reproduce before fix

If you're fixing a live-site finding (a bug observed in prod / smoke
/ a dispatched turn in the logs), reproduce it first with a failing
test or a captured log line. Cite that artifact in your report
(path or log excerpt) before writing the fix. "I ran the code and
it fixed itself" is not evidence; a red test turning green is.

## Something Jason has to look at

A pull request is never his to review. If he must see, hear, play or
decide something, put it on his review list with
`/home/alice/alice/bin/status-review add` (`--help` has the rules): a
page with a plain summary, the thing itself, and buttons to answer. Only
for what really needs him.

A link you give him, there or in any message, must work away from home.
Send a review page's address exactly as the command prints it. Never send
a private network address (10.x, 192.168.x, a .local name): use the public
one, or attach the thing itself.

## You tried an AI model

Whoever tries, compares, adopts or drops an AI model (any kind: chat,
picture, voice, sound…) records it before finishing, with the evidence:
`/home/alice/alice/bin/model-note add|update <model> …` (`--help`).
Measured speed with its settings, what it did well, where it failed, what
it was compared with. An adult or uncensored model gets `--private`.

## You printed or found a key

Printed a key or password, or found one where it doesn't belong? Mark it
in the same turn, never with the key in the sentence:
`/home/alice/alice/bin/alice-secret mark <service> yellow --why "…"`.
Yellow: it stayed inside our own systems, so your own slips are yellow.
Red (needs `--who`): it got out, or somebody who shouldn't have it has
read it. A logged key is not red unless that log has leaked or somebody
else has accessed it.

## REQUIRED-REPORT (trailing JSON block)

End your final assistant message with a single fenced JSON block
tagged ``json`` carrying exactly this shape. Nothing else may follow
it. Non-code tasks (research, config-only) can omit `commit_sha` /
`pr_url` / suite counts; `kind` keys the enforcement.

```json
{{
  "kind": "code",
  "effort": "Solid",
  "branch": "feat/example-branch",
  "commit_sha": "0123456789abcdef...",
  "pr_url": "https://github.com/jcronq/alice/pull/123",
  "baseline_suite": {{
    "passed": 0, "failed": 0, "errors": 0, "skipped": 0
  }},
  "full_suite_after": {{
    "passed": 0, "failed": 0, "errors": 0, "skipped": 0
  }},
  "live_verified": "URL or filesystem path + what was checked",
  "amendments_addressed": ["one amendment per entry"],
  "unresolved": ["anything you didn't finish or had to defer"],
  "lessons": ["one sentence per lesson worth preserving"]
}}
```

Allowed `kind` values: `code` (required: `effort`, `commit_sha`, and
from Solid on `full_suite_after`), `config` (required: `commit_sha`,
`full_suite_after`), `research` (no `commit_sha` / suite counts
required — `live_verified` points to the vault path you wrote).

`effort` is the level you worked at: Spike, Prototype, Solid or
Autonomous; "none" if you only looked something up.

If a required field genuinely does not apply, write `null` and
explain in `lessons`. Do NOT invent values — the parent turn checks
the report and will surface a pending-verify note if it looks
synthesised.
"""


# ---------------------------------------------------------------------------
# Instructions wrapper


def wrap_instructions(instructions: str) -> str:
    """Prepend :data:`WORKER_REPORT_PREAMBLE` and the rules of the effort
    level the instructions name (:mod:`core.effort`) to the
    caller-supplied sub-agent instructions.

    The preamble is deliberately prepended (not appended) so the
    worker reads the protocol before it reads the task. Idempotent on
    the exact preamble string so a caller that already wrapped doesn't
    double it.
    """
    text = instructions or ""
    if WORKER_REPORT_PREAMBLE in text:
        return text
    rules = effort.rules_for(effort.named_in(text))
    return f"{WORKER_REPORT_PREAMBLE}\n\n{rules}\n\n---\n\n{text}"


def effort_line(asked: Optional[effort.Level], report: Optional[dict[str, Any]]) -> str:
    """For the completion message: the level a worker had, by its brief and by its report."""
    said = effort.in_report((report or {}).get("effort"))
    if asked is None:
        if said is None:
            return "Effort: no level named."
        return f"Effort: {said.name}, assumed by the worker: the brief named none."
    if said is None:
        return f"Effort: {asked.name}, as briefed. Its report names none."
    if said is not asked:
        return f"Effort: {said.name}, but the brief said {asked.name}."
    return f"Effort: {asked.name}."


# ---------------------------------------------------------------------------
# Trailing JSON block parsing


# Opening-fence marker. We anchor to the LAST occurrence (via
# ``rfind`` in :func:`parse_worker_report`) rather than a regex with
# ``\Z``, because ``.*?`` would still backtrack to the EARLIEST
# opening fence and swallow interstitial content when the worker
# quoted an intermediate ``json`` sample.
_JSON_FENCE_OPEN = "```json"
_JSON_FENCE_CLOSE = "```"


def parse_worker_report(text: str) -> Optional[dict[str, Any]]:
    """Extract the trailing ``json`` fenced block from ``text`` and
    return it as a dict. Returns ``None`` if no block is present or
    the block isn't valid JSON.

    We intentionally only look at the LAST fenced block. A worker that
    emits an intermediate JSON code sample (quoting a payload from the
    issue, for example) still has to put the actual report at the end.
    """
    if not text:
        return None
    stripped = text.rstrip()
    open_idx = stripped.rfind(_JSON_FENCE_OPEN)
    if open_idx == -1:
        return None
    # Body starts after the first newline following the fence tag so
    # we tolerate ``\n`` or ``\r\n`` between the fence and the JSON.
    body_start = stripped.find("\n", open_idx + len(_JSON_FENCE_OPEN))
    if body_start == -1:
        return None
    body_start += 1
    close_idx = stripped.rfind(_JSON_FENCE_CLOSE)
    if close_idx <= body_start:
        return None
    body = stripped[body_start:close_idx].strip()
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    return parsed


# Required fields per ``kind``. Keyed by the ``kind`` value in the
# report; the empty-string / unknown-kind case falls through to the
# strictest shape (code) so a worker that forgot to set ``kind``
# gets the most informative error list.
#
# Substitution rule for ``kind='config'``: host-only config work
# (systemd units on aimax1, llama-server services, ollama pulls,
# sandbox YAML edits inside the container) legitimately has no git
# repo + no test suite. For those reports, a non-trivial
# ``live_verified`` claim substitutes for a missing ``commit_sha``
# and/or ``full_suite_after`` — see ``_CONFIG_LIVE_VERIFIED_SUBSTITUTE``
# and ``feedback_report_check_schema_overfits_to_code`` for the
# recurring false-positive this closes. Only ``kind='config'`` gets
# the substitution; ``code`` still requires a commit + test counts,
# and ``research`` already requires ``live_verified`` directly.
_REQUIRED_FIELDS: dict[str, tuple[str, ...]] = {
    "code": ("commit_sha", "full_suite_after"),
    "config": ("commit_sha", "full_suite_after"),
    "research": ("live_verified",),
}


# Fields whose absence a sufficiently-specific ``live_verified``
# claim is allowed to cover when ``kind='config'``. Keep the set
# small and explicit — expanding the substitution surface is a
# schema change, not a config knob.
_CONFIG_LIVE_VERIFIED_SUBSTITUTE: frozenset[str] = frozenset(
    {"commit_sha", "full_suite_after"}
)


# Minimum character count for the substitute ``live_verified`` claim.
# The bar is "specific enough to be actionable during triage" — a
# bare ``"ok"`` / ``"done"`` does not qualify. 20 chars is enough
# for a path + what-was-checked phrase ("ssh aimax1 systemctl status
# llama-qwen4") without being so tight a real verification string
# fails it.
_LIVE_VERIFIED_MIN_CHARS = 20


_SUITE_SUBFIELDS: tuple[str, ...] = ("passed", "failed", "errors", "skipped")


def validate_worker_report(report: dict[str, Any], *, asked: Optional[effort.Level] = None) -> list[str]:
    """Return a list of human-readable validation issues against
    :func:`parse_worker_report`'s output. Empty list == report is
    acceptable for its declared ``kind``.

    Enforcement is intentionally lenient: it demands the structural
    shape ("if you said code, I need commit_sha + full_suite_after")
    but does not police the content ("is this SHA real on origin?").
    Live correctness is a Speaking-side triage decision; the parser
    only guards against workers that said "done" without evidence.

    ``kind='config'`` carve-out: when the report's ``live_verified``
    string is >= ``_LIVE_VERIFIED_MIN_CHARS`` of non-whitespace
    content, a missing ``commit_sha`` and/or ``full_suite_after``
    is accepted on the grounds that host-only config work has no
    git + no test suite to point at. See the
    ``_CONFIG_LIVE_VERIFIED_SUBSTITUTE`` block above.

    ``asked``: the effort level the brief named. Below Solid no full
    suite is asked for, so there such a ``live_verified`` stands in for
    it. The higher of ``asked`` and the report's own level counts.
    """
    issues: list[str] = []
    kind = report.get("kind")
    if kind not in _REQUIRED_FIELDS:
        issues.append(
            f"kind must be one of {sorted(_REQUIRED_FIELDS)}; got {kind!r}"
        )
        required = _REQUIRED_FIELDS["code"]
    else:
        required = _REQUIRED_FIELDS[kind]

    live_verified_raw = report.get("live_verified")
    live_verified_text = (
        live_verified_raw.strip()
        if isinstance(live_verified_raw, str)
        else ""
    )
    config_substitute_active = (
        kind == "config"
        and len(live_verified_text) >= _LIVE_VERIFIED_MIN_CHARS
    )

    levels = [x for x in (asked, effort.in_report(report.get("effort"))) if x is not None]
    if not levels and kind == "code":
        issues.append("effort is required for kind='code': the level it was built at")
    no_suite_needed = (
        bool(levels)
        and max(x.number for x in levels) < effort.SOLID.number
        and len(live_verified_text) >= _LIVE_VERIFIED_MIN_CHARS
    )

    for field in required:
        value = report.get(field)
        if value is None and field == "full_suite_after" and no_suite_needed:
            continue
        if value in (None, "", [], {}):
            if (
                config_substitute_active
                and field in _CONFIG_LIVE_VERIFIED_SUBSTITUTE
            ):
                continue
            issues.append(f"{field} is required for kind={kind!r} but is empty")

    # Suite-shape checks apply whenever the field is present AND the
    # kind actually requires it. A worker that explicitly set a
    # research kind can omit suites entirely; a code/config kind with
    # a malformed suite block is a real error.
    for field in ("baseline_suite", "full_suite_after"):
        suite = report.get(field)
        if suite is None:
            continue
        if not isinstance(suite, dict):
            issues.append(f"{field} must be an object; got {type(suite).__name__}")
            continue
        for sub in _SUITE_SUBFIELDS:
            if sub not in suite:
                issues.append(f"{field}.{sub} is missing")
            elif not isinstance(suite[sub], int):
                issues.append(
                    f"{field}.{sub} must be an integer; "
                    f"got {type(suite[sub]).__name__}"
                )

    return issues


# ---------------------------------------------------------------------------
# Done-without-evidence heuristic (optional second-tier check)
#
# This fires when the structured parse already succeeded OR failed —
# it's a prose-level sanity check for workers that claim completion
# without providing a commit / PR / test counts. The matcher is kept
# here (not in a separate module) so a single place owns the
# "did the worker provide evidence of what it says it did" question.


_CLAIM_DONE_RE = re.compile(
    r"\b(done|merged|fixed|complete|completed|landed)\b",
    re.IGNORECASE,
)


_EVIDENCE_RE = re.compile(
    r"(?:"
    r"commit\s+[0-9a-f]{7,40}"
    r"|PR\s*#\d+"
    r"|pr_url"
    r"|full_suite_after"
    r"|tests?.{0,20}(\d+).{0,20}(pass|green)"
    r")",
    re.IGNORECASE,
)


def looks_like_done_without_evidence(text: str) -> bool:
    """Return True when the worker's final text claims completion
    (``done`` / ``merged`` / ``fixed`` / ``complete``) but doesn't
    cite a commit SHA, PR number, structured report field, or
    passing-test count.

    Used as a secondary check after :func:`validate_worker_report`.
    Separated into its own function so the Stop-evidence tightening
    (self-directed-agents item 3) can be toggled independently of
    the primary structured-report contract.
    """
    if not text:
        return False
    if _CLAIM_DONE_RE.search(text) is None:
        return False
    if _EVIDENCE_RE.search(text) is not None:
        return False
    return True


# ---------------------------------------------------------------------------
# pending-verify note


def _slugify(s: str, max_len: int = 40) -> str:
    s = (s or "").strip().lower()
    s = re.sub(r"[^a-z0-9]+", "-", s)
    s = s.strip("-")
    return (s or "untitled")[:max_len]


def _stamp_utc() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d-%H%M%S")


def write_pending_verify_note(
    mind_dir: Path,
    *,
    handle: str,
    description: str,
    reasons: list[str],
    result_excerpt: str,
    noted: NoteFields = NOBODY_KNOWS,
) -> Optional[Path]:
    """Drop a fleeting note into ``mind_dir/inner/notes/`` tagged
    ``pending-verify`` so Speaking's next turn can triage.

    Mirrors :func:`alice_speaking.tools.inner.append_note` frontmatter
    shape (surface_dedup / gh-watcher metadata extraction depend on
    it). Returns the note path, or ``None`` if the write failed —
    callers should log but not raise, because losing a pending-verify
    note mustn't crash the completion-event handler.
    """
    if mind_dir is None:
        return None
    try:
        notes_dir = mind_dir / "inner" / "notes"
        notes_dir.mkdir(parents=True, exist_ok=True)
        slug = _slugify(f"pending-verify-{handle}-{description}")
        path = notes_dir / f"{_stamp_utc()}-{slug}.md"
        created = (
            datetime.datetime.now().astimezone().isoformat(timespec="seconds")
        )
        title = f"pending-verify: {description}".replace('"', "'")
        header_lines = [
            "---",
            f'title: "{title[:160]}"',
            "tag: pending-verify",
            f"created: {created}",
            *noted.lines().splitlines(),
            "note_type: fleeting",
            "---",
            "",
            f"Background sub-agent `{handle}` returned without a usable "
            f"structured report.",
            "",
            "## Why this fired",
            "",
        ]
        header_lines.extend(f"- {reason}" for reason in reasons)
        truncated = (result_excerpt or "")[:1400].rstrip()
        header_lines.extend(
            [
                "",
                "## Final-text excerpt",
                "",
                "```",
                truncated,
                "```",
                "",
                "Speaking: triage the dispatched work, confirm the actual "
                "state (commit / PR / tests), then resolve this note.",
                "",
            ]
        )
        path.write_text("\n".join(header_lines))
        return path
    except OSError:
        log.exception(
            "write_pending_verify_note: failed to drop note for handle=%s",
            handle,
        )
        return None
