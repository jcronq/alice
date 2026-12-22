"""Tests for ``alice_forge.dispatcher`` — the v0 State Machine dispatcher.

Exercised end-to-end with injectable ``list_issues`` / ``post_comment``
callables in place of the ``gh`` CLI. Covers the v0 contract:

  * empty poll → nothing posted, state unchanged
  * happy path → exactly one comment, issue number added to state
  * dedup on second pass → no duplicate comment
  * trust filter rejects: non-trusted author, missing ``art:*`` label,
    >1 ``sm:*`` label, non-canonical ``sm:*`` label
  * state file caps at 1000 entries — oldest dropped first
"""

from __future__ import annotations

import json
import pathlib
import subprocess

import pytest

from alice_forge import dispatcher as sm


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _enable_dispatcher_dry_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """Bolt the dispatcher's ``gh`` CLI shim off for every test (#803).

    ``alice_forge.dispatcher.gh._run_gh`` is the single choke point every
    ``gh_*`` helper routes through (via ``_dispatch_run_gh`` →
    ``sys.modules["alice_forge.dispatcher"]._run_gh``). When
    :envvar:`ALICE_DISPATCHER_DRY` is ``"1"``, ``_run_gh`` short-
    circuits to ``""`` and the helpers' empty-stdout branches return
    empty results — PR #801 fixed four specific gh_* fixtures that
    were silently missing main.py; this autouse gate catches the
    remaining ~16 that have no autouse coverage (``gh_list_stale_
    closed_sm_issues``, ``gh_get_pr_merge_status``, ``gh_find_
    linked_pr``, ``gh_edit_labels``, ``gh_close_issue``, …) and
    every future ``gh_*`` helper added after this patch.

    Individual tests that *want* ``_run_gh`` to produce canned stdout
    (e.g. ``test_gh_get_pr_files_parses_payload``) monkeypatch
    ``sm._run_gh`` directly — that replaces the function object, which
    bypasses this env check unconditionally.
    """
    monkeypatch.setenv("ALICE_DISPATCHER_DRY", "1")


@pytest.fixture(autouse=True)
def _stub_gh_list_issue_comments(monkeypatch: pytest.MonkeyPatch) -> None:
    """Default the gh comments fetcher to a benign empty result.

    The dispatcher's ``_process_selected`` (return-to-study check) and
    ``_process_needs_study`` / ``_process_draft`` paths invoke
    ``list_comments`` to scan for ``[SM] ...`` verb comments. Without
    this stub, tests that don't otherwise inject ``list_comments=``
    would shell out to a real ``gh`` against the live repo. Tests that
    exercise the comment-scan branch override ``list_comments`` on
    their own ``sm.run`` call, which takes precedence.
    """
    monkeypatch.setattr(sm, "gh_list_issue_comments", lambda _repo, _n: [])


@pytest.fixture(autouse=True)
def _stub_gh_get_pr_mergeable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Default the issue #173 mergeable fetcher to ``UNKNOWN``.

    ``_handle_conflicting_pr`` only fires when the PR is open at
    sm:reviewing. Existing tests that stub the PR as unmerged would
    otherwise drop into the live ``gh pr view --json mergeable``
    invocation. Defaulting to UNKNOWN means "GH is still computing" —
    the handler short-circuits without changing observable behaviour
    in pre-#173 tests. Tests that exercise the conflict ladder
    explicitly inject their own ``pr_mergeable`` and override this.
    """
    monkeypatch.setattr(
        sm,
        "gh_get_pr_mergeable",
        lambda _repo, _n: {
            "mergeable": "UNKNOWN",
            "head_ref_name": None,
            "head_ref_oid": None,
        },
    )


@pytest.fixture(autouse=True)
def _stub_gh_list_open_done(monkeypatch: pytest.MonkeyPatch) -> None:
    """Default the issue #174 open-done sweep listing to empty.

    Without this stub, tests that don't inject ``list_open_done=``
    would shell out to real ``gh`` and discover any actual OPEN
    ``sm:done`` research_note stragglers on jcronq/alice — accidentally
    posting reminders or closing them under the test's identity. Tests
    that exercise the open-done sweep override ``list_open_done=`` on
    their own ``sm.run`` call, which takes precedence.
    """
    monkeypatch.setattr(sm, "gh_list_open_done_sm_issues", lambda _repo: [])


@pytest.fixture(autouse=True)
def _disable_sweeper_safe_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """Issue #784 ships the Phase 1.6 sweeper in safe-mode (dry-run-only)
    by default via :envvar:`SM_SWEEPER_SAFE_MODE`. The dispatcher tests
    assert against live-write behaviour (labels edited, close_issue
    noted as skipped by the sweep), so we switch safe-mode off here.
    The issue #784 safe-mode-specific tests set it back on explicitly.
    """
    monkeypatch.setenv("SM_SWEEPER_SAFE_MODE", "0")


@pytest.fixture(autouse=True)
def _stub_gh_find_open_linked_prs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Default the issue #784 follow-up-PR lookup to the empty list.

    ``sm.run()`` now defaults ``find_open_linked_prs`` to the
    production ``gh_find_open_linked_prs`` helper so the sweeper's
    "open follow-up → wait" check is live out of the box. Tests that
    don't override the kwarg would otherwise shell out to real ``gh``
    (hitting rate limits or spurious results). Tests exercising the
    wait-path override the kwarg explicitly, which takes precedence.
    """
    monkeypatch.setattr(sm, "gh_find_open_linked_prs", lambda _repo, _n: [])


@pytest.fixture
def state_path(tmp_path: pathlib.Path) -> pathlib.Path:
    return tmp_path / "sm-dispatcher-state.json"


def _make_issue(
    number: int,
    *,
    author: str = "jcronq",
    sm_labels: tuple[str, ...] = ("sm:selected",),
    art_labels: tuple[str, ...] = ("art:code",),
    other_labels: tuple[str, ...] = (),
    title: str = "Test task",
) -> dict:
    """Build a fake ``gh issue list --json`` payload entry."""
    labels = [{"name": n} for n in (*sm_labels, *art_labels, *other_labels)]
    return {
        "number": number,
        "title": title,
        "labels": labels,
        "author": {"login": author},
        "createdAt": "2026-05-12T10:00:00Z",
    }


class Recorder:
    """Captures comments that would have been posted."""

    def __init__(self) -> None:
        self.posted: list[tuple[str, int, str]] = []

    def __call__(self, repo: str, number: int, body: str) -> None:
        self.posted.append((repo, number, body))


def _frozen_now() -> str:
    return "2026-05-12T12:00:00+00:00"


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_empty_poll_writes_empty_state(state_path: pathlib.Path) -> None:
    recorder = Recorder()
    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda repo: [],
        post_comment=recorder,
        now_iso=_frozen_now,
        log=lambda _msg: None,
    )

    assert exit_code == 0
    assert report.polled == 0
    assert report.posted == 0
    assert recorder.posted == []
    # State file is written (empty), so the next run loads cleanly.
    assert state_path.is_file()
    data = json.loads(state_path.read_text())
    assert data == {
        "version": sm.STATE_VERSION,
        "hello_commented": [],
        "verify_failed_posted": [],
        "needs_study_hinted": [],
        "design_revisions": {},
        "rebase_attempted": [],
        "rebase_escalated_posted": [],
        "exit_required_posted": [],
        "triage_surfaced": [],
    }


def test_happy_path_posts_one_comment(state_path: pathlib.Path) -> None:
    recorder = Recorder()
    issues = [_make_issue(42)]
    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda repo: issues,
        post_comment=recorder,
        now_iso=_frozen_now,
        log=lambda _msg: None,
    )

    assert exit_code == 0
    assert report.posted == 1
    assert report.posted_numbers == [42]
    assert len(recorder.posted) == 1
    repo, number, body = recorder.posted[0]
    assert repo == "jcronq/alice"
    assert number == 42
    # Exact spec-mandated payload.
    assert body == (
        "[SM] dispatcher-hello task=#42 state=sm:selected "
        f"art=art:code ts={_frozen_now()} v=0"
    )
    state = json.loads(state_path.read_text())
    assert state["hello_commented"] == [42]


def test_dedup_skips_already_commented_issues(state_path: pathlib.Path) -> None:
    issues = [_make_issue(42)]
    # First pass: post.
    recorder1 = Recorder()
    sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda repo: issues,
        post_comment=recorder1,
        now_iso=_frozen_now,
        log=lambda _msg: None,
    )
    assert len(recorder1.posted) == 1

    # Second pass: same issue still in the slate, must not re-post.
    recorder2 = Recorder()
    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda repo: issues,
        post_comment=recorder2,
        now_iso=_frozen_now,
        log=lambda _msg: None,
    )

    assert exit_code == 0
    assert recorder2.posted == []
    assert report.posted == 0
    assert report.skipped_dedup == 1


def test_untrusted_author_is_skipped(state_path: pathlib.Path) -> None:
    recorder = Recorder()
    issues = [_make_issue(7, author="random-drive-by")]
    logged: list[str] = []
    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda repo: issues,
        post_comment=recorder,
        now_iso=_frozen_now,
        log=logged.append,
    )

    assert exit_code == 0
    assert recorder.posted == []
    assert report.skipped_trust == 1
    # State file persists but doesn't contain #7 (we don't mark
    # untrusted issues as "seen" — they're not in our lane).
    state = json.loads(state_path.read_text())
    assert state["hello_commented"] == []
    assert any("untrusted author" in m for m in logged)


def test_missing_art_label_is_skipped(state_path: pathlib.Path) -> None:
    recorder = Recorder()
    issues = [_make_issue(8, art_labels=())]
    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda repo: issues,
        post_comment=recorder,
        now_iso=_frozen_now,
        log=lambda _msg: None,
    )

    assert exit_code == 0
    assert recorder.posted == []
    assert report.skipped_trust == 1


def test_two_sm_labels_is_skipped(state_path: pathlib.Path) -> None:
    recorder = Recorder()
    issues = [_make_issue(9, sm_labels=("sm:selected", "sm:building"))]
    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda repo: issues,
        post_comment=recorder,
        now_iso=_frozen_now,
        log=lambda _msg: None,
    )

    assert exit_code == 0
    assert recorder.posted == []
    assert report.skipped_trust == 1


def test_non_canonical_sm_label_is_skipped(state_path: pathlib.Path) -> None:
    """A typo / unknown ``sm:*`` value must NOT fuzzy-match into the whitelist."""
    recorder = Recorder()
    issues = [_make_issue(10, sm_labels=("sm:building-pleaserun",))]
    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda repo: issues,
        post_comment=recorder,
        now_iso=_frozen_now,
        log=lambda _msg: None,
    )

    assert exit_code == 0
    assert recorder.posted == []
    assert report.skipped_trust == 1


# Issue #150 — SM v2 pipeline labels are whitelisted. Each label has
# a dedicated handler (designing/design_review/designed/compacting/building
# via #164; needs_study via #157), so the "no action this phase" matrix
# is now empty. The whitelist + non-terminal membership assertions stay.
V2_PIPELINE_LABELS = (
    "sm:designing",
    "sm:design_review",
    "sm:designed",
    "sm:compacting",
    "sm:building",
)


@pytest.mark.parametrize("sm_label", V2_PIPELINE_LABELS)
def test_v2_pipeline_label_is_in_whitelist(sm_label: str) -> None:
    assert sm_label in sm.SM_LABEL_WHITELIST
    assert sm_label not in sm.TERMINAL_SM_LABELS
    assert sm_label in sm.NON_TERMINAL_SM_LABELS


def test_state_caps_at_1000_oldest_evicted(state_path: pathlib.Path) -> None:
    """After 1001 unique issues are recorded, the oldest one drops off."""
    state = sm.DispatcherState()
    # Pre-seed with 1000 issues numbered 1..1000.
    for n in range(1, sm.SEEN_ISSUE_CAP + 1):
        state.mark_hello(n)
    assert len(state.hello_commented) == sm.SEEN_ISSUE_CAP
    # Add one more — the oldest (#1) should fall off.
    state.mark_hello(1001)
    assert len(state.hello_commented) == sm.SEEN_ISSUE_CAP
    assert state.hello_commented[0] == 2
    assert state.hello_commented[-1] == 1001
    assert 1 not in state.hello_commented

    # Also verify save_state enforces the cap if state somehow grows.
    state.hello_commented = list(range(1, sm.SEEN_ISSUE_CAP + 50))  # 1049 entries
    sm.save_state(state_path, state)
    on_disk = json.loads(state_path.read_text())["hello_commented"]
    assert len(on_disk) == sm.SEEN_ISSUE_CAP
    # Oldest dropped: the surviving slice ends at the newest entry.
    assert on_disk[-1] == sm.SEEN_ISSUE_CAP + 49


def test_dry_run_does_not_post_or_persist(state_path: pathlib.Path) -> None:
    recorder = Recorder()
    issues = [_make_issue(11)]
    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda repo: issues,
        post_comment=recorder,
        dry_run=True,
        now_iso=_frozen_now,
        log=lambda _msg: None,
    )

    assert exit_code == 0
    assert recorder.posted == []
    assert report.posted == 1  # in dry-run report.posted reflects intent
    assert report.posted_numbers == [11]
    # Dry-run intentionally does not write the state file.
    assert not state_path.is_file()


def test_gh_failure_returns_nonzero_and_does_not_write_state(
    state_path: pathlib.Path,
) -> None:
    def bad_list(_repo: str) -> list[dict]:
        raise sm.GHCommandError(
            returncode=1,
            stderr="HTTP 401: Bad credentials",
            args=["gh", "issue", "list"],
        )

    recorder = Recorder()
    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=bad_list,
        post_comment=recorder,
        now_iso=_frozen_now,
        log=lambda _msg: None,
    )

    assert exit_code == 1
    assert recorder.posted == []
    assert report.posted == 0
    # State file must NOT be created on a hard failure — the supervisor
    # retries on the next cadence.
    assert not state_path.is_file()


def test_multiple_mixed_issues_in_one_pass(state_path: pathlib.Path) -> None:
    """Trust-rejected and trust-accepted issues coexist in one slate."""
    recorder = Recorder()
    issues = [
        _make_issue(20),  # valid → post
        _make_issue(21, author="hacker"),  # untrusted → skip
        _make_issue(22, art_labels=()),  # missing art → skip
        _make_issue(23, sm_labels=("sm:selected", "sm:building")),  # 2 sm → skip
        _make_issue(24, sm_labels=("sm:bogus",)),  # typo → skip
        _make_issue(25),  # valid → post
    ]
    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda repo: issues,
        post_comment=recorder,
        now_iso=_frozen_now,
        log=lambda _msg: None,
    )

    assert exit_code == 0
    assert sorted(n for _, n, _ in recorder.posted) == [20, 25]
    assert report.posted == 2
    assert report.skipped_trust == 4
    state = json.loads(state_path.read_text())
    assert sorted(state["hello_commented"]) == [20, 25]


# ---------------------------------------------------------------------------
# Phase 1.5 — label transitions on PR + CI events
# ---------------------------------------------------------------------------


class LabelRecorder:
    """Captures gh_edit_labels invocations."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def __call__(
        self,
        repo: str,
        number: int,
        *,
        add: tuple = (),
        remove: tuple = (),
    ) -> None:
        self.calls.append(
            {
                "repo": repo,
                "number": number,
                "add": list(add),
                "remove": list(remove),
            }
        )


class CloseRecorder:
    """Captures gh_close_issue invocations."""

    def __init__(self) -> None:
        self.closed: list[tuple[str, int]] = []

    def __call__(self, repo: str, number: int) -> None:
        self.closed.append((repo, number))


def _no_pr(_repo: str, _n: int) -> dict | None:
    return None


def _no_call(*_a, **_kw) -> dict:
    raise AssertionError("should not be called")


def test_t1_selected_with_linked_pr_transitions_to_reviewing(
    state_path: pathlib.Path,
) -> None:
    recorder = Recorder()
    label_rec = LabelRecorder()
    close_rec = CloseRecorder()
    issues = [_make_issue(50)]

    def find_pr(_repo: str, n: int) -> dict | None:
        if n == 50:
            return {
                "number": 99,
                "url": "https://github.com/jcronq/alice/pull/99",
                "state": "OPEN",
            }
        return None

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda repo: issues,
        post_comment=recorder,
        edit_labels=label_rec,
        close_issue=close_rec,
        find_linked_pr=find_pr,
        pr_merge_status=_no_call,
        master_ci_status=_no_call,
        now_iso=_frozen_now,
        log=lambda _msg: None,
    )

    assert exit_code == 0
    # Two comments: hello + transition.
    bodies = [body for _r, _n, body in recorder.posted]
    assert any("dispatcher-hello task=#50" in b for b in bodies)
    assert any(
        '[SM] transition from=selected to=reviewing reason="PR opened: '
        'https://github.com/jcronq/alice/pull/99"' in b
        for b in bodies
    )
    # Label edit: add reviewing, remove selected.
    assert len(label_rec.calls) == 1
    edit = label_rec.calls[0]
    assert edit["number"] == 50
    assert edit["add"] == ["sm:reviewing"]
    assert edit["remove"] == ["sm:selected"]
    # Issue NOT closed.
    assert close_rec.closed == []
    assert report.transitioned == 1
    assert (50, "sm:selected", "sm:reviewing") in report.transitions


def test_t1_selected_without_linked_pr_stays(state_path: pathlib.Path) -> None:
    recorder = Recorder()
    label_rec = LabelRecorder()
    close_rec = CloseRecorder()
    issues = [_make_issue(51)]

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda repo: issues,
        post_comment=recorder,
        edit_labels=label_rec,
        close_issue=close_rec,
        find_linked_pr=_no_pr,
        pr_merge_status=_no_call,
        master_ci_status=_no_call,
        now_iso=_frozen_now,
        log=lambda _msg: None,
    )

    assert exit_code == 0
    # Hello posted, no transition.
    assert len(recorder.posted) == 1
    assert "dispatcher-hello" in recorder.posted[0][2]
    assert label_rec.calls == []
    assert close_rec.closed == []
    assert report.transitioned == 0


def test_t2_reviewing_merged_green_ci_transitions_to_done_and_closes(
    state_path: pathlib.Path,
) -> None:
    recorder = Recorder()
    label_rec = LabelRecorder()
    close_rec = CloseRecorder()
    issues = [_make_issue(60, sm_labels=("sm:reviewing",))]

    def find_pr(_repo: str, n: int) -> dict | None:
        if n == 60:
            return {"number": 110, "url": "https://github.com/jcronq/alice/pull/110"}
        return None

    def merge_status(_repo: str, pr_number: int) -> dict:
        assert pr_number == 110
        return {
            "merged": True,
            "merge_commit_oid": "abc123def456",
            "pr_url": "https://github.com/jcronq/alice/pull/110",
        }

    def ci(_repo: str, sha: str) -> dict:
        assert sha == "abc123def456"
        return {
            "conclusion": "success",
            "run_url": "https://github.com/jcronq/alice/actions/runs/777",
        }

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        post_comment=recorder,
        edit_labels=label_rec,
        close_issue=close_rec,
        find_linked_pr=find_pr,
        pr_merge_status=merge_status,
        master_ci_status=ci,
        now_iso=_frozen_now,
        log=lambda _msg: None,
    )

    assert exit_code == 0
    assert close_rec.closed == [("jcronq/alice", 60)]
    assert len(label_rec.calls) == 1
    edit = label_rec.calls[0]
    assert edit["add"] == ["sm:done"]
    assert edit["remove"] == ["sm:reviewing"]
    bodies = [body for _r, _n, body in recorder.posted]
    assert any(
        '[SM] transition from=reviewing to=done reason="PR merged: '
        'https://github.com/jcronq/alice/pull/110, CI green on abc123def456"' in b
        for b in bodies
    )
    assert report.transitioned == 1
    assert (60, "sm:reviewing", "sm:done") in report.transitions


def test_t3_reviewing_merged_red_ci_transitions_to_building_no_close(
    state_path: pathlib.Path,
) -> None:
    recorder = Recorder()
    label_rec = LabelRecorder()
    close_rec = CloseRecorder()
    issues = [_make_issue(61, sm_labels=("sm:reviewing",))]

    def find_pr(_repo: str, n: int) -> dict | None:
        return {"number": 111, "url": "https://github.com/jcronq/alice/pull/111"}

    def merge_status(_repo: str, _pr: int) -> dict:
        return {
            "merged": True,
            "merge_commit_oid": "deadbeef",
            "pr_url": "https://github.com/jcronq/alice/pull/111",
        }

    def ci(_repo: str, _sha: str) -> dict:
        return {
            "conclusion": "failure",
            "run_url": "https://github.com/jcronq/alice/actions/runs/888",
        }

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda repo: issues,
        post_comment=recorder,
        edit_labels=label_rec,
        close_issue=close_rec,
        find_linked_pr=find_pr,
        pr_merge_status=merge_status,
        master_ci_status=ci,
        now_iso=_frozen_now,
        log=lambda _msg: None,
    )

    assert exit_code == 0
    # NOT closed.
    assert close_rec.closed == []
    assert len(label_rec.calls) == 1
    edit = label_rec.calls[0]
    assert edit["add"] == ["sm:building"]
    assert edit["remove"] == ["sm:reviewing"]
    bodies = [body for _r, _n, body in recorder.posted]
    assert any(
        '[SM] transition from=reviewing to=building reason="CI red on merge: '
        'https://github.com/jcronq/alice/actions/runs/888"' in b
        for b in bodies
    )
    assert report.transitioned == 1
    assert (61, "sm:reviewing", "sm:building") in report.transitions


def test_t2_t3_reviewing_merged_pending_ci_stays(state_path: pathlib.Path) -> None:
    recorder = Recorder()
    label_rec = LabelRecorder()
    close_rec = CloseRecorder()
    issues = [_make_issue(62, sm_labels=("sm:reviewing",))]

    def find_pr(_repo: str, _n: int) -> dict | None:
        return {"number": 112, "url": "https://example/pr/112"}

    def merge_status(_repo: str, _pr: int) -> dict:
        return {
            "merged": True,
            "merge_commit_oid": "1234",
            "pr_url": "https://example/pr/112",
        }

    def ci(_repo: str, _sha: str) -> dict:
        return {"conclusion": "pending", "run_url": None}

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda repo: issues,
        post_comment=recorder,
        edit_labels=label_rec,
        close_issue=close_rec,
        find_linked_pr=find_pr,
        pr_merge_status=merge_status,
        master_ci_status=ci,
        now_iso=_frozen_now,
        log=lambda _msg: None,
    )

    assert exit_code == 0
    assert recorder.posted == []
    assert label_rec.calls == []
    assert close_rec.closed == []
    assert report.transitioned == 0


def test_t2_t3_reviewing_pr_still_open_stays(state_path: pathlib.Path) -> None:
    recorder = Recorder()
    label_rec = LabelRecorder()
    close_rec = CloseRecorder()
    issues = [_make_issue(63, sm_labels=("sm:reviewing",))]

    def find_pr(_repo: str, _n: int) -> dict | None:
        return {"number": 113, "url": "https://example/pr/113"}

    def merge_status(_repo: str, _pr: int) -> dict:
        return {"merged": False, "merge_commit_oid": None, "pr_url": None}

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda repo: issues,
        post_comment=recorder,
        edit_labels=label_rec,
        close_issue=close_rec,
        find_linked_pr=find_pr,
        pr_merge_status=merge_status,
        master_ci_status=_no_call,
        now_iso=_frozen_now,
        log=lambda _msg: None,
    )

    assert exit_code == 0
    assert recorder.posted == []
    assert label_rec.calls == []
    assert close_rec.closed == []
    assert report.transitioned == 0


def test_phase_1_5_no_action_on_building_label(state_path: pathlib.Path) -> None:
    """Phase 1.5 doesn't act on sm:building, even with a linked PR."""
    recorder = Recorder()
    label_rec = LabelRecorder()
    close_rec = CloseRecorder()
    issues = [_make_issue(70, sm_labels=("sm:building",))]

    def find_pr(_repo: str, _n: int) -> dict | None:
        return {"number": 114, "url": "https://example/pr/114"}

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda repo: issues,
        post_comment=recorder,
        edit_labels=label_rec,
        close_issue=close_rec,
        find_linked_pr=find_pr,
        pr_merge_status=_no_call,
        master_ci_status=_no_call,
        now_iso=_frozen_now,
        log=lambda _msg: None,
    )

    assert exit_code == 0
    assert recorder.posted == []
    assert label_rec.calls == []
    assert close_rec.closed == []
    assert report.transitioned == 0


def test_v0_hello_dedup_still_works_alongside_phase_1_5(
    state_path: pathlib.Path,
) -> None:
    """Mixed state: a previously-helloed sm:selected issue with a fresh
    linked PR still transitions, but does NOT re-post the hello."""
    # Pre-seed state file with #80 already helloed.
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps({"version": sm.STATE_VERSION, "hello_commented": [80]})
    )

    recorder = Recorder()
    label_rec = LabelRecorder()
    close_rec = CloseRecorder()
    issues = [
        _make_issue(80),  # already helloed → skip hello, but transition T1
        _make_issue(81),  # fresh → hello + (no PR) stay
    ]

    def find_pr(_repo: str, n: int) -> dict | None:
        if n == 80:
            return {
                "number": 200,
                "url": "https://example/pr/200",
                "state": "OPEN",
            }
        return None

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda repo: issues,
        post_comment=recorder,
        edit_labels=label_rec,
        close_issue=close_rec,
        find_linked_pr=find_pr,
        pr_merge_status=_no_call,
        master_ci_status=_no_call,
        now_iso=_frozen_now,
        log=lambda _msg: None,
    )

    assert exit_code == 0
    # #80: no hello (dedup), but T1 transition comment posted.
    # #81: hello posted, no transition (no PR).
    bodies_by_number: dict[int, list[str]] = {}
    for _r, n, body in recorder.posted:
        bodies_by_number.setdefault(n, []).append(body)
    assert 80 in bodies_by_number
    assert all("dispatcher-hello" not in b for b in bodies_by_number[80])
    assert any(
        "transition from=selected to=reviewing" in b for b in bodies_by_number[80]
    )
    assert 81 in bodies_by_number
    assert any("dispatcher-hello task=#81" in b for b in bodies_by_number[81])
    # Skipped dedup count for #80.
    assert report.skipped_dedup == 1
    # T1 fired exactly once (for #80).
    assert report.transitioned == 1
    assert (80, "sm:selected", "sm:reviewing") in report.transitions
    # State file: #81 added; #80 retained.
    state = json.loads(state_path.read_text())
    assert sorted(state["hello_commented"]) == [80, 81]


def test_reviewing_merged_pr_with_green_ci_transitions_to_done_via_real_finder(
    state_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end on the real gh_find_linked_pr: a MERGED PR linked to an
    sm:reviewing issue must be discoverable so T2 can fire.

    This test would have failed before the ``--state all`` fix:
    ``gh_find_linked_pr`` previously queried ``--state open``, so a
    merged PR was invisible, _process_reviewing logged
    "no linked PR found — staying", and the issue was stuck at
    sm:reviewing forever (the live #86/#85 repro on jcronq/alice).
    """
    captured_args: list[list[str]] = []

    def fake_run_gh(args: list[str], *, timeout: int = 60) -> str:
        captured_args.append(args)
        # gh pr list — return a merged PR linking the issue.
        if "pr" in args and "list" in args:
            return json.dumps(
                [
                    {
                        "number": 85,
                        "url": "https://github.com/jcronq/alice/pull/85",
                        "state": "MERGED",
                        "closingIssuesReferences": [{"number": 86}],
                    }
                ]
            )
        # gh issue list — used by the Phase 1.6 sweep pass to find
        # closed-with-stale-sm:* issues. Not the focus of this test;
        # return an empty list so the sweep is a no-op.
        if "issue" in args and "list" in args:
            return json.dumps([])
        raise AssertionError(f"unexpected gh invocation: {args!r}")

    monkeypatch.setattr(sm, "_run_gh", fake_run_gh)

    recorder = Recorder()
    label_rec = LabelRecorder()
    close_rec = CloseRecorder()
    issues = [_make_issue(86, sm_labels=("sm:reviewing",))]

    def merge_status(_repo: str, pr_number: int) -> dict:
        assert pr_number == 85
        return {
            "merged": True,
            "merge_commit_oid": "e434e93",
            "pr_url": "https://github.com/jcronq/alice/pull/85",
        }

    def ci(_repo: str, sha: str) -> dict:
        assert sha == "e434e93"
        return {
            "conclusion": "success",
            "run_url": "https://github.com/jcronq/alice/actions/runs/999",
        }

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        post_comment=recorder,
        edit_labels=label_rec,
        close_issue=close_rec,
        # Use the real gh_find_linked_pr — _run_gh is monkeypatched.
        find_linked_pr=sm.gh_find_linked_pr,
        pr_merge_status=merge_status,
        master_ci_status=ci,
        now_iso=_frozen_now,
        log=lambda _msg: None,
    )

    assert exit_code == 0
    # The fix: gh_find_linked_pr must use --state all.
    pr_list_args = captured_args[0]
    state_idx = pr_list_args.index("--state")
    assert pr_list_args[state_idx + 1] == "all"
    # End-to-end: issue transitioned to sm:done and closed.
    assert close_rec.closed == [("jcronq/alice", 86)]
    assert len(label_rec.calls) == 1
    edit = label_rec.calls[0]
    assert edit["add"] == ["sm:done"]
    assert edit["remove"] == ["sm:reviewing"]
    assert report.transitioned == 1
    assert (86, "sm:reviewing", "sm:done") in report.transitions


# ---------------------------------------------------------------------------
# Phase 1.6 — sweep stale closed issues with non-terminal sm:* labels
# ---------------------------------------------------------------------------


def test_sweep_closed_selected_merged_green_ci_to_done(
    state_path: pathlib.Path,
) -> None:
    """Closed issue stuck at sm:selected with a merged PR + green CI →
    sm:done. The issue stays closed (no re-open, no re-close).
    """
    recorder = Recorder()
    label_rec = LabelRecorder()
    close_rec = CloseRecorder()
    stale = [_make_issue(86, sm_labels=("sm:selected",))]

    def find_pr(_repo: str, n: int) -> dict | None:
        assert n == 86
        return {
            "number": 85,
            "url": "https://github.com/jcronq/alice/pull/85",
            "state": "MERGED",
        }

    def merge_status(_repo: str, pr_number: int) -> dict:
        assert pr_number == 85
        return {
            "merged": True,
            "merge_commit_oid": "e434e93cafef00d",
            "pr_url": "https://github.com/jcronq/alice/pull/85",
        }

    def ci(_repo: str, sha: str) -> dict:
        assert sha == "e434e93cafef00d"
        return {
            "conclusion": "success",
            "run_url": "https://github.com/jcronq/alice/actions/runs/999",
        }

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda _r: [],
        list_stale_closed=lambda _r: stale,
        post_comment=recorder,
        edit_labels=label_rec,
        close_issue=close_rec,
        find_linked_pr=find_pr,
        pr_merge_status=merge_status,
        master_ci_status=ci,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    # Label flipped: selected → done.
    assert len(label_rec.calls) == 1
    edit = label_rec.calls[0]
    assert edit["number"] == 86
    assert edit["add"] == ["sm:done"]
    assert edit["remove"] == ["sm:selected"]
    # Issue stays closed — never call close_issue from the sweep.
    assert close_rec.closed == []
    # Audit comment posted.
    bodies = [b for _r, _n, b in recorder.posted]
    assert any("[SM] transition from=selected to=done" in b for b in bodies)
    assert any("closed-by-merge sweep" in b for b in bodies)
    assert any("PR #85 merged at e434e93cafef00d" in b for b in bodies)
    # Counters.
    assert report.swept == 1
    assert report.transitioned == 0  # sweep counted separately
    assert (86, "sm:selected", "sm:done") in report.transitions


def test_sweep_closed_reviewing_merged_green_ci_to_done(
    state_path: pathlib.Path,
) -> None:
    """Same path, different starting label (sm:reviewing → sm:done).

    Exercises the helper's non-terminal-label scoping: reviewing is
    just as eligible for sweep as selected when the issue is closed.
    """
    recorder = Recorder()
    label_rec = LabelRecorder()
    close_rec = CloseRecorder()
    stale = [_make_issue(88, sm_labels=("sm:reviewing",))]

    def find_pr(_repo: str, _n: int) -> dict | None:
        return {
            "number": 87,
            "url": "https://github.com/jcronq/alice/pull/87",
            "state": "MERGED",
        }

    def merge_status(_repo: str, _pr: int) -> dict:
        return {
            "merged": True,
            "merge_commit_oid": "feedface",
            "pr_url": "https://github.com/jcronq/alice/pull/87",
        }

    def ci(_repo: str, _sha: str) -> dict:
        return {"conclusion": "success", "run_url": "https://example/ci"}

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda _r: [],
        list_stale_closed=lambda _r: stale,
        post_comment=recorder,
        edit_labels=label_rec,
        close_issue=close_rec,
        find_linked_pr=find_pr,
        pr_merge_status=merge_status,
        master_ci_status=ci,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert len(label_rec.calls) == 1
    edit = label_rec.calls[0]
    assert edit["add"] == ["sm:done"]
    assert edit["remove"] == ["sm:reviewing"]
    assert close_rec.closed == []
    assert report.swept == 1
    assert (88, "sm:reviewing", "sm:done") in report.transitions


def test_sweep_closed_selected_pr_closed_unmerged_to_rejected(
    state_path: pathlib.Path,
) -> None:
    """Closed issue + sm:selected + linked PR closed without merge → sm:rejected."""
    recorder = Recorder()
    label_rec = LabelRecorder()
    close_rec = CloseRecorder()
    stale = [_make_issue(91, sm_labels=("sm:selected",))]

    def find_pr(_repo: str, _n: int) -> dict | None:
        return {
            "number": 90,
            "url": "https://github.com/jcronq/alice/pull/90",
            "state": "CLOSED",
        }

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda _r: [],
        list_stale_closed=lambda _r: stale,
        post_comment=recorder,
        edit_labels=label_rec,
        close_issue=close_rec,
        find_linked_pr=find_pr,
        # merge_status / master_ci_status must not be touched when the
        # PR is closed-unmerged; assert that with _no_call.
        pr_merge_status=_no_call,
        master_ci_status=_no_call,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert len(label_rec.calls) == 1
    edit = label_rec.calls[0]
    assert edit["add"] == ["sm:rejected"]
    assert edit["remove"] == ["sm:selected"]
    assert close_rec.closed == []
    bodies = [b for _r, _n, b in recorder.posted]
    assert any("[SM] transition from=selected to=rejected" in b for b in bodies)
    assert any("PR #90 closed without merge" in b for b in bodies)
    assert report.swept == 1


def test_sweep_closed_selected_no_linked_pr_to_rejected(
    state_path: pathlib.Path,
) -> None:
    """Closed issue + sm:selected + no linked PR → sm:rejected (manual close)."""
    recorder = Recorder()
    label_rec = LabelRecorder()
    close_rec = CloseRecorder()
    stale = [_make_issue(92, sm_labels=("sm:selected",))]

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda _r: [],
        list_stale_closed=lambda _r: stale,
        post_comment=recorder,
        edit_labels=label_rec,
        close_issue=close_rec,
        find_linked_pr=_no_pr,
        pr_merge_status=_no_call,
        master_ci_status=_no_call,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert len(label_rec.calls) == 1
    edit = label_rec.calls[0]
    assert edit["add"] == ["sm:rejected"]
    assert edit["remove"] == ["sm:selected"]
    assert close_rec.closed == []
    bodies = [b for _r, _n, b in recorder.posted]
    assert any(
        "issue closed without linked PR (manual close or supersession)" in b
        for b in bodies
    )
    assert report.swept == 1


def test_sweep_closed_selected_merged_red_ci_to_done_issue_784(
    state_path: pathlib.Path,
) -> None:
    """Issue #784: merged PR with red master CI now resolves to sm:done.

    Rationale: pre-#784, the code flipped to ``sm:rejected`` when
    master CI was red at merge time. That silently killed completed
    work whenever master was red for pre-existing reasons (#613, #614,
    #616, #617, #618, #620, #621, #656). The PR-merge artifact is now
    treated as authoritative — CI colour at merge time is a property
    of master and not of this PR's diff. CI remediation is a separate
    watcher (#782).

    The behaviour change is reflected in both the applied label and
    the new ``sweep_merged_pr_legacy_would_reject`` counter which
    increments so operators can audit the delta.
    """
    recorder = Recorder()
    label_rec = LabelRecorder()
    close_rec = CloseRecorder()
    stale = [_make_issue(93, sm_labels=("sm:selected",))]

    def find_pr(_repo: str, _n: int) -> dict | None:
        return {
            "number": 100,
            "url": "https://github.com/jcronq/alice/pull/100",
            "state": "MERGED",
        }

    def merge_status(_repo: str, _pr: int) -> dict:
        return {
            "merged": True,
            "merge_commit_oid": "badbadbad",
            "pr_url": "https://github.com/jcronq/alice/pull/100",
        }

    def ci(_repo: str, _sha: str) -> dict:
        return {
            "conclusion": "failure",
            "run_url": "https://github.com/jcronq/alice/actions/runs/777",
        }

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda _r: [],
        list_stale_closed=lambda _r: stale,
        post_comment=recorder,
        edit_labels=label_rec,
        close_issue=close_rec,
        find_linked_pr=find_pr,
        pr_merge_status=merge_status,
        master_ci_status=ci,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert len(label_rec.calls) == 1
    edit = label_rec.calls[0]
    assert edit["add"] == ["sm:done"]
    assert edit["remove"] == ["sm:selected"]
    assert close_rec.closed == []
    bodies = [b for _r, _n, b in recorder.posted]
    assert any("[SM] transition from=selected to=done" in b for b in bodies)
    # The transition comment records that the old logic would have
    # rejected this (operator audit trail).
    assert any("#784" in b for b in bodies)
    assert report.swept == 1
    assert report.sweep_merged_pr_legacy_would_reject == 1


def test_sweep_closed_selected_merged_pending_ci_to_done_issue_784(
    state_path: pathlib.Path,
) -> None:
    """Issue #784: pending CI on a merged PR also resolves to sm:done.

    Pre-#784 the code held the stale label for another cadence; now
    the merge artifact is enough to call it done.
    """
    recorder = Recorder()
    label_rec = LabelRecorder()
    close_rec = CloseRecorder()
    stale = [_make_issue(94, sm_labels=("sm:selected",))]

    def find_pr(_repo: str, _n: int) -> dict | None:
        return {
            "number": 101,
            "url": "https://github.com/jcronq/alice/pull/101",
            "state": "MERGED",
        }

    def merge_status(_repo: str, _pr: int) -> dict:
        return {
            "merged": True,
            "merge_commit_oid": "cafecafecafe",
            "pr_url": "https://github.com/jcronq/alice/pull/101",
        }

    def ci(_repo: str, _sha: str) -> dict:
        return {"conclusion": "pending"}

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda _r: [],
        list_stale_closed=lambda _r: stale,
        post_comment=recorder,
        edit_labels=label_rec,
        close_issue=close_rec,
        find_linked_pr=find_pr,
        pr_merge_status=merge_status,
        master_ci_status=ci,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert len(label_rec.calls) == 1
    edit = label_rec.calls[0]
    assert edit["add"] == ["sm:done"]
    assert edit["remove"] == ["sm:selected"]
    assert report.swept == 1
    # Pending CI is not a legacy "would reject" case — only explicit
    # failure/non-success conclusions bump the delta counter.
    assert report.sweep_merged_pr_legacy_would_reject == 0


def test_sweep_closed_selected_pr_closed_with_open_followup_waits_issue_784(
    state_path: pathlib.Path,
) -> None:
    """Issue #784: closed-unmerged + open follow-up PR → hold, don't reject.

    When the worker's first PR closed unmerged but a second attempt is
    already open, the sweeper should wait rather than flip the issue
    to sm:rejected. The in-flight PR might land and the issue needs to
    reach sm:done on its merge.
    """
    recorder = Recorder()
    label_rec = LabelRecorder()
    close_rec = CloseRecorder()
    stale = [_make_issue(95, sm_labels=("sm:selected",))]

    def find_pr(_repo: str, _n: int) -> dict | None:
        return {
            "number": 102,
            "url": "https://github.com/jcronq/alice/pull/102",
            "state": "CLOSED",
        }

    def find_open_followups(_repo: str, _n: int) -> list[int]:
        return [103]  # follow-up PR #103 is still open

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda _r: [],
        list_stale_closed=lambda _r: stale,
        post_comment=recorder,
        edit_labels=label_rec,
        close_issue=close_rec,
        find_linked_pr=find_pr,
        find_open_linked_prs=find_open_followups,
        pr_merge_status=_no_call,
        master_ci_status=_no_call,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    # No label change — the sweeper held.
    assert label_rec.calls == []
    assert close_rec.closed == []
    # Nothing posted either; the hold is silent (just a log line).
    assert recorder.posted == []
    assert report.swept == 0
    assert report.sweep_wait_followup_in_flight == 1


def test_sweep_closed_selected_pr_closed_with_only_the_closed_pr_as_followup(
    state_path: pathlib.Path,
) -> None:
    """Issue #784: ``find_open_linked_prs`` may return the already-closed
    PR itself (defensive: GH search semantics drift). The handler must
    filter that out and still reject.
    """
    recorder = Recorder()
    label_rec = LabelRecorder()
    close_rec = CloseRecorder()
    stale = [_make_issue(96, sm_labels=("sm:selected",))]

    def find_pr(_repo: str, _n: int) -> dict | None:
        return {
            "number": 104,
            "url": "https://github.com/jcronq/alice/pull/104",
            "state": "CLOSED",
        }

    def find_open_followups(_repo: str, _n: int) -> list[int]:
        # Only the closed PR itself shows up — handler must filter it.
        return [104]

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda _r: [],
        list_stale_closed=lambda _r: stale,
        post_comment=recorder,
        edit_labels=label_rec,
        close_issue=close_rec,
        find_linked_pr=find_pr,
        find_open_linked_prs=find_open_followups,
        pr_merge_status=_no_call,
        master_ci_status=_no_call,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert len(label_rec.calls) == 1
    assert label_rec.calls[0]["add"] == ["sm:rejected"]
    assert report.sweep_wait_followup_in_flight == 0
    assert report.swept == 1


def test_sweep_safe_mode_does_not_gate_merged_done_path(
    state_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue #784 safe-mode (tightened): the merged-PR sweep writes
    labels live even while ``SM_SWEEPER_SAFE_MODE=1`` is in effect.

    Merge is terminal — there's no ambiguity to audit, so the
    ``sm:done`` branch is never gated. Only the REJECT branch is gated
    (see :func:`test_sweep_safe_mode_gates_reject_path_only`).
    """
    monkeypatch.setenv("SM_SWEEPER_SAFE_MODE", "1")
    recorder = Recorder()
    label_rec = LabelRecorder()
    close_rec = CloseRecorder()
    stale = [_make_issue(97, sm_labels=("sm:selected",))]

    def find_pr(_repo: str, _n: int) -> dict | None:
        return {
            "number": 105,
            "url": "https://github.com/jcronq/alice/pull/105",
            "state": "MERGED",
        }

    def merge_status(_repo: str, _pr: int) -> dict:
        return {
            "merged": True,
            "merge_commit_oid": "deadbeefdead",
            "pr_url": "https://github.com/jcronq/alice/pull/105",
        }

    def ci(_repo: str, _sha: str) -> dict:
        return {"conclusion": "success"}

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda _r: [],
        list_stale_closed=lambda _r: stale,
        post_comment=recorder,
        edit_labels=label_rec,
        close_issue=close_rec,
        find_linked_pr=find_pr,
        pr_merge_status=merge_status,
        master_ci_status=ci,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    # DONE path is NOT gated by safe-mode — label write happened.
    assert len(label_rec.calls) == 1
    assert label_rec.calls[0]["add"] == ["sm:done"]
    bodies = [b for _r, _n, b in recorder.posted]
    assert any("[SM] transition from=selected to=done" in b for b in bodies)
    assert report.swept == 1
    assert (97, "sm:selected", "sm:done") in report.transitions
    # No REJECT suppression occurred.
    assert report.sweep_would_reject == 0


def test_sweep_safe_mode_gates_reject_path_only(
    state_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue #784 safe-mode (tightened): REJECT decisions are dry-runs
    while safe-mode is on; the ``sweep_would_reject`` counter records
    how many flips would have happened.
    """
    monkeypatch.setenv("SM_SWEEPER_SAFE_MODE", "1")
    recorder = Recorder()
    label_rec = LabelRecorder()
    close_rec = CloseRecorder()
    stale = [_make_issue(98, sm_labels=("sm:selected",))]

    # Closed-unmerged PR + no open follow-up → REJECT normally.
    def find_pr(_repo: str, _n: int) -> dict | None:
        return {
            "number": 106,
            "url": "https://github.com/jcronq/alice/pull/106",
            "state": "CLOSED",
        }

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda _r: [],
        list_stale_closed=lambda _r: stale,
        post_comment=recorder,
        edit_labels=label_rec,
        close_issue=close_rec,
        find_linked_pr=find_pr,
        # No open follow-ups — closed-unmerged resolves to REJECT.
        find_open_linked_prs=lambda _r, _n: [],
        pr_merge_status=_no_call,
        master_ci_status=_no_call,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    # REJECT is suppressed by safe-mode: no live writes.
    assert label_rec.calls == []
    assert recorder.posted == []
    # But counters and the audit trail still populate.
    assert report.swept == 1
    assert (98, "sm:selected", "sm:rejected") in report.transitions
    assert report.sweep_would_reject == 1


def test_sweep_safe_mode_env_overrides_config(
    state_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue #784: :envvar:`SM_SWEEPER_SAFE_MODE=0` overrides a config
    that has ``rejected_dry_run=True``. Env is authoritative when set.
    """
    monkeypatch.setenv("SM_SWEEPER_SAFE_MODE", "0")
    from alice_forge.dispatcher.constants import SweeperConfig

    recorder = Recorder()
    label_rec = LabelRecorder()
    close_rec = CloseRecorder()
    stale = [_make_issue(99, sm_labels=("sm:selected",))]

    def find_pr(_repo: str, _n: int) -> dict | None:
        return {
            "number": 107,
            "url": "https://github.com/jcronq/alice/pull/107",
            "state": "CLOSED",
        }

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda _r: [],
        list_stale_closed=lambda _r: stale,
        post_comment=recorder,
        edit_labels=label_rec,
        close_issue=close_rec,
        find_linked_pr=find_pr,
        find_open_linked_prs=lambda _r, _n: [],
        pr_merge_status=_no_call,
        master_ci_status=_no_call,
        # Config says dry-run but env overrides to live.
        sweeper_config=SweeperConfig(rejected_dry_run=True),
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    # Env wins: live REJECT write.
    assert len(label_rec.calls) == 1
    assert label_rec.calls[0]["add"] == ["sm:rejected"]
    assert report.sweep_would_reject == 0


def test_sweep_helper_filters_terminal_labels_defensively() -> None:
    """Even if a closed issue already at sm:done leaks into the listing
    payload, the client-side filter in gh_list_stale_closed_sm_issues
    must drop it. This is a defense-in-depth check — the GitHub search
    qualifier should never return a terminal-labeled issue, but if it
    does we never process it.
    """
    payload = [
        # Terminal — must be dropped.
        {
            "number": 86,
            "title": "already done",
            "labels": [{"name": "sm:done"}, {"name": "art:code"}],
            "author": {"login": "jcronq"},
            "createdAt": "2026-05-12T10:00:00Z",
            "type": "ISSUE",
        },
        # Terminal — must be dropped.
        {
            "number": 87,
            "title": "already rejected",
            "labels": [{"name": "sm:rejected"}, {"name": "art:code"}],
            "author": {"login": "jcronq"},
            "createdAt": "2026-05-12T10:00:00Z",
            "type": "ISSUE",
        },
        # Non-terminal — must be kept.
        {
            "number": 91,
            "title": "stuck",
            "labels": [{"name": "sm:selected"}, {"name": "art:code"}],
            "author": {"login": "jcronq"},
            "createdAt": "2026-05-12T10:00:00Z",
            "type": "ISSUE",
        },
    ]

    captured: list[list[str]] = []

    def fake_run_gh(args: list[str], *, timeout: int = 60) -> str:
        captured.append(args)
        return json.dumps(payload)

    import unittest.mock as _mock

    with _mock.patch.object(sm, "_run_gh", fake_run_gh):
        result = sm.gh_list_stale_closed_sm_issues("jcronq/alice")

    # Only the non-terminal issue survives.
    assert [i["number"] for i in result] == [91]
    # Verify the query was scoped to --state closed with the correct
    # non-terminal label set.
    args = captured[0]
    assert "--state" in args and args[args.index("--state") + 1] == "closed"
    search_idx = args.index("--search")
    search_str = args[search_idx + 1]
    assert search_str.startswith("is:issue label:")
    # The label list must be exactly the non-terminal set, comma-joined,
    # sorted (deterministic for testability).
    expected_terms = ",".join(sorted(sm.NON_TERMINAL_SM_LABELS))
    assert search_str == f"is:issue label:{expected_terms}"
    # And the terminals must NOT appear.
    assert "sm:done" not in search_str
    assert "sm:rejected" not in search_str


def test_gh_list_sm_issues_filters_pull_requests() -> None:
    """``gh issue list`` returns BOTH ISSUE and PULL_REQUEST rows when a PR
    carries a matching label. The client-side filter in ``gh_list_sm_issues``
    must drop PRs so the draft handler never emits a triage surface for a
    merged PR (regression for the jcronq/alice#43 false-surface bug — see
    research/2026-05-23-dispatcher-false-surface-bug).
    """
    payload = [
        # Legit open issue at sm:draft — must be kept.
        {
            "number": 200,
            "title": "real draft issue",
            "labels": [{"name": "sm:draft"}, {"name": "art:code"}],
            "author": {"login": "jcronq"},
            "createdAt": "2026-05-22T10:00:00Z",
            "type": "ISSUE",
        },
        # A PR that happens to carry sm:draft (e.g. label survived a
        # merge or was applied manually). Must be filtered out.
        {
            "number": 43,
            "title": "speaking: switch Task interception from can_use_tool to PreToolUse hook",
            "labels": [{"name": "sm:draft"}],
            "author": {"login": "jcronq"},
            "createdAt": "2026-05-11T10:00:00Z",
            "type": "PULL_REQUEST",
        },
    ]

    def fake_run_gh(args: list[str], *, timeout: int = 60) -> str:
        # Simulate GitHub honoring the ``is:issue`` qualifier server-side:
        # when the search string includes it, PR rows are excluded by the
        # API. The production code now relies on this instead of a
        # client-side ``type == "ISSUE"`` filter (which depended on the
        # ``--json type`` field unrecognized by gh 2.92).
        search_idx = args.index("--search")
        if "is:issue" in args[search_idx + 1]:
            return json.dumps([p for p in payload if p.get("type") == "ISSUE"])
        return json.dumps(payload)

    import unittest.mock as _mock

    with _mock.patch.object(sm, "_run_gh", fake_run_gh):
        result = sm.gh_list_sm_issues("jcronq/alice")

    # Only the real issue survives — the PR is dropped.
    assert [i["number"] for i in result] == [200]
    assert all(i.get("type") == "ISSUE" for i in result)


def test_sweep_done_line_includes_swept_counter(state_path: pathlib.Path) -> None:
    """The done log line must include ``swept=N`` — Phase 1.6 contract."""
    logged: list[str] = []
    sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda _r: [],
        list_stale_closed=lambda _r: [],
        post_comment=Recorder(),
        edit_labels=LabelRecorder(),
        close_issue=CloseRecorder(),
        find_linked_pr=_no_pr,
        pr_merge_status=_no_call,
        master_ci_status=_no_call,
        now_iso=_frozen_now,
        log=logged.append,
    )
    done_line = [line for line in logged if line.startswith("[sm-dispatcher] done")]
    assert done_line, f"expected a done line in: {logged!r}"
    assert "swept=0" in done_line[0]


# ---------------------------------------------------------------------------
# Phase 2 — auto-spawn claude agents on sm:selected
# ---------------------------------------------------------------------------


class FakePopen:
    """Minimal stand-in for ``subprocess.Popen``.

    Records what it was called with and exposes a fake ``pid``. The
    dispatcher only needs ``proc.pid`` post-spawn; the fake never
    actually runs anything.
    """

    next_pid = 90000

    def __init__(self, args, **kwargs):
        self.args = args
        self.kwargs = kwargs
        self.pid = FakePopen.next_pid
        FakePopen.next_pid += 1
        # The dispatcher closes its end of stdin/stdout/stderr after
        # construction. We don't need to model that.


def test_phase2_spawn_fires_on_code_artifact_with_no_prior_spawn(
    state_path,
    tmp_path,
) -> None:
    """sm:selected + art:config_change + no [SM] spawn-started → fires
    Popen, posts spawn-started, writes pidfile and prompt.txt.

    Issue #186 cutover + issue #620 re-cutover: ``(sm:selected,
    art:code)`` routes to the v1 worker pool with the designer-cli
    agent spec (covered separately by
    ``test_phase2_selected_art_code_routes_to_worker_lane_with_designer_cli``);
    the v1 code-worker pool also fires on ``art:config_change`` and
    the research artifact rows.
    """
    spawn_dir = tmp_path / "spawns"
    spawn_dir.mkdir()
    recorder = Recorder()
    popens: list[FakePopen] = []

    def popen(*args, **kwargs):
        p = FakePopen(*args, **kwargs)
        popens.append(p)
        return p

    def spawn(issue, art_label, repo):
        return sm.spawn_agent(
            issue,
            art_label,
            repo,
            spawn_dir=spawn_dir,
            claude_bin="/usr/bin/claude",
            post_comment=recorder,
            popen=popen,
            now_iso=_frozen_now,
            log=lambda _m: None,
        )

    issues = [
        _make_issue(
            200, sm_labels=("sm:selected",), art_labels=("art:config_change",)
        )
    ]

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        list_issues=lambda _r: issues,
        list_stale_closed=lambda _r: [],
        post_comment=recorder,
        edit_labels=LabelRecorder(),
        close_issue=CloseRecorder(),
        find_linked_pr=_no_pr,
        pr_merge_status=_no_call,
        master_ci_status=_no_call,
        count_running=lambda: 0,
        spawn=spawn,
        proactive_reap=lambda: (0, 0),
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.spawned == 1
    assert popens, "expected Popen to be called"
    # Popen launched claude with --print and a pre-minted --session-id
    # (issue #137 — capture worker session for the viewer trace).
    cmd = popens[0].args
    assert cmd[0].endswith("claude")
    assert "--print" in cmd
    assert "--session-id" in cmd
    sid_idx = cmd.index("--session-id")
    assert sid_idx + 1 < len(cmd), "expected a UUID after --session-id"
    # Detached from controlling terminal.
    assert popens[0].kwargs.get("start_new_session") is True
    # Two comments on #200: dispatcher-hello + [SM] spawn-started.
    bodies = [b for _r, n, b in recorder.posted if n == 200]
    assert any(b.startswith("[SM] dispatcher-hello") for b in bodies)
    assert any(b.startswith("[SM] spawn-started") for b in bodies)
    started = [b for b in bodies if b.startswith("[SM] spawn-started")][0]
    assert "task=#200" in started
    assert "artifact=art:config_change" in started
    assert "runtime=claude-cli" in started
    # spawn dir contains prompt.txt + pidfile + session_id (#137).
    spawn_subdirs = [
        d for d in spawn_dir.iterdir() if d.is_dir() and d.name.startswith("spawn-")
    ]
    assert len(spawn_subdirs) == 1
    assert (spawn_subdirs[0] / "prompt.txt").is_file()
    assert (spawn_subdirs[0] / "pidfile").is_file()
    sid_file = spawn_subdirs[0] / "session_id"
    assert sid_file.is_file()
    # And it matches the value passed to --session-id.
    assert sid_file.read_text().strip() == cmd[sid_idx + 1]
    prompt = (spawn_subdirs[0] / "prompt.txt").read_text()
    # Config-worker framing. Phase 4 of #194 (#321) made the role tag
    # derive from the registered AgentSpec's ``name`` (config-worker
    # for the art:config_change row) — the legacy ``code-worker``
    # label is gone. ``Closes #200`` is no longer interpolated into
    # the rule text; the worker reads the issue number from the
    # ``Issue: #200`` header instead. Compare with the golden fixture
    # in ``tests/fixtures/spawn_prompts/`` for the exact rendering.
    assert "config-worker" in prompt
    assert "open a pr" in prompt.lower()
    assert "Issue: #200" in prompt
    assert "Closes #<issue_number>" in prompt
    assert "Never pass ``--no-verify``" in prompt


# ---------------------------------------------------------------------------
# Issue #620 — designer-cli model argv plumbing + design task framing
# ---------------------------------------------------------------------------


def test_phase2_spawn_agent_argv_contains_model_override_for_designer_cli(
    state_path,
    tmp_path,
) -> None:
    """Issue #620 — when the SPAWN_MAP row carries a non-empty ``model``
    field, :func:`spawn_agent` must append ``--model <name>`` to the
    ``claude --print`` argv. Pins the model-plumbing contract so a
    future SPAWN_MAP edit that drops the field surfaces here (the
    production row for ``(sm:selected, art:code)`` pins
    ``claude-sonnet-5`` via this field)."""
    spawn_dir = tmp_path / "spawns"
    spawn_dir.mkdir()
    recorder = Recorder()
    popens: list[FakePopen] = []

    def popen(*args, **kwargs):
        p = FakePopen(*args, **kwargs)
        popens.append(p)
        return p

    def spawn(issue, art_label, repo):
        return sm.spawn_agent(
            issue,
            art_label,
            repo,
            spawn_dir=spawn_dir,
            claude_bin="/usr/bin/claude",
            post_comment=recorder,
            popen=popen,
            now_iso=_frozen_now,
            log=lambda _m: None,
        )

    issues = [_make_issue(620, art_labels=("art:code",))]

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        list_issues=lambda _r: issues,
        list_stale_closed=lambda _r: [],
        post_comment=recorder,
        edit_labels=LabelRecorder(),
        close_issue=CloseRecorder(),
        find_linked_pr=_no_pr,
        pr_merge_status=_no_call,
        master_ci_status=_no_call,
        has_live_spawn=lambda _n: False,
        count_running=lambda: 0,
        spawn=spawn,
        has_live_thinking_spawn=lambda _n: False,
        count_running_thinking=lambda: 0,
        spawn_thinking=_no_call,
        proactive_reap=lambda: (0, 0),
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.spawned == 1
    assert popens, "expected Popen to be called"
    cmd = popens[0].args
    assert cmd[0].endswith("claude")
    assert "--print" in cmd
    # --model is threaded through from the SPAWN_MAP row's ``model``
    # field — the production row pins claude-sonnet-5.
    assert "--model" in cmd
    model_idx = cmd.index("--model")
    assert cmd[model_idx + 1] == "claude-sonnet-5"


def test_spawn_agent_argv_omits_model_flag_when_row_has_no_model(
    state_path,
    tmp_path,
) -> None:
    """Issue #620 — rows without a ``model`` field (every v1 worker row
    except the post-#620 designer-cli one) must NOT get ``--model`` in
    their argv. Catches a regression where the plumbing accidentally
    always adds the flag."""
    spawn_dir = tmp_path / "spawns"
    spawn_dir.mkdir()
    recorder = Recorder()
    popens: list[FakePopen] = []

    def popen(*args, **kwargs):
        p = FakePopen(*args, **kwargs)
        popens.append(p)
        return p

    def spawn(issue, art_label, repo):
        return sm.spawn_agent(
            issue,
            art_label,
            repo,
            spawn_dir=spawn_dir,
            claude_bin="/usr/bin/claude",
            post_comment=recorder,
            popen=popen,
            now_iso=_frozen_now,
            log=lambda _m: None,
        )

    issues = [
        _make_issue(
            621, sm_labels=("sm:selected",), art_labels=("art:config_change",)
        )
    ]

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        list_issues=lambda _r: issues,
        list_stale_closed=lambda _r: [],
        post_comment=recorder,
        edit_labels=LabelRecorder(),
        close_issue=CloseRecorder(),
        find_linked_pr=_no_pr,
        pr_merge_status=_no_call,
        master_ci_status=_no_call,
        count_running=lambda: 0,
        spawn=spawn,
        proactive_reap=lambda: (0, 0),
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.spawned == 1
    cmd = popens[0].args
    assert "--model" not in cmd


def test_compose_spawn_prompt_renders_designer_cli_design_framing() -> None:
    """Issue #620 — :func:`compose_spawn_prompt` for the designer-cli
    row renders the design task-framing (contains ``design-ready``,
    writes the vault note, exits without opening a PR). Pins the
    structural invariant: the design agent must NEVER be told to open
    a PR, even transitively via the generic worker trailer."""
    row = sm.SPAWN_MAP[("sm:selected", "art:code")]
    issue = {
        "number": 620,
        "title": "sm-dispatcher: route art:code design phase to Sonnet subagent",
        "body": "Design the cutover.",
        "labels": [{"name": "art:code"}],
        "author": {"login": "jcronq"},
    }
    rendered = sm.compose_spawn_prompt(issue, row)
    # Design-ready contract.
    assert "design-ready" in rendered
    assert "cortex-memory/designs/" in rendered
    # Must carry an explicit "do NOT open a PR" instruction (any
    # "open a PR" string that survives in the prompt has to be the
    # negated form). Pins the design-agent contract.
    assert "Do NOT open a PR" in rendered
    # The build-phase ``pr_url`` emission never appears in a design
    # prompt — that's the build worker's output contract, not the
    # designer's.
    assert "pr_url" not in rendered
    # Design-only role framing.
    assert "designer-cli" in rendered
    # Safety: no "self-merge" wording on a design agent.
    assert "Self-merge" not in rendered


def test_phase2_spawn_fires_on_research_note_with_writer_template(
    state_path,
    tmp_path,
) -> None:
    """sm:selected + art:research_note → spawn uses research-writer role."""
    spawn_dir = tmp_path / "spawns"
    spawn_dir.mkdir()
    recorder = Recorder()
    popens: list[FakePopen] = []

    def popen(*args, **kwargs):
        p = FakePopen(*args, **kwargs)
        popens.append(p)
        return p

    def spawn(issue, art_label, repo):
        return sm.spawn_agent(
            issue,
            art_label,
            repo,
            spawn_dir=spawn_dir,
            claude_bin="/usr/bin/claude",
            post_comment=recorder,
            popen=popen,
            now_iso=_frozen_now,
            log=lambda _m: None,
        )

    issues = [
        _make_issue(
            201, sm_labels=("sm:selected",), art_labels=("art:research_note",)
        )
    ]

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        list_issues=lambda _r: issues,
        list_stale_closed=lambda _r: [],
        post_comment=recorder,
        edit_labels=LabelRecorder(),
        close_issue=CloseRecorder(),
        find_linked_pr=_no_pr,
        pr_merge_status=_no_call,
        master_ci_status=_no_call,
        count_running=lambda: 0,
        spawn=spawn,
        proactive_reap=lambda: (0, 0),
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.spawned == 1
    assert len(popens) == 1
    spawn_subdirs = [
        d for d in spawn_dir.iterdir() if d.is_dir() and d.name.startswith("spawn-")
    ]
    prompt = (spawn_subdirs[0] / "prompt.txt").read_text()
    # Phase 4 of #194 (#321) made the role tag derive from the
    # registered AgentSpec's ``name`` (``research-writer``) and the
    # behavioral-rule blocks come from
    # :data:`core.agent_library.agents._RESEARCH_WRITER_RULES`. The
    # "transition selected → done" instruction now lives inside the
    # ``transition-to-done-on-completion`` constraint block — see the
    # golden fixture for the exact rendering.
    assert "research-writer" in prompt
    assert "research note at" in prompt
    assert "``sm:selected`` → ``sm:done``" in prompt
    started = [
        b for _r, n, b in recorder.posted if n == 201 and "spawn-started" in b
    ][0]
    assert "artifact=art:research_note" in started


def test_phase2_live_spawn_dir_skips_new_spawn(
    state_path,
    tmp_path,
) -> None:
    """Issue with a live spawn-<n>-* dir → no second spawn.

    Issue #115: the previous contract dedup-ed on the
    ``[SM] spawn-started`` audit comment alone. The new contract is
    that the live spawn dir is ground truth — a comment alone is not
    enough to skip.
    """
    import os as _os

    spawn_dir = tmp_path / "spawns"
    spawn_dir.mkdir()
    # Pre-create a live spawn dir for #202, pidfile pointing at this
    # very process (guaranteed alive for the duration of the test).
    live_spawn = spawn_dir / "spawn-202-1778600000"
    live_spawn.mkdir()
    (live_spawn / "pidfile").write_text(str(_os.getpid()))

    recorder = Recorder()
    popens: list[FakePopen] = []

    def popen(*args, **kwargs):
        p = FakePopen(*args, **kwargs)
        popens.append(p)
        return p

    def spawn(issue, art_label, repo):
        return sm.spawn_agent(
            issue,
            art_label,
            repo,
            spawn_dir=spawn_dir,
            popen=popen,
            post_comment=recorder,
            now_iso=_frozen_now,
            log=lambda _m: None,
        )

    issues = [
        _make_issue(
            202, sm_labels=("sm:selected",), art_labels=("art:config_change",)
        )
    ]

    # Pre-seed dedup so the hello doesn't post either; we're testing
    # spawn dedup, not hello dedup.
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps({"version": sm.STATE_VERSION, "hello_commented": [202]})
    )

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        list_issues=lambda _r: issues,
        list_stale_closed=lambda _r: [],
        post_comment=recorder,
        edit_labels=LabelRecorder(),
        close_issue=CloseRecorder(),
        find_linked_pr=_no_pr,
        pr_merge_status=_no_call,
        master_ci_status=_no_call,
        has_live_spawn=lambda n: sm.has_live_spawn_for_issue(n, spawn_dir),
        count_running=lambda: 1,
        spawn=spawn,
        proactive_reap=lambda: (0, 0),
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.spawned == 0
    assert popens == []
    # No new [SM] spawn-started comment posted.
    new_starts = [b for _r, _n, b in recorder.posted if "spawn-started" in b]
    assert new_starts == []
    # Live dir was not reaped.
    assert live_spawn.exists()


def test_phase2_stale_spawn_dir_falls_through_and_respawns(
    state_path,
    tmp_path,
) -> None:
    """Issue with only a dead-pidfile spawn-<n>-* dir → reap + new spawn.

    Issue #115: this is the worker-died-mid-flight recovery case.
    The historic ``[SM] spawn-started`` audit comment is irrelevant —
    the dispatcher checks the spawn dir, finds a dead PID, moves the
    stale dir to ``.finished/``, and proceeds to spawn.
    """
    spawn_dir = tmp_path / "spawns"
    spawn_dir.mkdir()
    # Pre-create a stale spawn dir for #203 with a PID that's
    # effectively guaranteed dead (kernel pid_max + 1).
    stale_spawn = spawn_dir / "spawn-203-1778500000"
    stale_spawn.mkdir()
    (stale_spawn / "pidfile").write_text("99999999")

    recorder = Recorder()
    popens: list[FakePopen] = []

    def popen(*args, **kwargs):
        p = FakePopen(*args, **kwargs)
        popens.append(p)
        return p

    def spawn(issue, art_label, repo):
        return sm.spawn_agent(
            issue,
            art_label,
            repo,
            spawn_dir=spawn_dir,
            popen=popen,
            post_comment=recorder,
            now_iso=_frozen_now,
            log=lambda _m: None,
        )

    issues = [
        _make_issue(
            203, sm_labels=("sm:selected",), art_labels=("art:config_change",)
        )
    ]

    # Pre-seed dedup so the hello doesn't post either.
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps({"version": sm.STATE_VERSION, "hello_commented": [203]})
    )

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        list_issues=lambda _r: issues,
        list_stale_closed=lambda _r: [],
        post_comment=recorder,
        edit_labels=LabelRecorder(),
        close_issue=CloseRecorder(),
        find_linked_pr=_no_pr,
        pr_merge_status=_no_call,
        master_ci_status=_no_call,
        has_live_spawn=lambda n: sm.has_live_spawn_for_issue(n, spawn_dir),
        count_running=lambda: 0,
        spawn=spawn,
        proactive_reap=lambda: (0, 0),
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.spawned == 1
    assert len(popens) == 1
    # Stale dir was reaped into .finished/.
    assert not stale_spawn.exists()
    assert (spawn_dir / ".finished" / stale_spawn.name).exists()
    # A fresh spawn-started comment was posted by the new worker spawn.
    new_starts = [b for _r, _n, b in recorder.posted if "spawn-started" in b]
    assert len(new_starts) == 1
    assert "task=#203" in new_starts[0]


def test_phase2_concurrency_cap_queues_excess_spawns(
    state_path,
    tmp_path,
) -> None:
    """3 sm:selected issues + MAX=2 → 2 spawned, 3rd skipped."""
    spawn_dir = tmp_path / "spawns"
    spawn_dir.mkdir()
    recorder = Recorder()
    popens: list[FakePopen] = []

    running_count = {"n": 0}

    def popen(*args, **kwargs):
        p = FakePopen(*args, **kwargs)
        popens.append(p)
        # Each new spawn bumps the apparent running count.
        running_count["n"] += 1
        return p

    def spawn(issue, art_label, repo):
        return sm.spawn_agent(
            issue,
            art_label,
            repo,
            spawn_dir=spawn_dir,
            popen=popen,
            post_comment=recorder,
            now_iso=_frozen_now,
            log=lambda _m: None,
        )

    issues = [
        _make_issue(
            301 + i,
            sm_labels=("sm:selected",),
            art_labels=("art:config_change",),
        )
        for i in range(3)
    ]

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        list_issues=lambda _r: issues,
        list_stale_closed=lambda _r: [],
        post_comment=recorder,
        edit_labels=LabelRecorder(),
        close_issue=CloseRecorder(),
        find_linked_pr=_no_pr,
        pr_merge_status=_no_call,
        master_ci_status=_no_call,
        count_running=lambda: running_count["n"],
        spawn=spawn,
        proactive_reap=lambda: (0, 0),
        max_concurrent_spawns=2,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.spawned == 2
    assert len(popens) == 2
    spawned_nums = [n for n, _a, _id in report.spawn_records]
    # First two in iteration order.
    assert spawned_nums == [301, 302]


def test_phase2_untrusted_author_skipped_before_spawn(
    state_path,
    tmp_path,
) -> None:
    """Trust filter applies before spawn — untrusted author → no spawn."""
    spawn_dir = tmp_path / "spawns"
    spawn_dir.mkdir()
    recorder = Recorder()
    popens: list[FakePopen] = []

    def popen(*args, **kwargs):
        p = FakePopen(*args, **kwargs)
        popens.append(p)
        return p

    def spawn(issue, art_label, repo):
        return sm.spawn_agent(
            issue,
            art_label,
            repo,
            spawn_dir=spawn_dir,
            popen=popen,
            post_comment=recorder,
            now_iso=_frozen_now,
            log=lambda _m: None,
        )

    issues = [
        _make_issue(
            401,
            sm_labels=("sm:selected",),
            art_labels=("art:code",),
            author="random-drive-by",
        )
    ]

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        list_issues=lambda _r: issues,
        list_stale_closed=lambda _r: [],
        post_comment=recorder,
        edit_labels=LabelRecorder(),
        close_issue=CloseRecorder(),
        find_linked_pr=_no_pr,
        pr_merge_status=_no_call,
        master_ci_status=_no_call,
        count_running=lambda: 0,
        spawn=spawn,
        proactive_reap=lambda: (0, 0),
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.spawned == 0
    assert popens == []
    # Trust rejection counted exactly once (not double-counted in
    # spawn pass).
    assert report.skipped_trust == 1


def test_phase2_unrecognized_artifact_label_skips_spawn(
    state_path,
    tmp_path,
) -> None:
    """art:* passes trust but isn't in SPAWN_MAP → no spawn, log line.

    Strategy: shrink SPAWN_MAP via monkeypatch so a trusted ``art:code``
    issue passes the trust filter (which uses the unchanged
    ART_LABEL_WHITELIST) but hits the "no spawn config" branch inside
    :func:`_process_selected`.
    """
    import unittest.mock as mock

    spawn_dir = tmp_path / "spawns"
    spawn_dir.mkdir()
    recorder = Recorder()
    popens: list[FakePopen] = []
    logged: list[str] = []

    def popen(*args, **kwargs):
        p = FakePopen(*args, **kwargs)
        popens.append(p)
        return p

    def spawn(issue, art_label, repo):
        return sm.spawn_agent(
            issue,
            art_label,
            repo,
            spawn_dir=spawn_dir,
            popen=popen,
            post_comment=recorder,
            now_iso=_frozen_now,
            log=lambda _m: None,
        )

    issues = [
        _make_issue(501, sm_labels=("sm:selected",), art_labels=("art:code",))
    ]

    # SPAWN_MAP without art:code → trust passes (art:code is in the
    # whitelist) but spawn lookup misses.
    with mock.patch.object(sm, "SPAWN_MAP", {}):
        exit_code, report = sm.run(
            repo="jcronq/alice",
            state_path=state_path,
            list_issues=lambda _r: issues,
            list_stale_closed=lambda _r: [],
            post_comment=recorder,
            edit_labels=LabelRecorder(),
            close_issue=CloseRecorder(),
            find_linked_pr=_no_pr,
            pr_merge_status=_no_call,
            master_ci_status=_no_call,
            count_running=lambda: 0,
            spawn=spawn,
            proactive_reap=lambda: (0, 0),
            now_iso=_frozen_now,
            log=logged.append,
        )

    assert exit_code == 0
    assert report.spawned == 0
    assert popens == []
    assert any(
        "unrecognized artifact 'art:code'" in m for m in logged
    ), f"expected log line, got: {logged!r}"


def test_phase2_dry_run_logs_spawn_intent_without_popen(
    state_path,
    tmp_path,
) -> None:
    """--dry-run path: spawn pass reports intent and prompt preview but
    never calls Popen or posts the [SM] spawn-started comment.
    """
    spawn_dir = tmp_path / "spawns"
    spawn_dir.mkdir()
    recorder = Recorder()
    popens: list[FakePopen] = []
    logged: list[str] = []

    def popen(*args, **kwargs):
        p = FakePopen(*args, **kwargs)
        popens.append(p)
        return p

    def spawn(issue, art_label, repo):
        return sm.spawn_agent(
            issue,
            art_label,
            repo,
            spawn_dir=spawn_dir,
            popen=popen,
            post_comment=recorder,
            now_iso=_frozen_now,
            log=lambda _m: None,
        )

    issues = [
        _make_issue(
            601, sm_labels=("sm:selected",), art_labels=("art:config_change",)
        )
    ]

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        list_issues=lambda _r: issues,
        list_stale_closed=lambda _r: [],
        post_comment=recorder,
        edit_labels=LabelRecorder(),
        close_issue=CloseRecorder(),
        find_linked_pr=_no_pr,
        pr_merge_status=_no_call,
        master_ci_status=_no_call,
        count_running=lambda: 0,
        spawn=spawn,
        proactive_reap=lambda: (0, 0),
        dry_run=True,
        now_iso=_frozen_now,
        log=logged.append,
    )

    assert exit_code == 0
    assert report.spawned == 1
    assert popens == []
    # No [SM] spawn-started posted in dry-run.
    assert not any("spawn-started" in b for _r, _n, b in recorder.posted)
    assert any("DRY-RUN would spawn worker on #601" in m for m in logged)
    assert any("DRY-RUN prompt preview" in m for m in logged)
    # spawn_records reflects intent.
    assert report.spawn_records == [(601, "art:config_change", "<dry-run>")]


def test_phase2_done_line_includes_spawned_counter(state_path) -> None:
    logged: list[str] = []
    sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda _r: [],
        list_stale_closed=lambda _r: [],
        post_comment=Recorder(),
        edit_labels=LabelRecorder(),
        close_issue=CloseRecorder(),
        find_linked_pr=_no_pr,
        pr_merge_status=_no_call,
        master_ci_status=_no_call,
        now_iso=_frozen_now,
        log=logged.append,
    )
    done = [line for line in logged if line.startswith("[sm-dispatcher] done")]
    assert done, logged
    assert "spawned=0" in done[0]


def test_phase2_count_running_spawns_reaps_dead_pidfiles(tmp_path) -> None:
    """count_running_spawns marks dead PIDs and moves their dirs to .finished/."""
    spawn_dir = tmp_path / "spawns"
    spawn_dir.mkdir()

    # Live pidfile — use this very process.
    live = spawn_dir / "spawn-alive"
    live.mkdir()
    (live / "pidfile").write_text(str(__import__("os").getpid()))

    # Dead pidfile — pick a PID extremely unlikely to be live. We use
    # the kernel's max + 1 (effectively impossible).
    dead = spawn_dir / "spawn-dead"
    dead.mkdir()
    (dead / "pidfile").write_text("99999999")

    live_count = sm.count_running_spawns(spawn_dir)
    assert live_count == 1
    # Dead dir got moved into .finished/.
    assert not dead.exists()
    finished = spawn_dir / ".finished" / "spawn-dead"
    assert finished.exists()


# ---------------------------------------------------------------------------
# Issue #137 — worker session JSONL capture on reap


def test_reap_copies_session_jsonl_into_spawn_dir(tmp_path) -> None:
    """When a spawn dir has a session_id pointing at a JSONL in the
    fake projects dir, _reap_spawn_dir copies it into ``session.jsonl``
    before the rename so the finished spawn dir is self-contained."""
    spawn_dir = tmp_path / "spawns"
    spawn_dir.mkdir()
    fake_projects = tmp_path / "fake-claude-projects"
    fake_projects.mkdir()

    sid = "11111111-2222-3333-4444-555555555555"
    project_subdir = fake_projects / "-some-cwd"
    project_subdir.mkdir()
    src = project_subdir / f"{sid}.jsonl"
    src.write_text('{"type":"user","message":{"content":"hi"}}\n')

    dead = spawn_dir / "spawn-9-1"
    dead.mkdir()
    (dead / "pidfile").write_text("99999999")  # PID definitely not alive
    (dead / sm.SESSION_ID_FILENAME).write_text(sid)

    finished_root = spawn_dir / ".finished"
    sm._reap_spawn_dir(dead, finished_root, projects_dir=fake_projects)

    moved = finished_root / "spawn-9-1"
    assert moved.is_dir()
    assert (moved / sm.SESSION_JSONL_FILENAME).is_file()
    assert (moved / sm.SESSION_JSONL_FILENAME).read_text().startswith('{"type":"user"')


def test_reap_without_session_id_is_noop(tmp_path) -> None:
    """A spawn dir that pre-dates issue #137 (no session_id file) reaps
    cleanly without trying to copy any JSONL."""
    spawn_dir = tmp_path / "spawns"
    spawn_dir.mkdir()
    fake_projects = tmp_path / "fake-claude-projects"
    fake_projects.mkdir()

    dead = spawn_dir / "spawn-9-1"
    dead.mkdir()
    (dead / "pidfile").write_text("99999999")

    finished_root = spawn_dir / ".finished"
    sm._reap_spawn_dir(dead, finished_root, projects_dir=fake_projects)

    moved = finished_root / "spawn-9-1"
    assert moved.is_dir()
    assert not (moved / sm.SESSION_JSONL_FILENAME).exists()


def test_reap_session_id_present_but_jsonl_missing_logs_and_continues(
    tmp_path,
) -> None:
    """Session id is set but the JSONL doesn't exist (worker crashed
    before persisting). Reap completes without raising; nothing is
    copied."""
    spawn_dir = tmp_path / "spawns"
    spawn_dir.mkdir()
    fake_projects = tmp_path / "fake-claude-projects"
    fake_projects.mkdir()

    dead = spawn_dir / "spawn-9-1"
    dead.mkdir()
    (dead / "pidfile").write_text("99999999")
    (dead / sm.SESSION_ID_FILENAME).write_text("nonexistent-session-id")

    finished_root = spawn_dir / ".finished"
    logged: list[str] = []
    sm._reap_spawn_dir(
        dead, finished_root, projects_dir=fake_projects, log=logged.append
    )

    moved = finished_root / "spawn-9-1"
    assert moved.is_dir()
    assert not (moved / sm.SESSION_JSONL_FILENAME).exists()
    assert any("no session JSONL found" in m for m in logged)


def test_phase2_has_live_spawn_for_issue_matches_by_issue_number(
    tmp_path,
) -> None:
    """has_live_spawn_for_issue is scoped to ``spawn-<N>-*`` dirs and
    reaps stale matches into ``.finished/``.

    Issue #115 contract: a live spawn dir for the issue → True
    (dedup). Only-stale matches → False, and the stale dirs are reaped.
    A live dir for an unrelated issue must not satisfy a check for
    this issue.
    """
    import os as _os

    spawn_dir = tmp_path / "spawns"
    spawn_dir.mkdir()

    # #100: live dir (this process) — should dedup.
    live_100 = spawn_dir / "spawn-100-1"
    live_100.mkdir()
    (live_100 / "pidfile").write_text(str(_os.getpid()))

    # #200: stale dir (impossible PID) — should not dedup.
    stale_200 = spawn_dir / "spawn-200-1"
    stale_200.mkdir()
    (stale_200 / "pidfile").write_text("99999999")

    # #300: no spawn dir at all — should not dedup.

    assert sm.has_live_spawn_for_issue(100, spawn_dir) is True
    # #100's live dir is preserved.
    assert live_100.exists()

    assert sm.has_live_spawn_for_issue(200, spawn_dir) is False
    # #200's stale dir was reaped into .finished/.
    assert not stale_200.exists()
    assert (spawn_dir / ".finished" / "spawn-200-1").exists()

    assert sm.has_live_spawn_for_issue(300, spawn_dir) is False

    # Per-issue scoping: the live dir for #100 must not satisfy a
    # liveness check for an unrelated issue number whose digits
    # happen to overlap.
    assert sm.has_live_spawn_for_issue(101, spawn_dir) is False
    assert sm.has_live_spawn_for_issue(1, spawn_dir) is False


# ---------------------------------------------------------------------------
# Issue #142 — proactive reap of stale active/ spawn dirs


def _dead_spawn_dir(spawn_dir: pathlib.Path, name: str) -> pathlib.Path:
    """Create a spawn dir with a pidfile pointing at a definitely-dead PID."""
    d = spawn_dir / name
    d.mkdir()
    # kernel pid_max + 1; effectively impossible to be live.
    (d / "pidfile").write_text("99999999")
    return d


def test_proactive_reap_terminal_issue_reaps_dead_dir(tmp_path) -> None:
    """Dead spawn dir whose issue is at sm:done → moved to .finished/."""
    spawn_dir = tmp_path / "spawns"
    spawn_dir.mkdir()
    dead = _dead_spawn_dir(spawn_dir, "spawn-135-1778637042")

    def get_issue(number: int) -> dict | None:
        assert number == 135
        return {
            "number": 135,
            "state": "CLOSED",
            "labels": [{"name": "sm:done"}, {"name": "art:code"}],
        }

    logged: list[str] = []
    reaped, stuck = sm.proactive_reap_dead_spawns(
        spawn_dir, get_issue=get_issue, log=logged.append
    )

    assert reaped == 1
    assert stuck == 0
    assert not dead.exists()
    assert (spawn_dir / ".finished" / "spawn-135-1778637042").exists()


def test_proactive_reap_stuck_spawn_stays_in_place(tmp_path) -> None:
    """Dead spawn dir + issue still at sm:selected → not reaped, warning logged."""
    spawn_dir = tmp_path / "spawns"
    spawn_dir.mkdir()
    dead = _dead_spawn_dir(spawn_dir, "spawn-203-1778500000")

    def get_issue(number: int) -> dict | None:
        return {
            "number": 203,
            "state": "OPEN",
            "labels": [{"name": "sm:selected"}, {"name": "art:code"}],
        }

    logged: list[str] = []
    reaped, stuck = sm.proactive_reap_dead_spawns(
        spawn_dir, get_issue=get_issue, log=logged.append
    )

    assert reaped == 0
    assert stuck == 1
    # Spawn dir is still in active/ for human review.
    assert dead.exists()
    assert not (spawn_dir / ".finished" / dead.name).exists()
    # Warning was logged.
    assert any(
        "WARNING" in m and "#203" in m for m in logged
    ), f"expected WARNING for stuck #203 in: {logged!r}"


def test_proactive_reap_live_spawn_untouched(tmp_path) -> None:
    """Live spawn dir is never touched, regardless of issue state."""
    import os as _os

    spawn_dir = tmp_path / "spawns"
    spawn_dir.mkdir()
    live = spawn_dir / "spawn-400-1778700000"
    live.mkdir()
    (live / "pidfile").write_text(str(_os.getpid()))

    calls: list[int] = []

    def get_issue(number: int) -> dict | None:
        calls.append(number)
        return {
            "number": number,
            "state": "CLOSED",
            "labels": [{"name": "sm:done"}],
        }

    reaped, stuck = sm.proactive_reap_dead_spawns(
        spawn_dir, get_issue=get_issue, log=lambda _m: None
    )

    assert reaped == 0
    assert stuck == 0
    # Live dir untouched and get_issue never consulted (no reason to ask).
    assert live.exists()
    assert calls == []


def test_proactive_reap_progressed_issue_reaps_dead_dir(tmp_path) -> None:
    """Dead spawn dir + issue at sm:reviewing (PR is open) → reaped.

    The worker did its job — the dead pid is just init having reaped
    the long-since-finished subprocess. No human review needed.
    """
    spawn_dir = tmp_path / "spawns"
    spawn_dir.mkdir()
    dead = _dead_spawn_dir(spawn_dir, "spawn-150-1778640000")

    def get_issue(number: int) -> dict | None:
        return {
            "number": 150,
            "state": "OPEN",
            "labels": [{"name": "sm:reviewing"}, {"name": "art:code"}],
        }

    reaped, stuck = sm.proactive_reap_dead_spawns(
        spawn_dir, get_issue=get_issue, log=lambda _m: None
    )

    assert reaped == 1
    assert stuck == 0
    assert not dead.exists()
    assert (spawn_dir / ".finished" / "spawn-150-1778640000").exists()


def test_proactive_reap_unfetchable_issue_leaves_dir_alone(tmp_path) -> None:
    """If get_issue returns None (gh error / 404), the dir is left in place
    for retry on the next cycle."""
    spawn_dir = tmp_path / "spawns"
    spawn_dir.mkdir()
    dead = _dead_spawn_dir(spawn_dir, "spawn-999-1778600000")

    logged: list[str] = []
    reaped, stuck = sm.proactive_reap_dead_spawns(
        spawn_dir, get_issue=lambda _n: None, log=logged.append
    )

    assert reaped == 0
    assert stuck == 0
    assert dead.exists()
    assert any("could not fetch" in m for m in logged)


def test_proactive_reap_skips_non_canonical_dir_name(tmp_path) -> None:
    """A subdir that doesn't match ``spawn-<N>-<ts>`` is skipped — defensive
    against random files / future-format dirs."""
    spawn_dir = tmp_path / "spawns"
    spawn_dir.mkdir()
    bogus = spawn_dir / "not-a-spawn-dir"
    bogus.mkdir()
    (bogus / "pidfile").write_text("99999999")

    calls: list[int] = []

    def get_issue(number: int) -> dict | None:
        calls.append(number)
        return None

    reaped, stuck = sm.proactive_reap_dead_spawns(
        spawn_dir, get_issue=get_issue, log=lambda _m: None
    )

    assert reaped == 0
    assert stuck == 0
    assert bogus.exists()
    # No lookup attempted for an unparseable name.
    assert calls == []


def test_proactive_reap_run_integration_invokes_callable(state_path) -> None:
    """run() invokes the injected proactive_reap once per cycle, before
    issue processing."""
    calls: list[int] = []

    def fake_reap() -> tuple[int, int]:
        calls.append(1)
        return (2, 1)

    recorder = Recorder()
    exit_code, _report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda _r: [],
        list_stale_closed=lambda _r: [],
        post_comment=recorder,
        proactive_reap=fake_reap,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert calls == [1]


def test_proactive_reap_run_integration_swallows_oserror(state_path) -> None:
    """If the proactive reap raises OSError, run() logs and continues —
    a transient filesystem hiccup must not block the main poll."""

    def crashy_reap() -> tuple[int, int]:
        raise OSError("disk gone")

    logged: list[str] = []
    recorder = Recorder()
    exit_code, _report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda _r: [],
        list_stale_closed=lambda _r: [],
        post_comment=recorder,
        proactive_reap=crashy_reap,
        now_iso=_frozen_now,
        log=logged.append,
    )

    assert exit_code == 0
    assert any("proactive-reap failed" in m for m in logged)


def test_phase2_gh_find_unspawned_selected_issues_filters_by_trusted_author(
    state_path,
) -> None:
    """The standalone helper filters open sm:selected issues, returning
    only those WITHOUT a trusted-author [SM] spawn-started comment.
    """
    issues = [
        _make_issue(701, sm_labels=("sm:selected",), art_labels=("art:code",)),
        _make_issue(702, sm_labels=("sm:selected",), art_labels=("art:code",)),
        _make_issue(703, sm_labels=("sm:selected",), art_labels=("art:code",)),
    ]
    # #701: trusted-author spawn-started → already spawned
    # #702: untrusted-author spawn-started → should still count as
    #       unspawned (someone could spoof the prefix)
    # #703: no comments → unspawned
    comment_map = {
        701: [
            {
                "body": "[SM] spawn-started task=#701 artifact=art:code",
                "author": {"login": "jcronq"},
            }
        ],
        702: [
            {
                "body": "[SM] spawn-started task=#702 artifact=art:code",
                "author": {"login": "drive-by"},
            }
        ],
        703: [],
    }

    def list_issues(_r):
        return issues

    def list_comments(_r, n):
        return comment_map[n]

    unspawned = sm.gh_find_unspawned_selected_issues(
        "jcronq/alice",
        list_issues=list_issues,
        list_comments=list_comments,
    )
    assert sorted(i["number"] for i in unspawned) == [702, 703]


# ---------------------------------------------------------------------------
# Selection order — issues should come back oldest-first so the
# concurrency cap can't starve older tasks behind a stream of newer
# arrivals.
# ---------------------------------------------------------------------------


def test_sort_oldest_first_orders_by_created_at() -> None:
    payload = [
        {"number": 107, "createdAt": "2026-05-12T11:30:00Z"},
        {"number": 102, "createdAt": "2026-05-12T09:00:00Z"},
        {"number": 105, "createdAt": "2026-05-12T11:00:00Z"},
        {"number": 104, "createdAt": "2026-05-12T10:00:00Z"},
    ]
    ordered = sm._sort_oldest_first(payload)
    assert [i["number"] for i in ordered] == [102, 104, 105, 107]


def test_sort_oldest_first_breaks_tie_by_issue_number() -> None:
    # Same timestamp → fall back to issue number ascending so order is
    # deterministic across passes.
    payload = [
        {"number": 50, "createdAt": "2026-05-12T10:00:00Z"},
        {"number": 30, "createdAt": "2026-05-12T10:00:00Z"},
        {"number": 40, "createdAt": "2026-05-12T10:00:00Z"},
    ]
    ordered = sm._sort_oldest_first(payload)
    assert [i["number"] for i in ordered] == [30, 40, 50]


def test_sort_oldest_first_missing_created_at_sorts_last() -> None:
    # A malformed payload entry without createdAt must NOT jump the
    # queue; it sorts after all timestamped peers so well-formed tasks
    # win the cap.
    payload = [
        {"number": 1, "createdAt": "2026-05-12T10:00:00Z"},
        {"number": 2},
        {"number": 3, "createdAt": "2026-05-12T09:00:00Z"},
    ]
    ordered = sm._sort_oldest_first(payload)
    assert [i["number"] for i in ordered] == [3, 1, 2]


# ---------------------------------------------------------------------------
# Issue #127 — post-merge working-tree cleanup
# ---------------------------------------------------------------------------


class _FakeGit:
    """Record each ``git`` invocation and return scripted CompletedProcess
    results. Each script entry is a (returncode, stdout, stderr) tuple
    keyed by the first positional argument (e.g. ``"status"``,
    ``"checkout"``, ``"pull"``, ``"branch"``, ``"rev-parse"``).
    """

    def __init__(self, script: dict[str, tuple[int, str, str]]) -> None:
        self.script = script
        self.calls: list[tuple[list[str], pathlib.Path]] = []

    def __call__(
        self, args: list[str], cwd: pathlib.Path
    ) -> "subprocess.CompletedProcess[str]":
        self.calls.append((list(args), cwd))
        verb = args[0] if args else ""
        rc, stdout, stderr = self.script.get(verb, (0, "", ""))
        return subprocess.CompletedProcess(
            args=["git", *args], returncode=rc, stdout=stdout, stderr=stderr
        )


def test_post_merge_cleanup_happy_path_switches_pulls_deletes(
    tmp_path: pathlib.Path,
) -> None:
    repo_path = tmp_path / "repo"
    repo_path.mkdir()
    logged: list[str] = []
    fake_git = _FakeGit(
        {
            "status": (0, "", ""),  # clean tree
            "rev-parse": (0, "feat/foo-127\n", ""),
            "checkout": (0, "Switched to branch 'master'\n", ""),
            "pull": (0, "Already up to date.\n", ""),
            "branch": (0, "Deleted branch feat/foo-127\n", ""),
        }
    )
    sm._post_merge_cleanup(
        repo_path=repo_path,
        branch="feat/foo-127",
        issue_number=127,
        run_git=fake_git,
        log=logged.append,
    )
    verbs = [c[0][0] for c in fake_git.calls]
    assert verbs == ["status", "rev-parse", "checkout", "pull", "branch"]
    assert fake_git.calls[2][0] == ["checkout", "master"]
    assert fake_git.calls[3][0] == ["pull", "--ff-only", "origin", "master"]
    assert fake_git.calls[4][0] == ["branch", "-d", "feat/foo-127"]
    assert any("switched" in m for m in logged)
    assert any("pulled origin/master" in m for m in logged)
    assert any("deleted local branch 'feat/foo-127'" in m for m in logged)
    # Audit-trail prefix on every line.
    assert all(m.startswith("[SM] checkout #127") for m in logged)


def test_post_merge_cleanup_already_on_master_skips_checkout(
    tmp_path: pathlib.Path,
) -> None:
    repo_path = tmp_path / "repo"
    repo_path.mkdir()
    logged: list[str] = []
    fake_git = _FakeGit(
        {
            "status": (0, "", ""),
            "rev-parse": (0, "master\n", ""),
            "pull": (0, "", ""),
        }
    )
    sm._post_merge_cleanup(
        repo_path=repo_path,
        branch=None,
        issue_number=200,
        run_git=fake_git,
        log=logged.append,
    )
    verbs = [c[0][0] for c in fake_git.calls]
    # No ``checkout`` (already on master), no ``branch -d`` (branch=None).
    assert verbs == ["status", "rev-parse", "pull"]
    assert any("already on master" in m for m in logged)


def test_post_merge_cleanup_dirty_tree_skips_everything(
    tmp_path: pathlib.Path,
) -> None:
    repo_path = tmp_path / "repo"
    repo_path.mkdir()
    logged: list[str] = []
    fake_git = _FakeGit(
        {
            "status": (0, " M src/dispatcher.py\n", ""),
        }
    )
    sm._post_merge_cleanup(
        repo_path=repo_path,
        branch="feat/foo-127",
        issue_number=127,
        run_git=fake_git,
        log=logged.append,
    )
    verbs = [c[0][0] for c in fake_git.calls]
    # ``status`` runs to detect dirtiness; nothing else fires.
    assert verbs == ["status"]
    assert any("uncommitted changes" in m for m in logged)
    assert any("operator should resolve" in m for m in logged)


def test_post_merge_cleanup_local_branch_already_gone_is_logged_not_error(
    tmp_path: pathlib.Path,
) -> None:
    repo_path = tmp_path / "repo"
    repo_path.mkdir()
    logged: list[str] = []
    fake_git = _FakeGit(
        {
            "status": (0, "", ""),
            "rev-parse": (0, "master\n", ""),
            "pull": (0, "", ""),
            "branch": (1, "", "error: branch 'feat/foo-127' not found.\n"),
        }
    )
    sm._post_merge_cleanup(
        repo_path=repo_path,
        branch="feat/foo-127",
        issue_number=127,
        run_git=fake_git,
        log=logged.append,
    )
    assert any("already absent" in m for m in logged)
    # No "failed" log line — already-absent is the idempotent case.
    assert not any("failed" in m for m in logged)


def test_post_merge_cleanup_pull_failure_is_logged_but_non_fatal(
    tmp_path: pathlib.Path,
) -> None:
    repo_path = tmp_path / "repo"
    repo_path.mkdir()
    logged: list[str] = []
    fake_git = _FakeGit(
        {
            "status": (0, "", ""),
            "rev-parse": (0, "feat/foo-127\n", ""),
            "checkout": (0, "", ""),
            "pull": (1, "", "fatal: Not possible to fast-forward, aborting.\n"),
            "branch": (0, "Deleted branch feat/foo-127\n", ""),
        }
    )
    sm._post_merge_cleanup(
        repo_path=repo_path,
        branch="feat/foo-127",
        issue_number=127,
        run_git=fake_git,
        log=logged.append,
    )
    # Pull failure logged...
    assert any("git pull --ff-only origin master failed" in m for m in logged)
    # ...but the branch delete still ran (pull failure is non-fatal).
    verbs = [c[0][0] for c in fake_git.calls]
    assert "branch" in verbs


def test_post_merge_cleanup_repo_path_missing_skips(
    tmp_path: pathlib.Path,
) -> None:
    missing = tmp_path / "does-not-exist"
    logged: list[str] = []

    def boom(_args: list[str], _cwd: pathlib.Path) -> None:
        raise AssertionError("run_git must not be called when repo_path is missing")

    sm._post_merge_cleanup(
        repo_path=missing,
        branch="feat/foo-127",
        issue_number=127,
        run_git=boom,  # type: ignore[arg-type]
        log=logged.append,
    )
    assert any("repo path missing" in m for m in logged)


def test_reviewing_done_transition_invokes_cleanup_with_branch(
    state_path: pathlib.Path,
) -> None:
    """T2 reviewing→done must call post_merge_cleanup with the PR's head branch."""
    recorder = Recorder()
    label_rec = LabelRecorder()
    close_rec = CloseRecorder()
    issues = [_make_issue(127, sm_labels=("sm:reviewing",))]
    cleanup_calls: list[tuple[str | None, int]] = []

    def find_pr(_repo: str, _n: int) -> dict | None:
        return {"number": 250, "url": "https://example/pr/250"}

    def merge_status(_repo: str, _pr: int) -> dict:
        return {
            "merged": True,
            "merge_commit_oid": "deadbeefcafe",
            "pr_url": "https://example/pr/250",
            "head_ref_name": "feat/sm-checkout-127",
        }

    def ci(_repo: str, _sha: str) -> dict:
        return {"conclusion": "success", "run_url": "https://example/ci"}

    def cleanup(branch: str | None, issue_number: int) -> None:
        cleanup_calls.append((branch, issue_number))

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_verify=False,
        list_issues=lambda _r: issues,
        post_comment=recorder,
        edit_labels=label_rec,
        close_issue=close_rec,
        find_linked_pr=find_pr,
        pr_merge_status=merge_status,
        master_ci_status=ci,
        post_merge_cleanup=cleanup,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert cleanup_calls == [("feat/sm-checkout-127", 127)]
    assert report.cleaned_up == 1
    assert report.transitioned == 1


def test_reviewing_ci_red_does_not_invoke_cleanup(
    state_path: pathlib.Path,
) -> None:
    """CI red → building. Tree is NOT touched (Issue #127 scope)."""
    issues = [_make_issue(128, sm_labels=("sm:reviewing",))]

    def find_pr(_repo: str, _n: int) -> dict | None:
        return {"number": 251, "url": "https://example/pr/251"}

    def merge_status(_repo: str, _pr: int) -> dict:
        return {
            "merged": True,
            "merge_commit_oid": "deadbeef",
            "pr_url": "https://example/pr/251",
            "head_ref_name": "feat/red-128",
        }

    def ci(_repo: str, _sha: str) -> dict:
        return {"conclusion": "failure", "run_url": "https://example/ci/red"}

    def boom(_b: str | None, _n: int) -> None:
        raise AssertionError("cleanup must not run on CI-red path")

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda _r: issues,
        post_comment=Recorder(),
        edit_labels=LabelRecorder(),
        close_issue=CloseRecorder(),
        find_linked_pr=find_pr,
        pr_merge_status=merge_status,
        master_ci_status=ci,
        post_merge_cleanup=boom,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.cleaned_up == 0


def test_reviewing_pr_unmerged_does_not_invoke_cleanup(
    state_path: pathlib.Path,
) -> None:
    """PR closed-unmerged → stays at reviewing; cleanup never fires.

    The issue body explicitly carves this out: "keep the work for
    inspection" — we don't restore master if the PR didn't merge.
    """
    issues = [_make_issue(129, sm_labels=("sm:reviewing",))]

    def find_pr(_repo: str, _n: int) -> dict | None:
        return {"number": 252, "url": "https://example/pr/252"}

    def merge_status(_repo: str, _pr: int) -> dict:
        return {
            "merged": False,
            "merge_commit_oid": None,
            "pr_url": None,
            "head_ref_name": None,
        }

    def boom(_b: str | None, _n: int) -> None:
        raise AssertionError("cleanup must not run on unmerged PR")

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda _r: issues,
        post_comment=Recorder(),
        edit_labels=LabelRecorder(),
        close_issue=CloseRecorder(),
        find_linked_pr=find_pr,
        pr_merge_status=merge_status,
        master_ci_status=lambda *_a, **_k: {"conclusion": None, "run_url": None},
        post_merge_cleanup=boom,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.cleaned_up == 0


def test_reviewing_done_cleanup_exception_is_swallowed(
    state_path: pathlib.Path,
) -> None:
    """A cleanup blow-up must not crash the dispatcher pass — the GH
    transition has already succeeded and we don't want to corrupt the
    audit trail on a tree-cleanup hiccup."""
    issues = [_make_issue(130, sm_labels=("sm:reviewing",))]
    logged: list[str] = []

    def find_pr(_repo: str, _n: int) -> dict | None:
        return {"number": 253, "url": "https://example/pr/253"}

    def merge_status(_repo: str, _pr: int) -> dict:
        return {
            "merged": True,
            "merge_commit_oid": "abc",
            "pr_url": "https://example/pr/253",
            "head_ref_name": "feat/x-130",
        }

    def ci(_repo: str, _sha: str) -> dict:
        return {"conclusion": "success", "run_url": "https://example/ci/g"}

    def cleanup(_b: str | None, _n: int) -> None:
        raise RuntimeError("disk full")

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_verify=False,
        list_issues=lambda _r: issues,
        post_comment=Recorder(),
        edit_labels=LabelRecorder(),
        close_issue=CloseRecorder(),
        find_linked_pr=find_pr,
        pr_merge_status=merge_status,
        master_ci_status=ci,
        post_merge_cleanup=cleanup,
        now_iso=_frozen_now,
        log=logged.append,
    )

    assert exit_code == 0
    # Transition still counted (we did close the issue on GH).
    assert report.transitioned == 1
    # Cleanup NOT counted as a success.
    assert report.cleaned_up == 0
    assert any("post-merge cleanup raised" in m for m in logged)


def test_gh_get_pr_merge_status_extracts_head_ref_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The PR-merge-status helper now returns ``head_ref_name`` so the
    cleanup helper knows which local branch to delete."""

    def fake_run_gh(args: list[str], *, timeout: int = 60) -> str:
        # Must request headRefName in the json field selector
        # (single comma-separated arg after ``--json``).
        json_idx = args.index("--json")
        assert "headRefName" in args[json_idx + 1].split(",")
        return json.dumps(
            {
                "state": "MERGED",
                "mergeCommit": {"oid": "abc123"},
                "url": "https://example/pr/9",
                "headRefName": "feat/x-9",
            }
        )

    monkeypatch.setattr(sm, "_run_gh", fake_run_gh)
    out = sm.gh_get_pr_merge_status("jcronq/alice", 9)
    assert out == {
        "merged": True,
        "merge_commit_oid": "abc123",
        "pr_url": "https://example/pr/9",
        "head_ref_name": "feat/x-9",
    }


# ---------------------------------------------------------------------------
# Issue #128 — sm:reviewing → sm:done verification gate
# ---------------------------------------------------------------------------


def _ci_green(_repo: str, _sha: str) -> dict:
    return {"conclusion": "success", "run_url": "https://example/ci/green"}


def _merge_status_merged(_repo: str, _pr: int) -> dict:
    return {
        "merged": True,
        "merge_commit_oid": "abc12345",
        "pr_url": "https://example/pr/200",
        "head_ref_name": "feat/x",
    }


def _find_pr_200(_repo: str, _n: int) -> dict | None:
    return {
        "number": 200,
        "url": "https://example/pr/200",
        "state": "MERGED",
    }


def test_verify_viewer_route_pass_passes_through(state_path: pathlib.Path) -> None:
    """A merged-green PR that touches viewer code AND probes successfully
    transitions to sm:done with both verify-pass and transition audit
    comments."""
    recorder = Recorder()
    label_rec = LabelRecorder()
    close_rec = CloseRecorder()
    issues = [_make_issue(200, sm_labels=("sm:reviewing",))]

    def pr_files(_repo: str, _n: int) -> list[str]:
        return ["src/viewer/main.py", "tests/test_viewer_x.py"]

    def verifier(pr_number: int, files: list[str]) -> dict:
        assert pr_number == 200
        assert "src/viewer/main.py" in files
        return {
            "outcome": "pass",
            "reason": "viewer marker present",
            "route": "http://localhost:7777/",
        }

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        list_issues=lambda repo: issues,
        post_comment=recorder,
        edit_labels=label_rec,
        close_issue=close_rec,
        find_linked_pr=_find_pr_200,
        pr_merge_status=_merge_status_merged,
        master_ci_status=_ci_green,
        pr_files=pr_files,
        verify_pr=verifier,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.verify_pass == 1
    assert report.verify_skip == 0
    assert report.verify_failed == 0
    assert report.transitioned == 1
    # Issue closed and relabeled.
    assert close_rec.closed == [("jcronq/alice", 200)]
    edit = label_rec.calls[0]
    assert edit["add"] == ["sm:done"]
    assert edit["remove"] == ["sm:reviewing"]
    bodies = [body for _r, _n, body in recorder.posted]
    assert any(
        b.startswith("[SM] verify-pass task=#200 route=http://localhost:7777/")
        for b in bodies
    )
    assert any(
        '[SM] transition from=reviewing to=done' in b for b in bodies
    )
    # verify-pass should be posted BEFORE the transition comment so the
    # audit trail reads in causal order.
    pass_idx = next(
        i for i, (_r, _n, b) in enumerate(recorder.posted)
        if b.startswith("[SM] verify-pass")
    )
    trans_idx = next(
        i for i, (_r, _n, b) in enumerate(recorder.posted)
        if "[SM] transition from=reviewing to=done" in b
    )
    assert pass_idx < trans_idx


def test_verify_skip_when_no_viewer_files_still_transitions(
    state_path: pathlib.Path,
) -> None:
    """A merged-green PR with no viewer touches gets verify-skip + still
    transitions to sm:done. The audit trail records that no recipe
    matched."""
    recorder = Recorder()
    label_rec = LabelRecorder()
    close_rec = CloseRecorder()
    issues = [_make_issue(201, sm_labels=("sm:reviewing",))]

    def pr_files(_repo: str, _n: int) -> list[str]:
        return ["src/alice_forge/dispatcher.py", "tests/test_sm_dispatcher.py"]

    # Verifier returns skip — its decision, not the dispatcher's.
    def verifier(_pr: int, _files: list[str]) -> dict:
        return {
            "outcome": "skip",
            "reason": "no verification recipe matched",
            "route": None,
        }

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        list_issues=lambda repo: issues,
        post_comment=recorder,
        edit_labels=label_rec,
        close_issue=close_rec,
        find_linked_pr=_find_pr_200,
        pr_merge_status=_merge_status_merged,
        master_ci_status=_ci_green,
        pr_files=pr_files,
        verify_pr=verifier,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.verify_skip == 1
    assert report.verify_pass == 0
    assert report.verify_failed == 0
    assert report.transitioned == 1
    assert close_rec.closed == [("jcronq/alice", 201)]
    bodies = [body for _r, _n, body in recorder.posted]
    assert any(b.startswith("[SM] verify-skip task=#201") for b in bodies)


def test_verify_failed_halts_at_reviewing(state_path: pathlib.Path) -> None:
    """Verifier returns fail — issue stays at sm:reviewing, no label edit,
    no close, verify-failed comment posted."""
    recorder = Recorder()
    label_rec = LabelRecorder()
    close_rec = CloseRecorder()
    issues = [_make_issue(202, sm_labels=("sm:reviewing",))]

    def pr_files(_repo: str, _n: int) -> list[str]:
        return ["src/viewer/main.py"]

    def verifier(_pr: int, _files: list[str]) -> dict:
        return {
            "outcome": "fail",
            "reason": "viewer probe HTTP 502",
            "route": "http://localhost:7777/",
        }

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        list_issues=lambda repo: issues,
        post_comment=recorder,
        edit_labels=label_rec,
        close_issue=close_rec,
        find_linked_pr=_find_pr_200,
        pr_merge_status=_merge_status_merged,
        master_ci_status=_ci_green,
        pr_files=pr_files,
        verify_pr=verifier,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    # No transition, no close, no relabel.
    assert report.transitioned == 0
    assert close_rec.closed == []
    assert label_rec.calls == []
    # Verify-failed counted + comment posted.
    assert report.verify_failed == 1
    bodies = [body for _r, _n, body in recorder.posted]
    failed = [b for b in bodies if b.startswith("[SM] verify-failed task=#202")]
    assert len(failed) == 1
    assert 'reason="viewer probe HTTP 502"' in failed[0]
    # State persisted the dedup entry.
    persisted = json.loads(state_path.read_text())
    assert persisted["verify_failed_posted"] == [202]


def test_verify_failed_dedup_does_not_spam(state_path: pathlib.Path) -> None:
    """Second cadence on the same failing issue must NOT re-post the
    verify-failed comment — state-backed dedup."""
    issues = [_make_issue(203, sm_labels=("sm:reviewing",))]

    def pr_files(_repo: str, _n: int) -> list[str]:
        return ["src/viewer/main.py"]

    def verifier(_pr: int, _files: list[str]) -> dict:
        return {"outcome": "fail", "reason": "viewer probe timeout", "route": None}

    # Pass 1: posts.
    recorder1 = Recorder()
    sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        list_issues=lambda r: issues,
        post_comment=recorder1,
        edit_labels=LabelRecorder(),
        close_issue=CloseRecorder(),
        find_linked_pr=_find_pr_200,
        pr_merge_status=_merge_status_merged,
        master_ci_status=_ci_green,
        pr_files=pr_files,
        verify_pr=verifier,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )
    assert any(
        b.startswith("[SM] verify-failed") for _r, _n, b in recorder1.posted
    )

    # Pass 2: must not re-post.
    recorder2 = Recorder()
    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        list_issues=lambda r: issues,
        post_comment=recorder2,
        edit_labels=LabelRecorder(),
        close_issue=CloseRecorder(),
        find_linked_pr=_find_pr_200,
        pr_merge_status=_merge_status_merged,
        master_ci_status=_ci_green,
        pr_files=pr_files,
        verify_pr=verifier,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    failed_bodies = [
        b for _r, _n, b in recorder2.posted if b.startswith("[SM] verify-failed")
    ]
    assert failed_bodies == []
    # Counter still increments — we did evaluate the verifier — but no
    # comment hit the wire. This is the "we know it's still broken,
    # waiting for Jason" cadence.
    assert report.verify_failed == 1


def test_verifier_exception_treated_as_failed(state_path: pathlib.Path) -> None:
    """A verifier that raises must NOT crash the dispatcher; it gets
    converted to a verify-failed outcome with the exception in the
    reason."""
    recorder = Recorder()
    label_rec = LabelRecorder()
    close_rec = CloseRecorder()
    issues = [_make_issue(204, sm_labels=("sm:reviewing",))]

    def pr_files(_repo: str, _n: int) -> list[str]:
        return ["src/viewer/main.py"]

    def verifier(_pr: int, _files: list[str]) -> dict:
        raise RuntimeError("network on fire")

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        list_issues=lambda r: issues,
        post_comment=recorder,
        edit_labels=label_rec,
        close_issue=close_rec,
        find_linked_pr=_find_pr_200,
        pr_merge_status=_merge_status_merged,
        master_ci_status=_ci_green,
        pr_files=pr_files,
        verify_pr=verifier,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.verify_failed == 1
    assert report.transitioned == 0
    assert close_rec.closed == []
    bodies = [b for _r, _n, b in recorder.posted]
    assert any(
        b.startswith("[SM] verify-failed") and "network on fire" in b for b in bodies
    )


def test_verify_disabled_via_kwarg_skips_gate(state_path: pathlib.Path) -> None:
    """``enable_verify=False`` reverts to pre-#128 behavior: CI-green
    leads straight to sm:done with NO verify-* audit comment."""
    recorder = Recorder()
    label_rec = LabelRecorder()
    close_rec = CloseRecorder()
    issues = [_make_issue(205, sm_labels=("sm:reviewing",))]

    # If the verifier or pr_files were called we'd see it — leave the
    # production helpers wired in but flip the kill switch and assert
    # neither runs.
    sentinel: list[str] = []

    def pr_files(_repo: str, _n: int) -> list[str]:
        sentinel.append("pr_files")
        return ["src/viewer/main.py"]

    def verifier(_pr: int, _files: list[str]) -> dict:
        sentinel.append("verifier")
        return {"outcome": "fail", "reason": "should not run", "route": None}

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda r: issues,
        post_comment=recorder,
        edit_labels=label_rec,
        close_issue=close_rec,
        find_linked_pr=_find_pr_200,
        pr_merge_status=_merge_status_merged,
        master_ci_status=_ci_green,
        pr_files=pr_files,
        verify_pr=verifier,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert sentinel == []
    assert report.transitioned == 1
    assert close_rec.closed == [("jcronq/alice", 205)]
    bodies = [b for _r, _n, b in recorder.posted]
    assert not any(b.startswith("[SM] verify-") for b in bodies)


def test_verify_recovery_clears_state_ledger(state_path: pathlib.Path) -> None:
    """Once the verifier flips back to pass, the verify_failed_posted
    ledger entry for that issue is cleared, so a future re-failure on
    the same issue (e.g. CI red → re-green → fail again) gets a fresh
    comment."""
    issues = [_make_issue(206, sm_labels=("sm:reviewing",))]
    outcomes = iter([
        {"outcome": "fail", "reason": "first fail", "route": "http://x/"},
        {"outcome": "pass", "reason": "recovered", "route": "http://x/"},
    ])

    def pr_files(_repo: str, _n: int) -> list[str]:
        return ["src/viewer/main.py"]

    def verifier(_pr: int, _files: list[str]) -> dict:
        return next(outcomes)

    # Pass 1: fail → ledger populated.
    sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        list_issues=lambda r: issues,
        post_comment=Recorder(),
        edit_labels=LabelRecorder(),
        close_issue=CloseRecorder(),
        find_linked_pr=_find_pr_200,
        pr_merge_status=_merge_status_merged,
        master_ci_status=_ci_green,
        pr_files=pr_files,
        verify_pr=verifier,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )
    assert json.loads(state_path.read_text())["verify_failed_posted"] == [206]

    # Pass 2: recovers → ledger cleared, issue transitions.
    close2 = CloseRecorder()
    sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        list_issues=lambda r: issues,
        post_comment=Recorder(),
        edit_labels=LabelRecorder(),
        close_issue=close2,
        find_linked_pr=_find_pr_200,
        pr_merge_status=_merge_status_merged,
        master_ci_status=_ci_green,
        pr_files=pr_files,
        verify_pr=verifier,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )
    assert close2.closed == [("jcronq/alice", 206)]
    assert json.loads(state_path.read_text())["verify_failed_posted"] == []


def test_verify_viewer_route_marker_missing_is_fail() -> None:
    """The viewer-route smoke test fails when the response body doesn't
    contain the marker substring, even with a 200 status."""

    def fake_get(_url: str) -> tuple[int, str]:
        return 200, "<html><body>oops, wrong page</body>"

    verdict = sm.verify_viewer_route(
        url="http://x/", marker="</html>", http_get=fake_get
    )
    assert verdict["outcome"] == "fail"
    assert "marker" in verdict["reason"]
    assert verdict["route"] == "http://x/"


def test_verify_viewer_route_marker_present_is_pass() -> None:
    def fake_get(_url: str) -> tuple[int, str]:
        return 200, "<html><body>ok</body></html>"

    verdict = sm.verify_viewer_route(
        url="http://x/", marker="</html>", http_get=fake_get
    )
    assert verdict["outcome"] == "pass"
    assert verdict["route"] == "http://x/"


def test_verify_viewer_route_http_500_is_fail() -> None:
    def fake_get(_url: str) -> tuple[int, str]:
        return 500, "Internal Server Error"

    verdict = sm.verify_viewer_route(
        url="http://x/", marker="</html>", http_get=fake_get
    )
    assert verdict["outcome"] == "fail"
    assert "HTTP 500" in verdict["reason"]


def test_verify_viewer_route_connection_refused_is_fail() -> None:
    import urllib.error

    def fake_get(_url: str) -> tuple[int, str]:
        raise urllib.error.URLError("Connection refused")

    verdict = sm.verify_viewer_route(
        url="http://x/", marker="</html>", http_get=fake_get
    )
    assert verdict["outcome"] == "fail"
    assert "viewer probe failed" in verdict["reason"]


def test_default_verifier_skips_when_no_viewer_files() -> None:
    verdict = sm.default_verifier(
        99,
        ["src/alice_forge/dispatcher.py"],
        viewer_url="http://unused/",
        viewer_marker="</html>",
        http_get=lambda _u: (_ for _ in ()).throw(AssertionError("must not call")),
    )
    assert verdict["outcome"] == "skip"
    assert verdict["route"] is None


def test_default_verifier_runs_recipe_when_viewer_files_present() -> None:
    called: list[str] = []

    def fake_get(url: str) -> tuple[int, str]:
        called.append(url)
        return 200, "<html>ok</html>"

    verdict = sm.default_verifier(
        99,
        ["src/viewer/templates/timeline.html"],
        viewer_url="http://probe/",
        viewer_marker="</html>",
        http_get=fake_get,
    )
    assert verdict["outcome"] == "pass"
    assert called == ["http://probe/"]


def test_verify_env_kill_switch_disables_default_verifier(
    state_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``ALICE_VERIFY_ENABLED=0`` reverts to pre-#128 behavior even when
    the caller didn't pass ``enable_verify=False`` (operational
    kill-switch the dispatcher checks each pass)."""
    monkeypatch.setenv(sm.VERIFY_ENABLED_ENV, "0")

    recorder = Recorder()
    label_rec = LabelRecorder()
    close_rec = CloseRecorder()
    issues = [_make_issue(207, sm_labels=("sm:reviewing",))]
    sentinel: list[str] = []

    def pr_files(_repo: str, _n: int) -> list[str]:
        sentinel.append("pr_files")
        return ["src/viewer/main.py"]

    def verifier(_pr: int, _files: list[str]) -> dict:
        sentinel.append("verifier")
        return {"outcome": "fail", "reason": "x", "route": None}

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        list_issues=lambda r: issues,
        post_comment=recorder,
        edit_labels=label_rec,
        close_issue=close_rec,
        find_linked_pr=_find_pr_200,
        pr_merge_status=_merge_status_merged,
        master_ci_status=_ci_green,
        pr_files=pr_files,
        verify_pr=verifier,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert sentinel == []  # neither helper ran
    assert report.transitioned == 1
    assert close_rec.closed == [("jcronq/alice", 207)]


def test_render_verify_comment_shapes() -> None:
    ts = "2026-05-12T12:00:00+00:00"
    assert (
        sm.render_verify_comment("pass", 1, route="http://x/", timestamp=ts)
        == "[SM] verify-pass task=#1 route=http://x/ ts=2026-05-12T12:00:00+00:00"
    )
    assert (
        sm.render_verify_comment("skip", 2, reason="no recipe", timestamp=ts)
        == '[SM] verify-skip task=#2 reason="no recipe" '
           "ts=2026-05-12T12:00:00+00:00"
    )
    assert (
        sm.render_verify_comment("failed", 3, reason="500", timestamp=ts)
        == '[SM] verify-failed task=#3 reason="500" '
           "ts=2026-05-12T12:00:00+00:00"
    )


def test_dispatcher_state_carries_verify_failed_field_across_load_save(
    state_path: pathlib.Path,
) -> None:
    """Forward-compatible state file: missing ``verify_failed_posted``
    key in an older file loads as empty; new key persists on save."""
    state_path.write_text(
        json.dumps({"version": sm.STATE_VERSION, "hello_commented": [1, 2]})
    )
    loaded = sm.load_state(state_path)
    assert loaded.hello_commented == [1, 2]
    assert loaded.verify_failed_posted == []

    loaded.mark_verify_failed(42)
    sm.save_state(state_path, loaded)
    on_disk = json.loads(state_path.read_text())
    assert on_disk["verify_failed_posted"] == [42]
    assert on_disk["hello_commented"] == [1, 2]


def test_gh_get_pr_files_parses_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run_gh(args: list[str], *, timeout: int = 60) -> str:
        assert "files" in args[args.index("--json") + 1].split(",")
        return json.dumps({
            "files": [
                {"path": "src/viewer/main.py"},
                {"path": "tests/test_x.py"},
            ]
        })

    monkeypatch.setattr(sm, "_run_gh", fake_run_gh)
    out = sm.gh_get_pr_files("jcronq/alice", 200)
    assert out == ["src/viewer/main.py", "tests/test_x.py"]


# ---------------------------------------------------------------------------
# Issue #157 — sm:needs_study handler
# ---------------------------------------------------------------------------


def _audit_comment(body: str, *, author: str = "jcronq") -> dict:
    """Helper: build a ``gh issue view --json comments`` entry."""
    return {"body": body, "author": {"login": author}}


def _needs_study_issue(
    number: int,
    *,
    body: str = "study this thing",
    art_labels: tuple[str, ...] = ("art:code",),
    author: str = "jcronq",
    title: str = "Study task",
) -> dict:
    return _make_issue(
        number,
        author=author,
        sm_labels=("sm:needs_study",),
        art_labels=art_labels,
        title=title,
    ) | {"body": body}


def test_needs_study_writes_hint_and_posts_audit_comment(
    state_path: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    """First pass: write the hint file + post the study-hint-written audit."""
    recorder = Recorder()
    label_rec = LabelRecorder()
    issues = [_needs_study_issue(300, body="please study X")]
    notes_dir = tmp_path / "notes"

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: [],
        post_comment=recorder,
        edit_labels=label_rec,
        notes_dir=notes_dir,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.hinted == 1
    assert report.transitioned == 0
    # Hint file exists with the expected name.
    hint_file = notes_dir / "sm-needs-study-issue300.md"
    assert hint_file.is_file()
    contents = hint_file.read_text()
    assert "kind: sm-needs-study" in contents
    assert "issue: 300" in contents
    assert "please study X" in contents
    # Exactly one comment posted: the audit.
    assert len(recorder.posted) == 1
    _repo, num, body = recorder.posted[0]
    assert num == 300
    assert body.startswith("[SM] study-hint-written task=#300")
    assert str(hint_file) in body
    # State ledger updated.
    persisted = json.loads(state_path.read_text())
    assert persisted["needs_study_hinted"] == [300]


def test_needs_study_hint_is_idempotent_across_passes(
    state_path: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    """Second pass with the same slate must not re-write or re-post."""
    notes_dir = tmp_path / "notes"
    issues = [_needs_study_issue(301)]

    # First pass — write + post.
    rec1 = Recorder()
    sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: [],
        post_comment=rec1,
        edit_labels=LabelRecorder(),
        notes_dir=notes_dir,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )
    assert len(rec1.posted) == 1

    hint_file = notes_dir / "sm-needs-study-issue301.md"
    first_contents = hint_file.read_text()

    # Second pass — ledger says we've already hinted.
    rec2 = Recorder()
    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: [],
        post_comment=rec2,
        edit_labels=LabelRecorder(),
        notes_dir=notes_dir,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )
    assert exit_code == 0
    assert rec2.posted == []
    assert report.hinted == 0
    assert hint_file.read_text() == first_contents


def test_needs_study_skips_hint_when_audit_comment_already_exists(
    state_path: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    """State-file reset: ledger empty but the audit comment is on GH."""
    notes_dir = tmp_path / "notes"
    issues = [_needs_study_issue(302)]
    existing_audit = _audit_comment(
        "[SM] study-hint-written task=#302 path=/tmp/x.md ts=2026-05-12T00:00:00Z"
    )

    recorder = Recorder()
    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: [existing_audit],
        post_comment=recorder,
        edit_labels=LabelRecorder(),
        notes_dir=notes_dir,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )
    assert exit_code == 0
    assert recorder.posted == []
    assert report.hinted == 0
    assert not (notes_dir / "sm-needs-study-issue302.md").exists()
    persisted = json.loads(state_path.read_text())
    assert 302 in persisted["needs_study_hinted"]


def test_needs_study_audit_from_untrusted_author_does_not_dedup(
    state_path: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    """A drive-by commenter pasting the audit prefix mustn't suppress the hint."""
    notes_dir = tmp_path / "notes"
    issues = [_needs_study_issue(303)]
    forged = _audit_comment(
        "[SM] study-hint-written task=#303 path=/forged.md ts=now",
        author="random-drive-by",
    )

    recorder = Recorder()
    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: [forged],
        post_comment=recorder,
        edit_labels=LabelRecorder(),
        notes_dir=notes_dir,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )
    assert exit_code == 0
    assert report.hinted == 1
    assert (notes_dir / "sm-needs-study-issue303.md").is_file()
    assert any(b.startswith("[SM] study-hint-written") for _r, _n, b in recorder.posted)


def test_needs_study_study_complete_transitions_to_selected(
    state_path: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    notes_dir = tmp_path / "notes"
    issues = [_needs_study_issue(310, art_labels=("art:code",))]
    comments = [
        _audit_comment(
            "[SM] study-hint-written task=#310 path=/x.md ts=2026-05-12T00:00:00Z"
        ),
        _audit_comment(
            "[SM] study-complete art=art:code findings=[[research-310]]"
        ),
    ]

    recorder = Recorder()
    label_rec = LabelRecorder()
    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: comments,
        post_comment=recorder,
        edit_labels=label_rec,
        notes_dir=notes_dir,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.transitioned == 1
    assert (310, "sm:needs_study", "sm:selected") in report.transitions
    transition_bodies = [b for _r, _n, b in recorder.posted if "transition" in b]
    assert any(
        "from=needs_study to=selected" in b and "study-complete" in b
        for b in transition_bodies
    )
    assert len(label_rec.calls) == 1
    edit = label_rec.calls[0]
    assert edit["add"] == ["sm:selected"]
    assert edit["remove"] == ["sm:needs_study"]


def test_needs_study_study_complete_swaps_art_label(
    state_path: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    """If thinking concludes the artifact kind changed, swap art:* atomically."""
    notes_dir = tmp_path / "notes"
    issues = [_needs_study_issue(311, art_labels=("art:code",))]
    comments = [
        _audit_comment(
            "[SM] study-hint-written task=#311 path=/x.md ts=2026-05-12T00:00:00Z"
        ),
        _audit_comment(
            "[SM] study-complete art=art:research_note findings=[[r311]]"
        ),
    ]

    label_rec = LabelRecorder()
    sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: comments,
        post_comment=Recorder(),
        edit_labels=label_rec,
        notes_dir=notes_dir,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert len(label_rec.calls) == 1
    edit = label_rec.calls[0]
    assert set(edit["add"]) == {"sm:selected", "art:research_note"}
    assert set(edit["remove"]) == {"sm:needs_study", "art:code"}


def test_needs_study_study_complete_unknown_art_logs_and_does_not_transition(
    state_path: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    """An unrecognized art label is rejected by the parser → no transition."""
    notes_dir = tmp_path / "notes"
    issues = [_needs_study_issue(312)]
    comments = [
        _audit_comment(
            "[SM] study-hint-written task=#312 path=/x.md ts=2026-05-12T00:00:00Z"
        ),
        _audit_comment("[SM] study-complete art=art:bogus findings=[[r312]]"),
    ]
    logged: list[str] = []

    label_rec = LabelRecorder()
    recorder = Recorder()
    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: comments,
        post_comment=recorder,
        edit_labels=label_rec,
        notes_dir=notes_dir,
        now_iso=_frozen_now,
        log=logged.append,
    )

    assert exit_code == 0
    assert report.transitioned == 0
    assert label_rec.calls == []
    assert any("art:bogus" in m and "whitelist" in m for m in logged)


def test_needs_study_study_blocked_transitions_to_blocked(
    state_path: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    notes_dir = tmp_path / "notes"
    issues = [_needs_study_issue(320)]
    comments = [
        _audit_comment(
            "[SM] study-hint-written task=#320 path=/x.md ts=2026-05-12T00:00:00Z"
        ),
        _audit_comment('[SM] study-blocked reason="need vault access"'),
    ]

    recorder = Recorder()
    label_rec = LabelRecorder()
    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: comments,
        post_comment=recorder,
        edit_labels=label_rec,
        notes_dir=notes_dir,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.transitioned == 1
    assert (320, "sm:needs_study", "sm:blocked") in report.transitions
    edit = label_rec.calls[0]
    assert edit["add"] == ["sm:blocked"]
    assert edit["remove"] == ["sm:needs_study"]


def test_needs_study_study_rejected_transitions_to_rejected(
    state_path: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    notes_dir = tmp_path / "notes"
    issues = [_needs_study_issue(321)]
    comments = [
        _audit_comment(
            "[SM] study-hint-written task=#321 path=/x.md ts=2026-05-12T00:00:00Z"
        ),
        _audit_comment('[SM] study-rejected reason="out of scope"'),
    ]

    label_rec = LabelRecorder()
    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: comments,
        post_comment=Recorder(),
        edit_labels=label_rec,
        notes_dir=notes_dir,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.transitioned == 1
    assert (321, "sm:needs_study", "sm:rejected") in report.transitions
    edit = label_rec.calls[0]
    assert edit["add"] == ["sm:rejected"]
    assert edit["remove"] == ["sm:needs_study"]


def test_needs_study_study_progress_logs_and_stays(
    state_path: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    """Most recent comment is study-progress → no transition, log once."""
    notes_dir = tmp_path / "notes"
    issues = [_needs_study_issue(322)]
    comments = [
        _audit_comment(
            "[SM] study-hint-written task=#322 path=/x.md ts=2026-05-12T00:00:00Z"
        ),
        _audit_comment("[SM] study-progress note=[[checkpoint-322]]"),
    ]

    logged: list[str] = []
    label_rec = LabelRecorder()
    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: comments,
        post_comment=Recorder(),
        edit_labels=label_rec,
        notes_dir=notes_dir,
        now_iso=_frozen_now,
        log=logged.append,
    )

    assert exit_code == 0
    assert report.transitioned == 0
    assert label_rec.calls == []
    assert any("thinking still working" in m for m in logged)


def test_needs_study_picks_most_recent_study_comment(
    state_path: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    """Comments are scanned newest-first: study-complete after study-progress
    wins."""
    notes_dir = tmp_path / "notes"
    issues = [_needs_study_issue(323)]
    comments = [
        _audit_comment(
            "[SM] study-hint-written task=#323 path=/x.md ts=2026-05-12T00:00:00Z"
        ),
        _audit_comment("[SM] study-progress note=[[chk1]]"),
        _audit_comment("[SM] study-progress note=[[chk2]]"),
        _audit_comment("[SM] study-complete art=art:code findings=[[done]]"),
    ]

    label_rec = LabelRecorder()
    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: comments,
        post_comment=Recorder(),
        edit_labels=label_rec,
        notes_dir=notes_dir,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.transitioned == 1
    assert (323, "sm:needs_study", "sm:selected") in report.transitions


def test_needs_study_progress_after_complete_does_not_unwind(
    state_path: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    """If thinking posts study-progress AFTER a study-complete (out of
    spec but observable), the newest verb wins → no transition this pass."""
    notes_dir = tmp_path / "notes"
    issues = [_needs_study_issue(324)]
    comments = [
        _audit_comment("[SM] study-complete art=art:code findings=[[done]]"),
        _audit_comment("[SM] study-progress note=[[oops]]"),
    ]

    label_rec = LabelRecorder()
    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: comments,
        post_comment=Recorder(),
        edit_labels=label_rec,
        notes_dir=notes_dir,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.transitioned == 0
    assert label_rec.calls == []


def test_needs_study_untrusted_comment_author_is_ignored(
    state_path: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    """An untrusted commenter cannot trigger a transition by pasting the
    study-complete verb."""
    notes_dir = tmp_path / "notes"
    issues = [_needs_study_issue(325)]
    comments = [
        _audit_comment(
            "[SM] study-hint-written task=#325 path=/x.md ts=2026-05-12T00:00:00Z"
        ),
        _audit_comment(
            "[SM] study-complete art=art:code findings=[[fake]]",
            author="random-drive-by",
        ),
    ]

    label_rec = LabelRecorder()
    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: comments,
        post_comment=Recorder(),
        edit_labels=label_rec,
        notes_dir=notes_dir,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.transitioned == 0
    assert label_rec.calls == []


def test_needs_study_dry_run_does_not_write_or_post(
    state_path: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    notes_dir = tmp_path / "notes"
    issues = [_needs_study_issue(330)]

    recorder = Recorder()
    label_rec = LabelRecorder()
    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: [],
        post_comment=recorder,
        edit_labels=label_rec,
        notes_dir=notes_dir,
        dry_run=True,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.hinted == 1  # intent recorded
    assert recorder.posted == []
    assert label_rec.calls == []
    assert not (notes_dir / "sm-needs-study-issue330.md").exists()
    # Dry-run also skips state persistence.
    assert not state_path.is_file()


def test_render_study_hint_audit_shape() -> None:
    out = sm.render_study_hint_audit_comment(
        42,
        "/tmp/hint.md",
        timestamp="2026-05-12T12:00:00+00:00",
    )
    assert out == (
        "[SM] study-hint-written task=#42 path=/tmp/hint.md "
        "ts=2026-05-12T12:00:00+00:00"
    )


# ---------------------------------------------------------------------------
# Issue #212 — sm:needs_study vault auto-advance
# ---------------------------------------------------------------------------


def _write_research_note(
    research_dir: pathlib.Path,
    slug: str,
    *,
    frontmatter: str,
    body: str = "Research findings go here.\n",
) -> pathlib.Path:
    """Write a vault-shaped research note for the #212 vault-scan tests.

    ``frontmatter`` is the literal text between the ``---`` fences, not
    including the fences themselves. ``slug`` is the file stem — the
    dispatcher uses it verbatim when synthesizing the ``findings=[[..]]``
    wikilink in the study-complete audit comment.
    """
    research_dir.mkdir(parents=True, exist_ok=True)
    path = research_dir / f"{slug}.md"
    path.write_text(f"---\n{frontmatter}\n---\n{body}")
    return path


def test_needs_study_auto_advances_on_resolves_issue_frontmatter(
    state_path: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    """Frontmatter ``resolves_issue: N`` triggers the synthetic study-complete."""
    notes_dir = tmp_path / "notes"
    research_dir = tmp_path / "research"
    _write_research_note(
        research_dir,
        slug="2026-05-14-issue-400-findings",
        frontmatter="resolves_issue: 400\nauthor: thinking",
    )
    # Hint already emitted on a prior pass — focus the test on step 3.
    existing_hint_audit = _audit_comment(
        "[SM] study-hint-written task=#400 path=/tmp/x.md ts=2026-05-12T00:00:00Z"
    )
    issues = [_needs_study_issue(400, art_labels=("art:code",))]

    recorder = Recorder()
    label_rec = LabelRecorder()
    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: [existing_hint_audit],
        post_comment=recorder,
        edit_labels=label_rec,
        notes_dir=notes_dir,
        research_dir=research_dir,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    # The synthetic study-complete is the only thing posted this pass;
    # the transition itself happens on the *next* pass via the
    # existing comment-driven path (the freshly-posted comment isn't
    # in the comments list we already fetched).
    assert label_rec.calls == []
    assert report.transitioned == 0
    synth_bodies = [b for _r, _n, b in recorder.posted]
    assert len(synth_bodies) == 1
    body = synth_bodies[0]
    assert body.startswith("[SM] study-complete ")
    assert "art=art:research_note" in body
    assert "findings=[[2026-05-14-issue-400-findings]]" in body
    assert "auto-posted=true" in body
    # Recorder also recorded the right issue number.
    assert recorder.posted[0][1] == 400


def test_needs_study_auto_advances_on_multi_issue_resolves_list(
    state_path: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    """A single research note with ``resolves_issues: [A, B]`` matches both."""
    notes_dir = tmp_path / "notes"
    research_dir = tmp_path / "research"
    _write_research_note(
        research_dir,
        slug="2026-05-14-cross-issue-survey",
        frontmatter="resolves_issues: [401, 402]\nauthor: thinking",
    )
    issues = [
        _needs_study_issue(401, art_labels=("art:code",)),
        _needs_study_issue(402, art_labels=("art:code",)),
    ]
    hint_audit_401 = _audit_comment(
        "[SM] study-hint-written task=#401 path=/tmp/x.md ts=2026-05-12T00:00:00Z"
    )
    hint_audit_402 = _audit_comment(
        "[SM] study-hint-written task=#402 path=/tmp/x.md ts=2026-05-12T00:00:00Z"
    )

    def _comments_for(_repo: str, n: int) -> list[dict]:
        return [hint_audit_401] if n == 401 else [hint_audit_402]

    recorder = Recorder()
    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=_comments_for,
        post_comment=recorder,
        edit_labels=LabelRecorder(),
        notes_dir=notes_dir,
        research_dir=research_dir,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    posted_numbers = sorted(n for _r, n, _b in recorder.posted)
    assert posted_numbers == [401, 402]
    for _repo, _num, body in recorder.posted:
        assert body.startswith("[SM] study-complete ")
        assert "findings=[[2026-05-14-cross-issue-survey]]" in body
        assert "auto-posted=true" in body


def test_needs_study_no_resolving_note_preserves_existing_behavior(
    state_path: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    """When no research note resolves the issue, step 3 is a no-op."""
    notes_dir = tmp_path / "notes"
    research_dir = tmp_path / "research"
    # Vault contains a note, but it resolves a different issue.
    _write_research_note(
        research_dir,
        slug="2026-05-14-some-other-thing",
        frontmatter="resolves_issue: 999",
    )
    issues = [_needs_study_issue(410, art_labels=("art:code",))]
    existing_hint_audit = _audit_comment(
        "[SM] study-hint-written task=#410 path=/tmp/x.md ts=2026-05-12T00:00:00Z"
    )

    recorder = Recorder()
    label_rec = LabelRecorder()
    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: [existing_hint_audit],
        post_comment=recorder,
        edit_labels=label_rec,
        notes_dir=notes_dir,
        research_dir=research_dir,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    # No synthetic comment, no label edit — existing
    # "no parsed study-* comment yet" branch took over.
    assert recorder.posted == []
    assert label_rec.calls == []
    assert report.transitioned == 0


def test_needs_study_auto_advance_is_idempotent_after_auto_post(
    state_path: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    """Second pass: synthetic comment is present → transition fires, no double-post."""
    notes_dir = tmp_path / "notes"
    research_dir = tmp_path / "research"
    _write_research_note(
        research_dir,
        slug="2026-05-14-issue-420-findings",
        frontmatter="resolves_issue: 420",
    )
    issues = [_needs_study_issue(420, art_labels=("art:code",))]
    # Comments as they'd look on pass N+1: hint audit + the synthetic
    # study-complete we posted on pass N.
    prior_auto_post = _audit_comment(
        "[SM] study-complete art=art:research_note "
        "findings=[[2026-05-14-issue-420-findings]] auto-posted=true"
    )
    existing_hint_audit = _audit_comment(
        "[SM] study-hint-written task=#420 path=/tmp/x.md ts=2026-05-12T00:00:00Z"
    )

    recorder = Recorder()
    label_rec = LabelRecorder()
    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: [existing_hint_audit, prior_auto_post],
        post_comment=recorder,
        edit_labels=label_rec,
        notes_dir=notes_dir,
        research_dir=research_dir,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    # Transition fires this pass — comment-driven path matched.
    assert report.transitioned == 1
    assert (420, "sm:needs_study", "sm:selected") in report.transitions
    # The only newly-posted comment is the [SM] transition audit;
    # NO second [SM] study-complete (no double-post).
    new_study_completes = [
        b for _r, _n, b in recorder.posted if b.startswith("[SM] study-complete ")
    ]
    assert new_study_completes == []
    transition_bodies = [
        b for _r, _n, b in recorder.posted if "transition" in b and "study-complete" in b
    ]
    assert len(transition_bodies) == 1


def test_needs_study_auto_advance_dry_run_does_not_post(
    state_path: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    """Dry-run logs the intent but never touches GitHub."""
    notes_dir = tmp_path / "notes"
    research_dir = tmp_path / "research"
    _write_research_note(
        research_dir,
        slug="2026-05-14-dry-run",
        frontmatter="resolves_issue: 430",
    )
    issues = [_needs_study_issue(430, art_labels=("art:code",))]
    existing_hint_audit = _audit_comment(
        "[SM] study-hint-written task=#430 path=/tmp/x.md ts=2026-05-12T00:00:00Z"
    )

    recorder = Recorder()
    label_rec = LabelRecorder()
    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: [existing_hint_audit],
        post_comment=recorder,
        edit_labels=label_rec,
        notes_dir=notes_dir,
        research_dir=research_dir,
        dry_run=True,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert recorder.posted == []
    assert label_rec.calls == []
    assert report.transitioned == 0


def test_find_resolving_research_note_returns_none_when_dir_missing(
    tmp_path: pathlib.Path,
) -> None:
    """Missing ``research_dir`` is benign — the scan returns None."""
    research_dir = tmp_path / "does-not-exist"
    assert sm._find_resolving_research_note(42, research_dir) is None


def test_find_resolving_research_note_skips_notes_without_frontmatter(
    tmp_path: pathlib.Path,
) -> None:
    """Plain-markdown files (no ``---`` fence) don't blow up the scan."""
    research_dir = tmp_path / "research"
    research_dir.mkdir()
    (research_dir / "plain.md").write_text("# No frontmatter here\n\nJust text.\n")
    _write_research_note(
        research_dir,
        slug="2026-05-14-real-note",
        frontmatter="resolves_issue: 500",
    )
    found = sm._find_resolving_research_note(500, research_dir)
    assert found is not None
    assert found.name == "2026-05-14-real-note.md"


def test_find_resolving_research_note_tolerates_string_int(
    tmp_path: pathlib.Path,
) -> None:
    """Frontmatter as ``resolves_issue: "#212"`` (octothorped string) still matches."""
    research_dir = tmp_path / "research"
    _write_research_note(
        research_dir,
        slug="2026-05-14-octothorped",
        frontmatter='resolves_issue: "#212"',
    )
    found = sm._find_resolving_research_note(212, research_dir)
    assert found is not None
    assert found.name == "2026-05-14-octothorped.md"


def test_render_auto_study_complete_comment_shape() -> None:
    out = sm.render_auto_study_complete_comment("2026-05-14-slug")
    assert out == (
        "[SM] study-complete art=art:research_note "
        "findings=[[2026-05-14-slug]] auto-posted=true"
    )


def test_dispatcher_state_carries_needs_study_field_across_load_save(
    state_path: pathlib.Path,
) -> None:
    """Forward-compat: pre-#157 state files load with empty ledger; new
    field persists on save."""
    state_path.write_text(
        json.dumps({"version": sm.STATE_VERSION, "hello_commented": [1, 2]})
    )
    loaded = sm.load_state(state_path)
    assert loaded.hello_commented == [1, 2]
    assert loaded.needs_study_hinted == []

    loaded.mark_needs_study_hint(42)
    loaded.mark_needs_study_hint(43)
    sm.save_state(state_path, loaded)
    on_disk = json.loads(state_path.read_text())
    assert on_disk["needs_study_hinted"] == [42, 43]
    assert on_disk["hello_commented"] == [1, 2]


def test_dispatcher_state_needs_study_fifo_eviction() -> None:
    state = sm.DispatcherState()
    for n in range(1, sm.SEEN_ISSUE_CAP + 1):
        state.mark_needs_study_hint(n)
    assert len(state.needs_study_hinted) == sm.SEEN_ISSUE_CAP
    state.mark_needs_study_hint(sm.SEEN_ISSUE_CAP + 1)
    assert len(state.needs_study_hinted) == sm.SEEN_ISSUE_CAP
    assert 1 not in state.needs_study_hinted


# ---------------------------------------------------------------------------
# Issue #162 — sm:draft route-to-study and sm:selected return-to-study
# ---------------------------------------------------------------------------


def _draft_issue(
    number: int,
    *,
    art_labels: tuple[str, ...] = ("art:code",),
    author: str = "jcronq",
    title: str = "Drafted task",
) -> dict:
    return _make_issue(
        number,
        author=author,
        sm_labels=("sm:draft",),
        art_labels=art_labels,
        title=title,
    )


def test_draft_route_to_study_transitions_to_needs_study(
    state_path: pathlib.Path,
) -> None:
    """A trusted ``[SM] route-to-study`` on a draft issue moves it to
    sm:needs_study."""
    issues = [_draft_issue(400)]
    comments = [_audit_comment("[SM] route-to-study")]

    recorder = Recorder()
    label_rec = LabelRecorder()
    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: comments,
        post_comment=recorder,
        edit_labels=label_rec,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.transitioned == 1
    assert (400, "sm:draft", "sm:needs_study") in report.transitions
    assert len(label_rec.calls) == 1
    edit = label_rec.calls[0]
    assert edit["add"] == ["sm:needs_study"]
    assert edit["remove"] == ["sm:draft"]
    # Transition audit comment posted.
    bodies = [b for _r, _n, b in recorder.posted]
    assert any(
        'from=draft to=needs_study reason="route-to-study"' in b for b in bodies
    )


def test_draft_route_to_study_swaps_art_label(state_path: pathlib.Path) -> None:
    """``art=`` on the comment swaps the issue's art:* alongside the
    sm:* transition."""
    issues = [_draft_issue(401, art_labels=("art:code",))]
    comments = [_audit_comment("[SM] route-to-study art=art:research_note")]

    label_rec = LabelRecorder()
    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: comments,
        post_comment=Recorder(),
        edit_labels=label_rec,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.transitioned == 1
    edit = label_rec.calls[0]
    assert set(edit["add"]) == {"sm:needs_study", "art:research_note"}
    assert set(edit["remove"]) == {"sm:draft", "art:code"}


def test_draft_route_to_study_unknown_art_does_not_transition(
    state_path: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    """``art:bogus`` is rejected by the parser → no transition. The
    parser-rejected comment is functionally equivalent to no
    RouteToStudy at all, so issue #235's triage surface still fires."""
    issues = [_draft_issue(402)]
    comments = [_audit_comment("[SM] route-to-study art=art:bogus")]
    logged: list[str] = []
    surface_dir = tmp_path / "surface"

    label_rec = LabelRecorder()
    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: comments,
        post_comment=Recorder(),
        edit_labels=label_rec,
        triage_surface_dir=surface_dir,
        now_iso=_frozen_now,
        log=logged.append,
    )

    assert exit_code == 0
    assert report.transitioned == 0
    assert label_rec.calls == []
    assert any("art:bogus" in m and "whitelist" in m for m in logged)


def test_draft_untrusted_comment_author_is_ignored(
    state_path: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    """Forged route-to-study from a non-trusted commenter doesn't transition."""
    issues = [_draft_issue(403)]
    comments = [_audit_comment("[SM] route-to-study", author="random-drive-by")]

    label_rec = LabelRecorder()
    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: comments,
        post_comment=Recorder(),
        edit_labels=label_rec,
        triage_surface_dir=tmp_path / "surface",
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.transitioned == 0
    assert label_rec.calls == []


def test_draft_with_no_route_to_study_comment_stays(
    state_path: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    """Regression: a draft issue with only unrelated comments does not move."""
    issues = [_draft_issue(404)]
    comments = [_audit_comment("looks promising — let me think about it")]

    label_rec = LabelRecorder()
    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: comments,
        post_comment=Recorder(),
        edit_labels=label_rec,
        triage_surface_dir=tmp_path / "surface",
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.transitioned == 0
    assert label_rec.calls == []


def test_draft_route_to_study_untrusted_issue_author_skipped(
    state_path: pathlib.Path,
) -> None:
    """Trust filter still applies at the issue level — an untrusted *issue*
    author is filtered out before the comment scan even runs."""
    issues = [_draft_issue(405, author="random-drive-by")]
    comments = [_audit_comment("[SM] route-to-study")]

    label_rec = LabelRecorder()
    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: comments,
        post_comment=Recorder(),
        edit_labels=label_rec,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.transitioned == 0
    assert report.skipped_trust == 1
    assert label_rec.calls == []


def test_draft_route_to_study_dry_run_records_intent_only(
    state_path: pathlib.Path,
) -> None:
    issues = [_draft_issue(406)]
    comments = [_audit_comment("[SM] route-to-study")]

    recorder = Recorder()
    label_rec = LabelRecorder()
    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: comments,
        post_comment=recorder,
        edit_labels=label_rec,
        now_iso=_frozen_now,
        dry_run=True,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.transitioned == 1
    assert (406, "sm:draft", "sm:needs_study") in report.transitions
    assert recorder.posted == []
    assert label_rec.calls == []


# ---------------------------------------------------------------------------
# Issue #235 — sm:draft triage surface emission
# ---------------------------------------------------------------------------


# Stub validator for triage-surface tests: the live ``_validate_issue``
# helper shells out to ``gh issue view`` which can't reach GitHub from
# pytest. Tests that exercise the triage-surface code path inject this
# always-pass stub so the validation gate doesn't short-circuit the
# behavior under test. The PR-filter regression test exercises the gate
# itself separately.
def _stub_validate_issue_ok(*, repo: str, number: int) -> tuple[bool, str]:
    return True, "ok"


def test_draft_no_route_to_study_emits_triage_surface(
    state_path: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    """A draft with no trusted route-to-study comment gets a one-shot
    triage surface so Speaking can decide instead of the issue sitting
    silently (issue #235)."""
    issues = [_draft_issue(410, title="FTS5 phase 3")]
    issues[0]["body"] = "Wire up the FTS5 index for incremental refresh."
    surface_dir = tmp_path / "surface"

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: [],
        post_comment=Recorder(),
        edit_labels=LabelRecorder(),
        triage_surface_dir=surface_dir,
        now_iso=_frozen_now,
        log=lambda _m: None,
        validate_issue=_stub_validate_issue_ok,
    )

    assert exit_code == 0
    assert report.transitioned == 0
    assert report.triage_surfaced == 1
    written = list(surface_dir.glob("*.md"))
    assert len(written) == 1
    contents = written[0].read_text()
    # Frontmatter carries the discriminator + issue payload Speaking
    # needs to decide without re-fetching.
    assert "action: triage-sm-draft" in contents
    assert "priority: triage" in contents
    assert "issue_number: 410" in contents
    assert "repo: jcronq/alice" in contents
    assert "issue_url: https://github.com/jcronq/alice/issues/410" in contents
    assert 'issue_title: "FTS5 phase 3"' in contents
    assert "author: jcronq" in contents
    assert "art_label: art:code" in contents
    # Body is included verbatim for short payloads.
    assert "Wire up the FTS5 index" in contents
    # Ledger marked so re-runs dedup.
    state_data = json.loads(state_path.read_text())
    assert state_data["triage_surfaced"] == [410]


def test_draft_triage_surface_deduped_on_second_pass(
    state_path: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    """Second dispatcher pass against the same idle draft must not
    write a duplicate triage surface (issue #235 — would otherwise
    re-fire every 60-second cycle)."""
    issues = [_draft_issue(411)]
    surface_dir = tmp_path / "surface"

    # First pass — surface fires.
    sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: [],
        post_comment=Recorder(),
        edit_labels=LabelRecorder(),
        triage_surface_dir=surface_dir,
        now_iso=_frozen_now,
        log=lambda _m: None,
        validate_issue=_stub_validate_issue_ok,
    )
    first_pass_files = sorted(surface_dir.glob("*.md"))
    assert len(first_pass_files) == 1

    # Second pass — dedup ledger short-circuits, no new surface.
    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: [],
        post_comment=Recorder(),
        edit_labels=LabelRecorder(),
        triage_surface_dir=surface_dir,
        now_iso=_frozen_now,
        log=lambda _m: None,
        validate_issue=_stub_validate_issue_ok,
    )

    assert exit_code == 0
    assert report.triage_surfaced == 0
    assert sorted(surface_dir.glob("*.md")) == first_pass_files


def test_draft_triage_surface_dry_run_does_not_write(
    state_path: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    """Dry-run records the intent in the report but writes no surface
    file and does not mark the ledger (so a real pass still fires)."""
    issues = [_draft_issue(412)]
    surface_dir = tmp_path / "surface"

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: [],
        post_comment=Recorder(),
        edit_labels=LabelRecorder(),
        triage_surface_dir=surface_dir,
        dry_run=True,
        now_iso=_frozen_now,
        log=lambda _m: None,
        validate_issue=_stub_validate_issue_ok,
    )

    assert exit_code == 0
    assert report.triage_surfaced == 1
    assert not surface_dir.exists() or list(surface_dir.glob("*.md")) == []


def test_draft_route_to_study_clears_triage_surfaced_ledger(
    state_path: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    """A successful route-to-study transition clears the dedup ledger so
    a future re-entry into sm:draft re-emits the triage surface (e.g.
    operator manually re-labels a closed draft)."""
    surface_dir = tmp_path / "surface"

    # Seed the ledger by running an idle-draft pass first.
    idle_issues = [_draft_issue(413)]
    sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: idle_issues,
        list_comments=lambda repo, n: [],
        post_comment=Recorder(),
        edit_labels=LabelRecorder(),
        triage_surface_dir=surface_dir,
        now_iso=_frozen_now,
        log=lambda _m: None,
        validate_issue=_stub_validate_issue_ok,
    )
    state_data = json.loads(state_path.read_text())
    assert state_data["triage_surfaced"] == [413]

    # Speaking posts route-to-study; the next pass transitions and
    # clears the ledger.
    routed_comments = [_audit_comment("[SM] route-to-study")]
    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: idle_issues,
        list_comments=lambda repo, n: routed_comments,
        post_comment=Recorder(),
        edit_labels=LabelRecorder(),
        triage_surface_dir=surface_dir,
        now_iso=_frozen_now,
        log=lambda _m: None,
        validate_issue=_stub_validate_issue_ok,
    )

    assert exit_code == 0
    assert report.transitioned == 1
    state_data = json.loads(state_path.read_text())
    assert state_data["triage_surfaced"] == []


# ---------------------------------------------------------------------------
# Issue #294 (EC-2) — sm:draft art:* auto-classifier hook
# ---------------------------------------------------------------------------


def test_draft_without_art_label_auto_classifies_via_keyword(
    state_path: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    """A draft with no ``art:*`` triggers the classifier hook; a
    bug-keyword in the title maps to the ``art:code`` whitelisted
    label via :data:`_CATEGORY_LABEL` (bug → code)."""
    issue = _draft_issue(
        2940,
        art_labels=(),
        title="bug: spawn-loop stalls",
    )
    issue["body"] = "Dispatcher fails to transition on design-ready."
    issues = [issue]
    surface_dir = tmp_path / "surface"

    label_rec = LabelRecorder()
    exit_code, _report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: [],
        post_comment=Recorder(),
        edit_labels=label_rec,
        triage_surface_dir=surface_dir,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    # The classifier fires on the unlabelled draft. Bug-category keywords
    # map to art:code under the post-#352 whitelist-only emission scheme.
    classifier_edits = [
        c for c in label_rec.calls
        if c["number"] == 2940 and c["add"] == ["art:code"]
    ]
    assert len(classifier_edits) == 1


def test_draft_without_art_label_falls_back_to_pending(
    state_path: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    """A draft with zero keyword matches in title/body gets
    ``art:pending`` so the triage surface still fires."""
    issue = _draft_issue(2941, art_labels=(), title="Untitled")
    issue["body"] = ""
    issues = [issue]
    surface_dir = tmp_path / "surface"

    label_rec = LabelRecorder()
    sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: [],
        post_comment=Recorder(),
        edit_labels=label_rec,
        triage_surface_dir=surface_dir,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    pending_edits = [
        c for c in label_rec.calls
        if c["number"] == 2941 and c["add"] == ["art:pending"]
    ]
    assert len(pending_edits) == 1


def test_draft_with_existing_art_label_skips_classifier(
    state_path: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    """A draft that already carries ``art:code`` must NOT be
    re-classified — the classifier only fills the gap."""
    issue = _draft_issue(
        2942, art_labels=("art:code",), title="bug everywhere fails"
    )
    issues = [issue]
    surface_dir = tmp_path / "surface"

    label_rec = LabelRecorder()
    sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: [],
        post_comment=Recorder(),
        edit_labels=label_rec,
        triage_surface_dir=surface_dir,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    # No add= containing art:* for this issue.
    classifier_edits = [
        c for c in label_rec.calls
        if c["number"] == 2942
        and any(lab.startswith("art:") for lab in c["add"])
    ]
    assert classifier_edits == []


def test_draft_classifier_dry_run_does_not_write(
    state_path: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    """``--dry-run`` records intent in the log but never calls
    ``edit_labels`` with an ``art:*`` add."""
    issue = _draft_issue(2943, art_labels=(), title="crash everywhere")
    issues = [issue]
    surface_dir = tmp_path / "surface"

    label_rec = LabelRecorder()
    sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: [],
        post_comment=Recorder(),
        edit_labels=label_rec,
        triage_surface_dir=surface_dir,
        dry_run=True,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    classifier_edits = [
        c for c in label_rec.calls
        if c["number"] == 2943
        and any(lab.startswith("art:") for lab in c["add"])
    ]
    assert classifier_edits == []


def test_selected_return_to_study_transitions_back_to_needs_study(
    state_path: pathlib.Path,
) -> None:
    """A worker-emitted ``[SM] return-to-study reason=...`` on an
    sm:selected issue reverses the state."""
    issues = [_make_issue(500)]
    comments = [
        _audit_comment(
            '[SM] return-to-study reason="need design clarification on caching"'
        ),
    ]

    recorder = Recorder()
    label_rec = LabelRecorder()
    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: comments,
        post_comment=recorder,
        edit_labels=label_rec,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.transitioned == 1
    assert (500, "sm:selected", "sm:needs_study") in report.transitions
    edit = label_rec.calls[0]
    assert edit["add"] == ["sm:needs_study"]
    assert edit["remove"] == ["sm:selected"]
    # Transition audit captures the reason verbatim.
    bodies = [b for _r, _n, b in recorder.posted]
    assert any("return-to-study" in b and "need design clarification" in b for b in bodies)


def test_selected_return_to_study_short_circuits_hello_and_spawn(
    state_path: pathlib.Path,
) -> None:
    """When a return-to-study comment is present, dispatcher must NOT post
    hello or attempt to spawn — the issue is leaving sm:selected this pass,
    so the concurrency slot stays free."""
    issues = [_make_issue(501)]
    comments = [_audit_comment('[SM] return-to-study reason="x"')]

    spawn_calls: list = []

    def fake_spawn(_issue, _art, _repo):
        spawn_calls.append(_issue["number"])
        return "fake-spawn-id"

    recorder = Recorder()
    label_rec = LabelRecorder()
    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=True,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: comments,
        post_comment=recorder,
        edit_labels=label_rec,
        find_linked_pr=_no_pr,
        pr_merge_status=_no_call,
        master_ci_status=_no_call,
        has_live_spawn=lambda _n: False,
        count_running=lambda: 0,
        spawn=fake_spawn,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    # Transitioned, no spawn fired, no dispatcher-hello posted.
    assert report.transitioned == 1
    assert (501, "sm:selected", "sm:needs_study") in report.transitions
    assert spawn_calls == []
    assert report.spawned == 0
    bodies = [b for _r, _n, b in recorder.posted]
    assert not any("dispatcher-hello" in b for b in bodies)


def test_selected_without_return_to_study_proceeds_normally(
    state_path: pathlib.Path,
) -> None:
    """Regression: an unrelated comment on sm:selected does not block the
    normal hello/T1 path."""
    issues = [_make_issue(502)]
    comments = [_audit_comment("not an SM-protocol comment")]

    recorder = Recorder()
    label_rec = LabelRecorder()
    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: comments,
        post_comment=recorder,
        edit_labels=label_rec,
        find_linked_pr=_no_pr,
        pr_merge_status=_no_call,
        master_ci_status=_no_call,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.transitioned == 0
    assert report.posted == 1  # hello fired
    assert label_rec.calls == []


def test_selected_return_to_study_untrusted_author_is_ignored(
    state_path: pathlib.Path,
) -> None:
    """A forged return-to-study comment from an untrusted author must not
    trigger a transition."""
    issues = [_make_issue(503)]
    comments = [
        _audit_comment(
            '[SM] return-to-study reason="forged"',
            author="random-drive-by",
        ),
    ]

    label_rec = LabelRecorder()
    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: comments,
        post_comment=Recorder(),
        edit_labels=label_rec,
        find_linked_pr=_no_pr,
        pr_merge_status=_no_call,
        master_ci_status=_no_call,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    # No return-to-study transition; the normal hello flow still ran.
    assert (503, "sm:selected", "sm:needs_study") not in report.transitions
    assert label_rec.calls == []


def test_selected_return_to_study_dry_run_records_intent_only(
    state_path: pathlib.Path,
) -> None:
    issues = [_make_issue(504)]
    comments = [_audit_comment('[SM] return-to-study reason="x"')]

    recorder = Recorder()
    label_rec = LabelRecorder()
    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: comments,
        post_comment=recorder,
        edit_labels=label_rec,
        find_linked_pr=_no_pr,
        pr_merge_status=_no_call,
        master_ci_status=_no_call,
        now_iso=_frozen_now,
        dry_run=True,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.transitioned == 1
    assert (504, "sm:selected", "sm:needs_study") in report.transitions
    assert recorder.posted == []
    assert label_rec.calls == []




# ---------------------------------------------------------------------------
# Issue #164 — sm:designing / design_review / designed / compacting / building
# ---------------------------------------------------------------------------


def _design_issue(
    number: int,
    *,
    sm_label: str,
    body: str = "design this",
    art_labels: tuple[str, ...] = ("art:code",),
    author: str = "jcronq",
    title: str = "Design task",
) -> dict:
    return _make_issue(
        number,
        author=author,
        sm_labels=(sm_label,),
        art_labels=art_labels,
        title=title,
    ) | {"body": body}


# ----- _process_designing -----


def test_designing_design_ready_transitions_to_design_review(
    state_path: pathlib.Path,
) -> None:
    issues = [_design_issue(400, sm_label="sm:designing")]
    comments = [
        _audit_comment(
            "[SM] design-ready note=[[2026-05-13-design-400]] author=alice"
        ),
    ]
    recorder = Recorder()
    label_rec = LabelRecorder()

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: comments,
        post_comment=recorder,
        edit_labels=label_rec,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.transitioned == 1
    assert (400, "sm:designing", "sm:design_review") in report.transitions
    assert len(label_rec.calls) == 1
    edit = label_rec.calls[0]
    assert edit["add"] == ["sm:design_review"]
    assert edit["remove"] == ["sm:designing"]
    bodies = [b for _r, _n, b in recorder.posted]
    assert any("from=designing to=design_review" in b for b in bodies)
    assert any(b.startswith("[SM] design-ready-audit") for b in bodies)
    assert any("note=[[2026-05-13-design-400]]" in b for b in bodies)


def test_designing_without_design_ready_is_no_op(
    state_path: pathlib.Path,
) -> None:
    issues = [_design_issue(401, sm_label="sm:designing")]
    label_rec = LabelRecorder()
    recorder = Recorder()
    logged: list[str] = []

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: [],
        post_comment=recorder,
        edit_labels=label_rec,
        now_iso=_frozen_now,
        log=logged.append,
    )

    assert exit_code == 0
    assert report.transitioned == 0
    assert label_rec.calls == []
    assert recorder.posted == []
    assert any("no [SM] design-ready comment yet" in m for m in logged)


def test_designing_malformed_design_ready_is_no_op(
    state_path: pathlib.Path,
) -> None:
    """Missing required ``note`` / ``author`` fields → parser rejects, handler stays."""
    issues = [_design_issue(402, sm_label="sm:designing")]
    # Missing the wikilink target — parser returns None.
    comments = [_audit_comment("[SM] design-ready note=plain-text author=alice")]
    label_rec = LabelRecorder()

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: comments,
        post_comment=Recorder(),
        edit_labels=label_rec,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.transitioned == 0
    assert label_rec.calls == []


def test_designing_untrusted_design_ready_does_not_transition(
    state_path: pathlib.Path,
) -> None:
    issues = [_design_issue(403, sm_label="sm:designing")]
    comments = [
        _audit_comment(
            "[SM] design-ready note=[[forged]] author=alice",
            author="random-drive-by",
        ),
    ]
    label_rec = LabelRecorder()

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: comments,
        post_comment=Recorder(),
        edit_labels=label_rec,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.transitioned == 0
    assert label_rec.calls == []


# ----- _process_design_review -----


def test_design_review_design_approved_transitions_to_designed(
    state_path: pathlib.Path,
) -> None:
    issues = [_design_issue(410, sm_label="sm:design_review")]
    comments = [_audit_comment("[SM] design-approved")]
    recorder = Recorder()
    label_rec = LabelRecorder()

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: comments,
        post_comment=recorder,
        edit_labels=label_rec,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.transitioned == 1
    assert (410, "sm:design_review", "sm:designed") in report.transitions
    edit = label_rec.calls[0]
    assert edit["add"] == ["sm:designed"]
    assert edit["remove"] == ["sm:design_review"]
    assert any(
        "from=design_review to=designed" in b for _r, _n, b in recorder.posted
    )


def test_design_review_approved_clears_revision_counter(
    state_path: pathlib.Path,
) -> None:
    """A prior revise streak must be cleared on approve so a future
    re-entry starts fresh."""
    # Pre-seed state with 2 prior revisions on issue 411.
    state = sm.DispatcherState()
    state.design_revisions[411] = 2
    sm.save_state(state_path, state)

    issues = [_design_issue(411, sm_label="sm:design_review")]
    comments = [_audit_comment("[SM] design-approved")]

    sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: comments,
        post_comment=Recorder(),
        edit_labels=LabelRecorder(),
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    persisted = sm.load_state(state_path)
    assert 411 not in persisted.design_revisions


def test_design_review_design_revise_bounces_to_designing(
    state_path: pathlib.Path,
) -> None:
    issues = [_design_issue(412, sm_label="sm:design_review")]
    comments = [
        _audit_comment(
            '[SM] design-revise reason="needs more detail" feedback=[[fb-412]]'
        ),
    ]
    recorder = Recorder()
    label_rec = LabelRecorder()

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: comments,
        post_comment=recorder,
        edit_labels=label_rec,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.transitioned == 1
    assert (412, "sm:design_review", "sm:designing") in report.transitions
    edit = label_rec.calls[0]
    assert edit["add"] == ["sm:designing"]
    assert edit["remove"] == ["sm:design_review"]
    # Revision counter is bumped to 1 on first bounce.
    persisted = sm.load_state(state_path)
    assert persisted.design_revisions.get(412) == 1
    assert any(
        "from=design_review to=designing" in b and "iteration=1" in b
        for _r, _n, b in recorder.posted
    )


def test_design_review_revise_at_cap_routes_to_rejected(
    state_path: pathlib.Path,
) -> None:
    """The (cap+1)th revise bounces straight to ``sm:rejected``."""
    state = sm.DispatcherState()
    state.design_revisions[413] = sm.DESIGN_REVISION_CAP  # already at the cap
    sm.save_state(state_path, state)

    issues = [_design_issue(413, sm_label="sm:design_review")]
    comments = [
        _audit_comment(
            '[SM] design-revise reason="still wrong" feedback=[[fb-413]]'
        ),
    ]
    recorder = Recorder()
    label_rec = LabelRecorder()

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: comments,
        post_comment=recorder,
        edit_labels=label_rec,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.transitioned == 1
    assert (413, "sm:design_review", "sm:rejected") in report.transitions
    edit = label_rec.calls[0]
    assert edit["add"] == ["sm:rejected"]
    assert edit["remove"] == ["sm:design_review"]
    bodies = [b for _r, _n, b in recorder.posted]
    assert any("from=design_review to=rejected" in b for b in bodies)
    assert any(b.startswith("[SM] design-revisions-capped") for b in bodies)
    assert any(f"cap={sm.DESIGN_REVISION_CAP}" in b for b in bodies)
    # Counter cleared after the terminal transition so a fresh re-entry
    # (manual relabel) starts at zero again.
    persisted = sm.load_state(state_path)
    assert 413 not in persisted.design_revisions


def test_design_review_revise_iterations_count_across_passes(
    state_path: pathlib.Path,
) -> None:
    """Three revises in a row → three bounces; the fourth trips the cap."""
    label_rec = LabelRecorder()

    def _run_once(comments: list[dict]) -> sm.RunReport:
        issues = [_design_issue(414, sm_label="sm:design_review")]
        _ec, rep = sm.run(
            repo="jcronq/alice",
            state_path=state_path,
            enable_spawn=False,
            enable_cleanup=False,
            enable_verify=False,
            list_issues=lambda repo: issues,
            list_comments=lambda repo, n: comments,
            post_comment=Recorder(),
            edit_labels=label_rec,
            now_iso=_frozen_now,
            log=lambda _m: None,
        )
        return rep

    # Three iteration bounces.
    for i in range(1, sm.DESIGN_REVISION_CAP + 1):
        rep = _run_once(
            [
                _audit_comment(
                    f'[SM] design-revise reason="iter-{i}" feedback=[[fb-{i}]]'
                )
            ]
        )
        assert (414, "sm:design_review", "sm:designing") in rep.transitions
    persisted = sm.load_state(state_path)
    assert persisted.design_revisions[414] == sm.DESIGN_REVISION_CAP

    # Fourth revise → rejected.
    rep = _run_once(
        [
            _audit_comment(
                '[SM] design-revise reason="iter-4" feedback=[[fb-4]]'
            )
        ]
    )
    assert (414, "sm:design_review", "sm:rejected") in rep.transitions


def test_design_review_no_recognized_comment_is_no_op(
    state_path: pathlib.Path,
) -> None:
    issues = [_design_issue(415, sm_label="sm:design_review")]
    label_rec = LabelRecorder()
    logged: list[str] = []

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: [_audit_comment("looks good")],
        post_comment=Recorder(),
        edit_labels=label_rec,
        now_iso=_frozen_now,
        log=logged.append,
    )

    assert exit_code == 0
    assert report.transitioned == 0
    assert label_rec.calls == []
    assert any(
        "awaiting design-approved" in m for m in logged
    ), logged


# ---------------------------------------------------------------------------
# Issue #344 — design-reviewer spawn at sm:design_review
# ---------------------------------------------------------------------------
#
# When the reviewer callables are wired, sm:design_review issues with no
# parsed verdict should spawn an automated reviewer instead of sitting
# indefinitely. The reviewer's verdict comment is parsed by the existing
# DesignApproved / DesignRevise paths on the next pass.


def test_design_review_no_verdict_spawns_reviewer(
    state_path: pathlib.Path, tmp_path: pathlib.Path, monkeypatch
) -> None:
    """No parsed verdict + reviewer wired + design-ready slug resolves →
    spawn fires, no transition this pass."""
    # The handler resolves the design note path from the slug. Point
    # DESIGNS_DIR at a tmp_path that contains the slug file.
    designs_dir = tmp_path / "designs"
    designs_dir.mkdir()
    (designs_dir / "test-design-slug.md").write_text("# design")
    import alice_forge.sm.legacy.handlers.designed as _designed_mod

    monkeypatch.setattr(_designed_mod, "DESIGNS_DIR", designs_dir)

    issues = [_design_issue(950, sm_label="sm:design_review")]
    comments = [
        _audit_comment(
            "[SM] design-ready note=[[test-design-slug]] author=jcronq"
        ),
    ]
    spawn_calls: list[tuple[int, str, str]] = []

    def _spawn_design_reviewer(
        issue, art_label, repo, *, design_note_path
    ):
        spawn_calls.append((issue["number"], art_label, str(design_note_path)))
        return f"spawn-{issue['number']}-stub"

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=True,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda _r: issues,
        list_comments=lambda _r, _n: comments,
        post_comment=Recorder(),
        edit_labels=LabelRecorder(),
        has_live_design_reviewer_spawn=lambda _n: False,
        count_running_design_reviewer=lambda: 0,
        spawn_design_reviewer=_spawn_design_reviewer,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.transitioned == 0
    assert report.spawned == 1
    assert spawn_calls == [
        (950, "art:code", str(designs_dir / "test-design-slug.md")),
    ]
    assert (950, "art:code", "spawn-950-stub") in report.spawn_records


def test_design_review_live_reviewer_spawn_blocks_new_spawn(
    state_path: pathlib.Path, tmp_path: pathlib.Path, monkeypatch
) -> None:
    """A live design-reviewer spawn for the same issue prevents a
    duplicate spawn — the existing one will produce the verdict."""
    designs_dir = tmp_path / "designs"
    designs_dir.mkdir()
    (designs_dir / "live-spawn-slug.md").write_text("# design")
    import alice_forge.sm.legacy.handlers.designed as _designed_mod

    monkeypatch.setattr(_designed_mod, "DESIGNS_DIR", designs_dir)

    issues = [_design_issue(951, sm_label="sm:design_review")]
    comments = [
        _audit_comment(
            "[SM] design-ready note=[[live-spawn-slug]] author=jcronq"
        ),
    ]

    def _spawn_design_reviewer(*a, **kw):
        raise AssertionError("must not spawn when a live reviewer exists")

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=True,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda _r: issues,
        list_comments=lambda _r, _n: comments,
        post_comment=Recorder(),
        edit_labels=LabelRecorder(),
        has_live_design_reviewer_spawn=lambda _n: True,
        count_running_design_reviewer=lambda: 1,
        spawn_design_reviewer=_spawn_design_reviewer,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.transitioned == 0
    assert report.spawned == 0


def test_design_review_pool_full_defers_spawn(
    state_path: pathlib.Path, tmp_path: pathlib.Path, monkeypatch
) -> None:
    """When the reviewer pool is at cap, no new spawn fires."""
    designs_dir = tmp_path / "designs"
    designs_dir.mkdir()
    (designs_dir / "pool-full-slug.md").write_text("# design")
    import alice_forge.sm.legacy.handlers.designed as _designed_mod

    monkeypatch.setattr(_designed_mod, "DESIGNS_DIR", designs_dir)

    issues = [_design_issue(952, sm_label="sm:design_review")]
    comments = [
        _audit_comment(
            "[SM] design-ready note=[[pool-full-slug]] author=jcronq"
        ),
    ]

    def _spawn_design_reviewer(*a, **kw):
        raise AssertionError("must not spawn when pool is full")

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=True,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda _r: issues,
        list_comments=lambda _r, _n: comments,
        post_comment=Recorder(),
        edit_labels=LabelRecorder(),
        has_live_design_reviewer_spawn=lambda _n: False,
        # Pool exactly at the cap.
        count_running_design_reviewer=lambda: sm.MAX_CONCURRENT_DESIGN_REVIEWER_SPAWNS,
        spawn_design_reviewer=_spawn_design_reviewer,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.spawned == 0


def test_design_review_no_design_ready_slug_skips_spawn(
    state_path: pathlib.Path,
) -> None:
    """No design-ready comment ever posted → reviewer can't run.
    Handler should log and stay rather than spawn a doomed reviewer."""
    issues = [_design_issue(953, sm_label="sm:design_review")]

    def _spawn_design_reviewer(*a, **kw):
        raise AssertionError("must not spawn without a design-ready slug")

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=True,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda _r: issues,
        list_comments=lambda _r, _n: [],
        post_comment=Recorder(),
        edit_labels=LabelRecorder(),
        has_live_design_reviewer_spawn=lambda _n: False,
        count_running_design_reviewer=lambda: 0,
        spawn_design_reviewer=_spawn_design_reviewer,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.spawned == 0


# ----- CLI verdict parsing -----


def test_design_review_cli_parses_approved_verdict() -> None:
    """The CLI parses the final response line for the verdict prefix."""
    from alice_speaking.cli.perissue_review import parse_verdict_line

    response = (
        "Reading the design note...\n\nThe alternatives are clearly stated.\n"
        "The tests cover the new path.\n\n"
        "[SM] design-approved by speaking — design is sound; the chosen "
        "alternative correctly handles the silent-failure case."
    )
    verdict = parse_verdict_line(response)
    assert verdict is not None
    assert verdict.startswith("[SM] design-approved")


def test_design_review_cli_parses_revise_verdict() -> None:
    from alice_speaking.cli.perissue_review import parse_verdict_line

    response = (
        'I notice the design omits prior art on similar refactors.\n\n'
        '[SM] design-revise reason="missing prior art section" — the design '
        "should cite the wake-cadence refactor."
    )
    verdict = parse_verdict_line(response)
    assert verdict is not None
    assert verdict.startswith("[SM] design-revise reason=")


def test_design_review_cli_returns_none_for_missing_verdict() -> None:
    """When the final line isn't a verdict prefix, parsing returns None
    so the CLI's failsafe revise path fires."""
    from alice_speaking.cli.perissue_review import parse_verdict_line

    response = "I'm thinking about this... maybe approve, maybe not."
    assert parse_verdict_line(response) is None


# ----- _process_designed -----


def _make_live_spawn_dir(tmp_path: pathlib.Path, issue_number: int) -> pathlib.Path:
    """Build a fake live per-issue spawn dir with the dispatcher's
    PID as the pidfile (so the live-check accepts it)."""
    import os

    spawn_root = tmp_path / "sm-spawns"
    spawn_root.mkdir(parents=True, exist_ok=True)
    child = spawn_root / f"spawn-{issue_number}-1700000000"
    child.mkdir()
    (child / "pidfile").write_text(str(os.getpid()))
    return child


def test_designed_writes_signal_and_transitions_to_compacting(
    state_path: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    """Legacy compact-signal lane still fires for non-art:code artifacts.

    Sub-issue #186 routed ``(sm:designed, art:code)`` to the
    speaking-agent build lane, but the compact-signal handler stays
    in place for any artifact without a ``(sm:designed, *)`` row in
    :data:`SPAWN_MAP` — so an in-flight pre-cutover thinking-agent on
    a non-code task can still finish via the same compaction restart.
    """
    issues = [
        _design_issue(
            420, sm_label="sm:designed", art_labels=("art:research_note",)
        )
    ]
    spawn_dir = _make_live_spawn_dir(tmp_path, 420)
    recorder = Recorder()
    label_rec = LabelRecorder()

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: [],
        post_comment=recorder,
        edit_labels=label_rec,
        live_spawn_dir=lambda number: spawn_dir if number == 420 else None,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.transitioned == 1
    assert (420, "sm:designed", "sm:compacting") in report.transitions
    # Signal file is at <spawn-dir>/compact.signal.
    signal = spawn_dir / sm.COMPACT_SIGNAL_FILENAME
    assert signal.is_file()
    assert signal.read_text().strip() == "compact"
    edit = label_rec.calls[0]
    assert edit["add"] == ["sm:compacting"]
    assert edit["remove"] == ["sm:designed"]
    assert any(
        "from=designed to=compacting" in b for _r, _n, b in recorder.posted
    )


def test_designed_without_live_spawn_stays_for_human_triage(
    state_path: pathlib.Path,
) -> None:
    issues = [
        _design_issue(
            421, sm_label="sm:designed", art_labels=("art:research_note",)
        )
    ]
    recorder = Recorder()
    label_rec = LabelRecorder()
    logged: list[str] = []

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: [],
        post_comment=recorder,
        edit_labels=label_rec,
        live_spawn_dir=lambda _n: None,
        now_iso=_frozen_now,
        log=logged.append,
    )

    assert exit_code == 0
    assert report.transitioned == 0
    assert label_rec.calls == []
    assert recorder.posted == []
    assert any(
        "no live per-issue spawn dir" in m and "#421" in m for m in logged
    )


# ----- _process_compacting -----


def test_compacting_build_started_transitions_to_building(
    state_path: pathlib.Path,
) -> None:
    issues = [_design_issue(430, sm_label="sm:compacting")]
    comments = [_audit_comment("[SM] build-started task=#430")]
    recorder = Recorder()
    label_rec = LabelRecorder()

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: comments,
        post_comment=recorder,
        edit_labels=label_rec,
        has_live_spawn=lambda _n: True,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.transitioned == 1
    assert (430, "sm:compacting", "sm:building") in report.transitions
    edit = label_rec.calls[0]
    assert edit["add"] == ["sm:building"]
    assert edit["remove"] == ["sm:compacting"]
    assert any(
        "from=compacting to=building" in b for _r, _n, b in recorder.posted
    )


def test_compacting_without_build_started_is_no_op(
    state_path: pathlib.Path,
) -> None:
    issues = [_design_issue(431, sm_label="sm:compacting")]
    label_rec = LabelRecorder()
    logged: list[str] = []

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: [],
        post_comment=Recorder(),
        edit_labels=label_rec,
        has_live_spawn=lambda _n: True,
        now_iso=_frozen_now,
        log=logged.append,
    )

    assert exit_code == 0
    assert report.transitioned == 0
    assert label_rec.calls == []
    assert any("awaiting [SM] build-started" in m for m in logged)


def test_compacting_build_started_with_dead_spawn_still_transitions(
    state_path: pathlib.Path,
) -> None:
    """Agent died mid-compaction is a degenerate case. The audit trail
    says it claimed it started; we log a warning but still honor the
    signal so the issue isn't permanently stuck."""
    issues = [_design_issue(432, sm_label="sm:compacting")]
    comments = [_audit_comment("[SM] build-started")]
    label_rec = LabelRecorder()
    logged: list[str] = []

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: comments,
        post_comment=Recorder(),
        edit_labels=label_rec,
        has_live_spawn=lambda _n: False,
        now_iso=_frozen_now,
        log=logged.append,
    )

    assert exit_code == 0
    assert report.transitioned == 1
    assert (432, "sm:compacting", "sm:building") in report.transitions
    assert any(
        "no live spawn dir" in m and "agent may have died" in m for m in logged
    )


def test_compacting_build_started_from_untrusted_author_ignored(
    state_path: pathlib.Path,
) -> None:
    issues = [_design_issue(433, sm_label="sm:compacting")]
    comments = [_audit_comment("[SM] build-started", author="random-drive-by")]
    label_rec = LabelRecorder()

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: comments,
        post_comment=Recorder(),
        edit_labels=label_rec,
        has_live_spawn=lambda _n: True,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.transitioned == 0
    assert label_rec.calls == []


# ----- _process_building -----


def test_building_linked_pr_transitions_to_reviewing(
    state_path: pathlib.Path,
) -> None:
    issues = [_design_issue(440, sm_label="sm:building")]
    recorder = Recorder()
    label_rec = LabelRecorder()

    def find_pr(_repo: str, _n: int) -> dict | None:
        return {
            "number": 999,
            "url": "https://github.com/jcronq/alice/pull/999",
            "state": "OPEN",
        }

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: [],
        post_comment=recorder,
        edit_labels=label_rec,
        find_linked_pr=find_pr,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.transitioned == 1
    assert (440, "sm:building", "sm:reviewing") in report.transitions
    edit = label_rec.calls[0]
    assert edit["add"] == ["sm:reviewing"]
    assert edit["remove"] == ["sm:building"]
    assert any(
        "from=building to=reviewing" in b and "pull/999" in b
        for _r, _n, b in recorder.posted
    )


def test_building_without_linked_pr_is_no_op(
    state_path: pathlib.Path,
) -> None:
    issues = [_design_issue(441, sm_label="sm:building")]
    label_rec = LabelRecorder()
    logged: list[str] = []

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: [],
        post_comment=Recorder(),
        edit_labels=label_rec,
        find_linked_pr=_no_pr,
        now_iso=_frozen_now,
        log=logged.append,
    )

    assert exit_code == 0
    assert report.transitioned == 0
    assert label_rec.calls == []
    assert any("no linked PR yet" in m for m in logged)


def test_building_with_closed_linked_pr_does_not_transition(
    state_path: pathlib.Path,
) -> None:
    """A non-OPEN linked PR (CLOSED / MERGED) at building isn't the
    handoff signal — that lifecycle goes through the reviewing path."""
    issues = [_design_issue(442, sm_label="sm:building")]
    label_rec = LabelRecorder()

    def find_pr(_repo: str, _n: int) -> dict | None:
        return {
            "number": 1000,
            "url": "https://github.com/jcronq/alice/pull/1000",
            "state": "CLOSED",
        }

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: [],
        post_comment=Recorder(),
        edit_labels=label_rec,
        find_linked_pr=find_pr,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.transitioned == 0
    assert label_rec.calls == []


# ---------------------------------------------------------------------------
# Issue #342 — silent build-spawn guard at sm:building
# ---------------------------------------------------------------------------
#
# Mirror of the sm:selected silent-spawn guard from #202. When a speaking-
# spawn-started audit was posted from a trusted author but no linked PR has
# appeared AND no live speaking spawn dir remains, the build worker exited
# without opening a PR. Transition to sm:blocked rather than letting the
# issue sit at sm:building forever (observed on #294/#296/#297/#323 on
# 2026-05-23).


def test_building_silent_speaking_spawn_failure_transitions_to_blocked(
    state_path: pathlib.Path,
) -> None:
    """speaking-spawn-started from a trusted author + no live spawn + no
    PR → transition sm:building → sm:blocked."""
    recorder = Recorder()
    label_rec = LabelRecorder()

    issues = [_design_issue(810, sm_label="sm:building")]
    comments = [
        _audit_comment(
            "[SM] speaking-spawn-started task=#810 artifact=art:code "
            "phase=per_issue_build runtime=claude-agent-sdk:opus "
            "spawn_id=spawn-810-stub ts=2026-05-23T01:00:00+00:00"
        ),
    ]

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=True,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda _r: issues,
        list_comments=lambda _r, _n: comments,
        post_comment=recorder,
        edit_labels=label_rec,
        find_linked_pr=_no_pr,
        has_live_speaking_spawn=lambda _n: False,
        count_running_speaking=lambda: 0,
        spawn_speaking=_no_call,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.transitioned == 1
    assert (810, "sm:building", "sm:blocked") in report.transitions
    edit = label_rec.calls[-1]
    assert edit["add"] == ["sm:blocked"]
    assert edit["remove"] == ["sm:building"]
    bodies = [b for _r, _n, b in recorder.posted]
    assert any(
        "from=building to=blocked" in b
        and "speaking-agent exited without opening a PR" in b
        for b in bodies
    ), bodies


def test_building_live_speaking_spawn_keeps_issue_at_building(
    state_path: pathlib.Path,
) -> None:
    """A speaking spawn dir is still alive → the worker is still in
    flight; don't transition to blocked even if no PR has shown up."""
    label_rec = LabelRecorder()
    issues = [_design_issue(811, sm_label="sm:building")]
    comments = [
        _audit_comment(
            "[SM] speaking-spawn-started task=#811 artifact=art:code "
            "phase=per_issue_build runtime=claude-agent-sdk:opus "
            "spawn_id=spawn-811-stub ts=2026-05-23T01:00:00+00:00"
        ),
    ]

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=True,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda _r: issues,
        list_comments=lambda _r, _n: comments,
        post_comment=Recorder(),
        edit_labels=label_rec,
        find_linked_pr=_no_pr,
        has_live_speaking_spawn=lambda _n: True,
        count_running_speaking=lambda: 1,
        spawn_speaking=_no_call,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.transitioned == 0
    assert label_rec.calls == []


def test_building_no_speaking_spawn_started_stays_idle(
    state_path: pathlib.Path,
) -> None:
    """No prior speaking-spawn-started audit → the build never fired
    in the first place; don't transition to blocked. (This case can
    happen if an issue was manually labeled sm:building.)"""
    label_rec = LabelRecorder()
    issues = [_design_issue(812, sm_label="sm:building")]

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=True,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda _r: issues,
        list_comments=lambda _r, _n: [],
        post_comment=Recorder(),
        edit_labels=label_rec,
        find_linked_pr=_no_pr,
        has_live_speaking_spawn=lambda _n: False,
        count_running_speaking=lambda: 0,
        spawn_speaking=_no_call,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.transitioned == 0
    assert label_rec.calls == []


def test_building_untrusted_speaking_spawn_started_does_not_block(
    state_path: pathlib.Path,
) -> None:
    """A forged speaking-spawn-started from an untrusted author must
    NOT trip the silent-spawn guard — otherwise any drive-by could
    force a building issue into sm:blocked by pasting the audit
    prefix."""
    label_rec = LabelRecorder()
    issues = [_design_issue(813, sm_label="sm:building")]
    comments = [
        _audit_comment(
            "[SM] speaking-spawn-started task=#813 artifact=art:code "
            "phase=per_issue_build runtime=claude-agent-sdk:opus "
            "spawn_id=spawn-813-forged ts=2026-05-23T01:00:00+00:00",
            author="random-drive-by",
        ),
    ]

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=True,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda _r: issues,
        list_comments=lambda _r, _n: comments,
        post_comment=Recorder(),
        edit_labels=label_rec,
        find_linked_pr=_no_pr,
        has_live_speaking_spawn=lambda _n: False,
        count_running_speaking=lambda: 0,
        spawn_speaking=_no_call,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.transitioned == 0
    assert label_rec.calls == []


# ---------------------------------------------------------------------------
# Issue #350 — silent-study-spawn guard at sm:needs_study
# ---------------------------------------------------------------------------
#
# Mirror of the silent-build guard at sm:building (#343/#342). When the
# dispatcher posted [SM] study-hint-written for a trusted author but no
# parsed study-* comment ever arrived AND no live thinking-spawn dir
# remains, the thinking wake exited without producing the audit.
# Transition to sm:blocked rather than letting the issue sit at
# sm:needs_study forever (observed on #350 on 2026-05-24).


def test_needs_study_silent_thinking_spawn_failure_transitions_to_blocked(
    state_path: pathlib.Path,
) -> None:
    """study-hint-written from a trusted author + no live thinking spawn
    + no parsed study-* comment → transition sm:needs_study → sm:blocked."""
    recorder = Recorder()
    label_rec = LabelRecorder()

    issues = [_design_issue(910, sm_label="sm:needs_study")]
    comments = [
        _audit_comment(
            "[SM] study-hint-written task=#910 "
            "path=/home/alice/alice-mind/inner/notes/sm-needs-study-issue910.md "
            "ts=2026-05-24T02:13:00+00:00"
        ),
    ]

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=True,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda _r: issues,
        list_comments=lambda _r, _n: comments,
        post_comment=recorder,
        edit_labels=label_rec,
        find_linked_pr=_no_pr,
        has_live_thinking_spawn=lambda _n: False,
        count_running_thinking=lambda: 0,
        spawn_thinking=_no_call,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.transitioned == 1
    assert (910, "sm:needs_study", "sm:blocked") in report.transitions
    edit = label_rec.calls[-1]
    assert edit["add"] == ["sm:blocked"]
    assert edit["remove"] == ["sm:needs_study"]
    bodies = [b for _r, _n, b in recorder.posted]
    assert any(
        "from=needs_study to=blocked" in b
        and "thinking-agent exited without posting study-*" in b
        for b in bodies
    ), bodies


def test_needs_study_live_thinking_spawn_keeps_issue_at_needs_study(
    state_path: pathlib.Path,
) -> None:
    """A thinking spawn dir is still alive → the wake is in flight;
    don't transition to blocked even if no study-* has appeared."""
    label_rec = LabelRecorder()
    issues = [_design_issue(911, sm_label="sm:needs_study")]
    comments = [
        _audit_comment(
            "[SM] study-hint-written task=#911 "
            "path=/home/alice/alice-mind/inner/notes/sm-needs-study-issue911.md "
            "ts=2026-05-24T02:13:00+00:00"
        ),
    ]

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=True,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda _r: issues,
        list_comments=lambda _r, _n: comments,
        post_comment=Recorder(),
        edit_labels=label_rec,
        find_linked_pr=_no_pr,
        has_live_thinking_spawn=lambda _n: True,
        count_running_thinking=lambda: 1,
        spawn_thinking=_no_call,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.transitioned == 0
    assert label_rec.calls == []


def test_needs_study_no_study_hint_written_stays_idle(
    state_path: pathlib.Path,
) -> None:
    """No prior study-hint-written audit → the wake never fired in the
    first place; don't transition to blocked. (Hint emission is gated
    on ledger / audit-comment dedup, so the next pass will emit it.)"""
    label_rec = LabelRecorder()
    issues = [_design_issue(912, sm_label="sm:needs_study")]

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=True,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda _r: issues,
        list_comments=lambda _r, _n: [],
        post_comment=Recorder(),
        edit_labels=label_rec,
        find_linked_pr=_no_pr,
        has_live_thinking_spawn=lambda _n: False,
        count_running_thinking=lambda: 0,
        spawn_thinking=_no_call,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    # The handler will emit the hint on this pass; that increments
    # report.hinted but does NOT count as a state transition.
    assert report.transitioned == 0
    # No label edits because the hint emission doesn't change labels.
    assert label_rec.calls == []


def test_needs_study_untrusted_study_hint_does_not_block(
    state_path: pathlib.Path,
) -> None:
    """A forged study-hint-written from an untrusted author must NOT
    trip the silent-study guard — otherwise any drive-by could force a
    needs_study issue into sm:blocked by pasting the audit prefix."""
    label_rec = LabelRecorder()
    issues = [_design_issue(913, sm_label="sm:needs_study")]
    comments = [
        _audit_comment(
            "[SM] study-hint-written task=#913 "
            "path=/tmp/forged.md ts=2026-05-24T02:13:00+00:00",
            author="random-drive-by",
        ),
    ]

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=True,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda _r: issues,
        list_comments=lambda _r, _n: comments,
        post_comment=Recorder(),
        edit_labels=label_rec,
        find_linked_pr=_no_pr,
        has_live_thinking_spawn=lambda _n: False,
        count_running_thinking=lambda: 0,
        spawn_thinking=_no_call,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    # Forged hint should not transition; the dispatcher should still
    # write the legitimate hint this pass (so report.hinted may be 1),
    # but no label edit happens.
    assert report.transitioned == 0
    # Hint-emission path may add labels? No — hint emission only posts
    # a comment + writes a file. No edit_labels call.
    assert label_rec.calls == []


# ---------------------------------------------------------------------------
# Test-suite leak into the live inbox (sm-needs-study-issue912/913, Dec 2026)
# ---------------------------------------------------------------------------


def _run_needs_study_default_dirs(issues, state_path):
    return sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=True,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda _r: issues,
        list_comments=lambda _r, _n: [],
        post_comment=Recorder(),
        edit_labels=LabelRecorder(),
        find_linked_pr=_no_pr,
        has_live_thinking_spawn=lambda _n: False,
        count_running_thinking=lambda: 0,
        spawn_thinking=_no_call,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )


def test_default_notes_dir_is_resolved_at_call_time_not_live_mind(
    state_path: pathlib.Path,
) -> None:
    """Omitting ``notes_dir`` must use the (conftest-isolated) constant
    resolved per call — never the live ``/home/alice/alice-mind`` inbox
    baked in at def time."""
    from alice_forge.dispatcher import constants

    exit_code, report = _run_needs_study_default_dirs(
        [_design_issue(912, sm_label="sm:needs_study")], state_path
    )

    assert exit_code == 0
    assert report.hinted == 1
    hint = constants.NEEDS_STUDY_HINT_DIR / "sm-needs-study-issue912.md"
    assert hint.is_file()
    assert not str(hint).startswith(str(constants.LIVE_MIND_ROOT))


@pytest.mark.parametrize("gh_state", ["CLOSED", "MERGED", "closed"])
def test_needs_study_skips_non_open_item(
    state_path: pathlib.Path, gh_state: str
) -> None:
    """A closed / merged item carrying ``sm:needs_study`` must not be
    (re-)emitted as a study hint."""
    from alice_forge.dispatcher import constants

    issue = _design_issue(913, sm_label="sm:needs_study") | {"state": gh_state}
    exit_code, report = _run_needs_study_default_dirs([issue], state_path)

    assert exit_code == 0
    assert report.hinted == 0
    assert not (constants.NEEDS_STUDY_HINT_DIR / "sm-needs-study-issue913.md").exists()


def test_guard_live_mind_write_trips_under_pytest(tmp_path: pathlib.Path) -> None:
    from alice_forge.dispatcher import constants

    with pytest.raises(constants.LiveMindWriteUnderTest):
        constants.guard_live_mind_write(
            pathlib.Path("/home/alice/alice-mind/inner/notes/sm-needs-study-issue912.md")
        )
    # Non-live paths pass.
    constants.guard_live_mind_write(tmp_path / "x.md")


def test_guard_live_mind_write_is_noop_in_production(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from alice_forge.dispatcher import constants

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    constants.guard_live_mind_write(
        pathlib.Path("/home/alice/alice-mind/inner/notes/x.md")
    )


# ----- DispatcherState forward-compat for design_revisions -----


def test_dispatcher_state_carries_design_revisions_field_across_load_save(
    state_path: pathlib.Path,
) -> None:
    """Pre-#164 state files load with empty design_revisions; new field
    persists on save."""
    state_path.write_text(
        json.dumps({"version": sm.STATE_VERSION, "hello_commented": [5, 6]})
    )
    loaded = sm.load_state(state_path)
    assert loaded.hello_commented == [5, 6]
    assert loaded.design_revisions == {}

    loaded.bump_design_revisions(42)
    loaded.bump_design_revisions(42)
    loaded.bump_design_revisions(43)
    sm.save_state(state_path, loaded)
    on_disk = json.loads(state_path.read_text())
    # JSON keys are strings; the in-memory dataclass uses int keys.
    assert on_disk["design_revisions"] == {"42": 2, "43": 1}

    # Reload coerces keys back to int.
    reloaded = sm.load_state(state_path)
    assert reloaded.design_revisions == {42: 2, 43: 1}


def test_dispatcher_state_clear_design_revisions_is_idempotent() -> None:
    state = sm.DispatcherState()
    state.bump_design_revisions(7)
    assert state.design_revision_count(7) == 1
    state.clear_design_revisions(7)
    state.clear_design_revisions(7)  # idempotent — no error on missing key
    assert state.design_revision_count(7) == 0


def test_render_design_ready_audit_shape() -> None:
    out = sm.render_design_ready_audit_comment(
        42, "design-note", timestamp="2026-05-13T12:00:00+00:00"
    )
    assert out == (
        "[SM] design-ready-audit task=#42 note=[[design-note]] "
        "ts=2026-05-13T12:00:00+00:00"
    )


def test_render_design_revisions_capped_shape() -> None:
    out = sm.render_design_revisions_capped_comment(
        42, 4, timestamp="2026-05-13T12:00:00+00:00"
    )
    assert out == (
        "[SM] design-revisions-capped task=#42 count=4 cap=3 "
        "ts=2026-05-13T12:00:00+00:00"
    )


def test_find_live_spawn_dir_for_issue_returns_none_when_absent(
    tmp_path: pathlib.Path,
) -> None:
    spawn_root = tmp_path / "spawns"
    spawn_root.mkdir()
    assert sm.find_live_spawn_dir_for_issue(99, spawn_root) is None


def test_find_live_spawn_dir_for_issue_returns_live_dir(
    tmp_path: pathlib.Path,
) -> None:
    import os

    spawn_root = tmp_path / "spawns"
    spawn_root.mkdir()
    child = spawn_root / "spawn-99-1700000000"
    child.mkdir()
    (child / "pidfile").write_text(str(os.getpid()))
    found = sm.find_live_spawn_dir_for_issue(99, spawn_root)
    assert found == child


def test_find_live_spawn_dir_skips_dead_dirs(
    tmp_path: pathlib.Path,
) -> None:
    spawn_root = tmp_path / "spawns"
    spawn_root.mkdir()
    dead = spawn_root / "spawn-99-1700000000"
    dead.mkdir()
    # PID 1 is init — definitely live, but we won't have permission
    # to signal it. Use an obviously-dead PID instead. Use 999999 which
    # is well past pid_max on a typical default of 32768.
    (dead / "pidfile").write_text("999999")
    assert sm.find_live_spawn_dir_for_issue(99, spawn_root) is None


# ---------------------------------------------------------------------------
# Issue #156 — spawn_thinking_agent (SM v2 per-issue design pipeline)
# ---------------------------------------------------------------------------


def test_thinking_spawn_writes_correctly_formed_spawn_dir(tmp_path) -> None:
    """spawn_thinking_agent produces ``<spawn_dir>/spawn-<N>-<ts>/`` with
    ``prompt.txt`` (design framing), ``pidfile``, ``session_id`` —
    mirrors the worker-pool layout so the reaper / viewer don't need a
    second on-disk shape to read."""
    spawn_dir = tmp_path / "thinking-spawns"
    spawn_dir.mkdir()
    recorder = Recorder()
    popens: list[FakePopen] = []

    def popen(*args, **kwargs):
        p = FakePopen(*args, **kwargs)
        popens.append(p)
        return p

    issue = _make_issue(
        700,
        sm_labels=("sm:selected",),
        art_labels=("art:code",),
        title="design something",
    )
    issue["body"] = "this is the issue body"

    spawn_id = sm.spawn_thinking_agent(
        issue,
        "art:code",
        "jcronq/alice",
        spawn_dir=spawn_dir,
        python_bin="/opt/alice-venv/bin/python",
        post_comment=recorder,
        popen=popen,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert spawn_id is not None
    assert spawn_id.startswith("spawn-700-")
    subdirs = [
        d for d in spawn_dir.iterdir() if d.is_dir() and d.name.startswith("spawn-")
    ]
    assert len(subdirs) == 1
    sub = subdirs[0]
    assert sub.name == spawn_id
    # On-disk artifacts the dispatcher / reaper / viewer rely on.
    assert (sub / "prompt.txt").is_file()
    assert (sub / "pidfile").is_file()
    assert (sub / "session_id").is_file()
    pid_text = (sub / "pidfile").read_text()
    assert pid_text == str(popens[0].pid)

    prompt = (sub / "prompt.txt").read_text()
    # Thinking-agent design framing — distinct from the code-worker
    # prompt (no "Closes #N", no "--no-verify").
    assert "thinking-agent" in prompt.lower()
    assert "design mode" in prompt.lower()
    assert "per_issue_design" in prompt
    assert "Issue: #700" in prompt
    assert "this is the issue body" in prompt
    assert "design-ready" in prompt
    # Not the code-worker trailer.
    assert "Closes #700" not in prompt
    assert "--no-verify" not in prompt


def test_thinking_spawn_invokes_python_shim_with_args(tmp_path) -> None:
    """Popen is called with the venv python + ``-m alice_forge.thinking_shim``
    + spawn-dir + session-id + mode=design, detached via
    ``start_new_session=True``.

    PR-4 of #823 (#827) re-pointed ``THINKING_SHIM_MODULE`` back at
    :mod:`alice_forge.thinking_shim` — the shim now delegates the
    kernel drive to :mod:`alice_thinking.cli.perissue` and then writes
    the SM transition via :mod:`alice_forge.sm.store` directly."""
    spawn_dir = tmp_path / "thinking-spawns"
    spawn_dir.mkdir()
    recorder = Recorder()
    popens: list[FakePopen] = []

    def popen(*args, **kwargs):
        p = FakePopen(*args, **kwargs)
        popens.append(p)
        return p

    issue = _make_issue(701, sm_labels=("sm:selected",), art_labels=("art:code",))

    spawn_id = sm.spawn_thinking_agent(
        issue,
        "art:code",
        "jcronq/alice",
        spawn_dir=spawn_dir,
        python_bin="/opt/alice-venv/bin/python",
        post_comment=recorder,
        popen=popen,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert spawn_id is not None
    assert len(popens) == 1
    cmd = popens[0].args
    assert cmd[0] == "/opt/alice-venv/bin/python"
    assert cmd[1:3] == ["-m", "alice_forge.thinking_shim"]
    # --spawn-dir / --session-id / --mode passed through. The
    # entrypoint contract (sub-issue 3 of #149) consumes these.
    assert "--spawn-dir" in cmd
    assert "--session-id" in cmd
    assert "--mode" in cmd
    mode_idx = cmd.index("--mode")
    assert cmd[mode_idx + 1] == "design"
    sid_idx = cmd.index("--session-id")
    session_id_arg = cmd[sid_idx + 1]
    # session_id_arg matches what was persisted to the spawn dir.
    sub = next(
        d for d in spawn_dir.iterdir() if d.is_dir() and d.name.startswith("spawn-")
    )
    assert (sub / "session_id").read_text() == session_id_arg
    # Detached so the dispatcher exiting doesn't take the agent with it.
    assert popens[0].kwargs.get("start_new_session") is True


def test_thinking_spawn_started_comment_shape(tmp_path) -> None:
    """The audit comment uses the ``[SM] thinking-spawn-started`` prefix
    and carries task / artifact / phase / runtime / spawn_id / ts —
    distinct from the worker-pool ``[SM] spawn-started`` so the comments
    module can disambiguate without a body-shape cascade."""
    spawn_dir = tmp_path / "thinking-spawns"
    spawn_dir.mkdir()
    recorder = Recorder()

    def popen(*args, **kwargs):
        return FakePopen(*args, **kwargs)

    issue = _make_issue(702, sm_labels=("sm:selected",), art_labels=("art:code",))
    spawn_id = sm.spawn_thinking_agent(
        issue,
        "art:code",
        "jcronq/alice",
        spawn_dir=spawn_dir,
        python_bin="/opt/alice-venv/bin/python",
        post_comment=recorder,
        popen=popen,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert spawn_id is not None
    started = [b for _r, n, b in recorder.posted if n == 702]
    assert len(started) == 1
    body = started[0]
    assert body.startswith("[SM] thinking-spawn-started")
    # Distinct from the worker-pool prefix.
    assert not body.startswith("[SM] spawn-started ")
    assert "task=#702" in body
    assert "artifact=art:code" in body
    assert "phase=per_issue_design" in body
    assert "runtime=claude-agent-sdk:opus" in body
    assert f"spawn_id={spawn_id}" in body
    assert f"ts={_frozen_now()}" in body


def test_render_thinking_spawn_started_comment_exact_shape() -> None:
    """Unit test on the renderer so the wire format is locked in."""
    out = sm.render_thinking_spawn_started_comment(
        42, "art:code", "spawn-42-1000", timestamp="2026-05-13T00:00:00+00:00"
    )
    assert out == (
        "[SM] thinking-spawn-started task=#42 artifact=art:code "
        "phase=per_issue_design runtime=claude-agent-sdk:opus "
        "spawn_id=spawn-42-1000 ts=2026-05-13T00:00:00+00:00"
    )


def test_has_live_thinking_spawn_for_issue_matches_live_reaps_dead(tmp_path) -> None:
    """``has_live_thinking_spawn_for_issue`` returns True for a dir with a
    live PID, False for dead, and reaps the dead dir into
    ``.finished/``. Consults only the thinking lane dir."""
    import os as _os

    spawn_dir = tmp_path / "thinking-spawns"
    spawn_dir.mkdir()

    # #100: live (this process).
    live = spawn_dir / "spawn-100-1"
    live.mkdir()
    (live / "pidfile").write_text(str(_os.getpid()))

    # #200: dead (impossible PID).
    dead = spawn_dir / "spawn-200-1"
    dead.mkdir()
    (dead / "pidfile").write_text("99999999")

    assert sm.has_live_thinking_spawn_for_issue(100, spawn_dir) is True
    assert live.exists()  # live dir preserved

    assert sm.has_live_thinking_spawn_for_issue(200, spawn_dir) is False
    # Dead dir got reaped to .finished/.
    assert not dead.exists()
    assert (spawn_dir / ".finished" / "spawn-200-1").exists()

    # No spawn at all for #300 → False, no side effects.
    assert sm.has_live_thinking_spawn_for_issue(300, spawn_dir) is False


def test_has_live_thinking_spawn_does_not_see_worker_pool_spawn(tmp_path) -> None:
    """Issue #156: the thinking lane and worker lane are independent. A
    live worker-pool spawn for #N must NOT make
    ``has_live_thinking_spawn_for_issue(N)`` return True."""
    import os as _os

    worker_dir = tmp_path / "worker-spawns"
    worker_dir.mkdir()
    thinking_dir = tmp_path / "thinking-spawns"
    thinking_dir.mkdir()

    live_worker = worker_dir / "spawn-500-1"
    live_worker.mkdir()
    (live_worker / "pidfile").write_text(str(_os.getpid()))

    assert sm.has_live_spawn_for_issue(500, worker_dir) is True
    assert sm.has_live_thinking_spawn_for_issue(500, thinking_dir) is False


def test_count_running_thinking_spawns_independent_pool(tmp_path) -> None:
    """count_running_thinking_spawns reflects only the thinking-lane dir;
    used by the future ``_process_selected`` wiring to gate against
    :data:`MAX_CONCURRENT_THINKING_SPAWNS` without conflating the
    worker-pool count."""
    import os as _os

    thinking_dir = tmp_path / "thinking-spawns"
    thinking_dir.mkdir()
    worker_dir = tmp_path / "worker-spawns"
    worker_dir.mkdir()

    # Two live thinking-agent spawns.
    for n, ts in ((101, "1"), (102, "1")):
        d = thinking_dir / f"spawn-{n}-{ts}"
        d.mkdir()
        (d / "pidfile").write_text(str(_os.getpid()))
    # Worker spawn doesn't count toward the thinking total.
    wd = worker_dir / "spawn-200-1"
    wd.mkdir()
    (wd / "pidfile").write_text(str(_os.getpid()))

    assert sm.count_running_thinking_spawns(thinking_dir) == 2
    assert sm.count_running_spawns(worker_dir) == 1


def test_thinking_spawn_concurrency_cap_constant_and_env_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``MAX_CONCURRENT_THINKING_SPAWNS`` defaults to 2 and is overridden
    by ``ALICE_MAX_CONCURRENT_THINKING_SPAWNS``. The cap is enforced by
    the caller (``_process_selected`` after sub-issue 7 wires it up) —
    this test locks in the constant's contract so the wiring has a
    stable value to gate against."""
    import importlib

    assert sm.MAX_CONCURRENT_THINKING_SPAWNS == 2

    monkeypatch.setenv("ALICE_MAX_CONCURRENT_THINKING_SPAWNS", "5")
    reloaded = importlib.reload(sm)
    try:
        assert reloaded.MAX_CONCURRENT_THINKING_SPAWNS == 5
    finally:
        # Restore the module-level constant for the rest of the suite.
        monkeypatch.delenv("ALICE_MAX_CONCURRENT_THINKING_SPAWNS", raising=False)
        importlib.reload(sm)


def test_thinking_spawn_dir_is_separate_from_worker_default() -> None:
    """The default thinking-lane spawn dir is distinct from
    :data:`SPAWN_DIR` so the two pools don't share on-disk state."""
    assert sm.SM_THINKING_SPAWN_DIR != sm.SPAWN_DIR
    assert sm.SM_THINKING_SPAWN_DIR == pathlib.Path(
        "/state/worker/sm-thinking-spawns"
    )


def test_thinking_spawn_started_prefix_distinct_from_worker_prefix() -> None:
    """The audit prefixes are distinct so the comments dedup module
    (centralized in alice_forge.comments per sub-issue 5) can disambiguate."""
    assert sm.THINKING_SPAWN_STARTED_PREFIX == "[SM] thinking-spawn-started"
    assert sm.SPAWN_STARTED_PREFIX == "[SM] spawn-started"
    assert sm.THINKING_SPAWN_STARTED_PREFIX != sm.SPAWN_STARTED_PREFIX
    # And neither is a prefix of the other (prevents accidental match
    # against the wrong cascade branch).
    assert not sm.THINKING_SPAWN_STARTED_PREFIX.startswith(sm.SPAWN_STARTED_PREFIX)
    assert not sm.SPAWN_STARTED_PREFIX.startswith(sm.THINKING_SPAWN_STARTED_PREFIX)


def test_thinking_spawn_aborts_on_failed_comment_post(tmp_path) -> None:
    """If the audit-comment POST fails (auth / rate limit / transport),
    the spawn is aborted: no Popen, exception re-raised. Mirrors the
    worker-pool semantics — without the dedup marker the next pass
    would re-spawn."""
    spawn_dir = tmp_path / "thinking-spawns"
    spawn_dir.mkdir()

    def failing_post(_r, _n, _b):
        raise sm.GHCommandError(returncode=1, stderr="rate limit", args=[])

    popens: list[FakePopen] = []

    def popen(*args, **kwargs):
        p = FakePopen(*args, **kwargs)
        popens.append(p)
        return p

    issue = _make_issue(703, sm_labels=("sm:selected",), art_labels=("art:code",))

    with pytest.raises(sm.GHCommandError):
        sm.spawn_thinking_agent(
            issue,
            "art:code",
            "jcronq/alice",
            spawn_dir=spawn_dir,
            python_bin="/opt/alice-venv/bin/python",
            post_comment=failing_post,
            popen=popen,
            now_iso=_frozen_now,
            log=lambda _m: None,
        )

    assert popens == []
    # Spawn dir exists but pidfile does NOT — reaper will sweep it up on
    # the next pass (treated as a dead spawn).
    sub = next(
        d for d in spawn_dir.iterdir() if d.is_dir() and d.name.startswith("spawn-")
    )
    assert (sub / "prompt.txt").is_file()
    assert not (sub / "pidfile").exists()


def test_thinking_spawn_non_integer_issue_number_returns_none(tmp_path) -> None:
    """Defensive: a malformed payload (issue number is None / str) must
    not crash; spawn_thinking_agent returns None and posts nothing."""
    spawn_dir = tmp_path / "thinking-spawns"
    spawn_dir.mkdir()
    recorder = Recorder()
    popens: list[FakePopen] = []

    def popen(*args, **kwargs):
        p = FakePopen(*args, **kwargs)
        popens.append(p)
        return p

    issue = {
        "number": "not-an-int",
        "title": "broken",
        "labels": [{"name": "sm:selected"}, {"name": "art:code"}],
        "author": {"login": "jcronq"},
    }
    result = sm.spawn_thinking_agent(
        issue,
        "art:code",
        "jcronq/alice",
        spawn_dir=spawn_dir,
        python_bin="/opt/alice-venv/bin/python",
        post_comment=recorder,
        popen=popen,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )
    assert result is None
    assert recorder.posted == []
    assert popens == []


def test_resolve_python_bin_prefers_venv_then_falls_back(tmp_path) -> None:
    """resolve_python_bin returns the venv interpreter when present,
    else falls back to ``python3`` (PATH-resolved). Mirrors
    :func:`resolve_claude_bin`."""
    fake_venv = tmp_path / "venv-python"
    fake_venv.write_text("#!/bin/sh\nexit 0\n")
    fake_venv.chmod(0o755)
    assert (
        sm.resolve_python_bin(preferred=str(fake_venv), fallback="python3")
        == str(fake_venv)
    )
    missing = tmp_path / "does-not-exist"
    assert (
        sm.resolve_python_bin(preferred=str(missing), fallback="python3") == "python3"
    )


def test_thinking_shim_module_is_importable_and_has_main() -> None:
    """The shim is a real Python module with a ``main`` entrypoint —
    the dispatcher path can be exercised without end-to-end-booting
    the kernel. PR-4 of #823 (#827) promoted this from placeholder to
    the real per-issue entrypoint; the full behaviour contract lives
    in ``tests/test_thinking_shim.py``."""
    import importlib

    shim = importlib.import_module("alice_forge.thinking_shim")
    assert hasattr(shim, "main")


def test_thinking_shim_main_exits_nonzero_when_prompt_missing(tmp_path) -> None:
    """A spawn dir without ``prompt.txt`` is malformed → the shim exits
    non-zero so the reaper sees a clean failure. The pre-flight check
    runs before the kernel is touched so the whole test stays
    pure-Python."""
    from alice_forge import thinking_shim

    spawn_dir = tmp_path / "spawn-dir"
    spawn_dir.mkdir()
    rc = thinking_shim.main(
        [
            "--spawn-dir",
            str(spawn_dir),
            "--session-id",
            "11111111-2222-3333-4444-555555555555",
        ]
    )
    assert rc == 1


# ---------------------------------------------------------------------------
# Issue #184 — spawn_speaking_agent (SM v2 per-issue build phase)
# ---------------------------------------------------------------------------


def test_speaking_spawn_writes_correctly_formed_spawn_dir(tmp_path) -> None:
    """spawn_speaking_agent produces ``<spawn_dir>/spawn-<N>-<ts>/`` with
    ``prompt.txt`` (build framing), ``pidfile``, ``session_id`` —
    mirrors the worker / thinking lane layout so the reaper / viewer
    don't need a third on-disk shape to read."""
    spawn_dir = tmp_path / "speaking-spawns"
    spawn_dir.mkdir()
    recorder = Recorder()
    popens: list[FakePopen] = []

    def popen(*args, **kwargs):
        p = FakePopen(*args, **kwargs)
        popens.append(p)
        return p

    issue = _make_issue(
        800,
        sm_labels=("sm:designed",),
        art_labels=("art:code",),
        title="build something",
    )
    issue["body"] = "this is the issue body"

    spawn_id = sm.spawn_speaking_agent(
        issue,
        "art:code",
        "jcronq/alice",
        design_note_path="/home/alice/alice-mind/cortex-memory/designs/d.md",
        spawn_dir=spawn_dir,
        python_bin="/opt/alice-venv/bin/python",
        post_comment=recorder,
        popen=popen,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert spawn_id is not None
    assert spawn_id.startswith("spawn-800-")
    subdirs = [
        d for d in spawn_dir.iterdir() if d.is_dir() and d.name.startswith("spawn-")
    ]
    assert len(subdirs) == 1
    sub = subdirs[0]
    assert sub.name == spawn_id
    # On-disk artifacts the dispatcher / reaper / viewer rely on.
    assert (sub / "prompt.txt").is_file()
    assert (sub / "pidfile").is_file()
    assert (sub / "session_id").is_file()
    pid_text = (sub / "pidfile").read_text()
    assert pid_text == str(popens[0].pid)

    prompt = (sub / "prompt.txt").read_text()
    # Speaking-agent build framing — distinct from the thinking-agent
    # design prompt and the v1 code-worker prompt.
    assert "speaking-agent" in prompt.lower()
    assert "build mode" in prompt.lower()
    assert "per_issue_build" in prompt
    assert "Issue: #800" in prompt
    assert "this is the issue body" in prompt
    # Design note pointer baked into the prompt + frontmatter.
    assert "/home/alice/alice-mind/cortex-memory/designs/d.md" in prompt
    # The shim resolves phase from frontmatter; lock the shape in.
    assert prompt.startswith("---\n")
    assert "phase: per_issue_build" in prompt
    # Build phase, not design — no design-ready trailer.
    assert "design-ready" not in prompt
    # The build-complete audit-comment prefix is referenced in the
    # instruction trailer so the operator can see the shape inline.
    assert "[SM] build-complete" in prompt


def test_speaking_spawn_invokes_python_shim_with_args(tmp_path) -> None:
    """Popen is called with the venv python + ``-m alice_speaking.cli.perissue``
    + spawn-dir + session-id + mode=build, detached via
    ``start_new_session=True``."""
    spawn_dir = tmp_path / "speaking-spawns"
    spawn_dir.mkdir()
    recorder = Recorder()
    popens: list[FakePopen] = []

    def popen(*args, **kwargs):
        p = FakePopen(*args, **kwargs)
        popens.append(p)
        return p

    issue = _make_issue(801, sm_labels=("sm:designed",), art_labels=("art:code",))

    spawn_id = sm.spawn_speaking_agent(
        issue,
        "art:code",
        "jcronq/alice",
        spawn_dir=spawn_dir,
        python_bin="/opt/alice-venv/bin/python",
        post_comment=recorder,
        popen=popen,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert spawn_id is not None
    assert len(popens) == 1
    cmd = popens[0].args
    assert cmd[0] == "/opt/alice-venv/bin/python"
    assert cmd[1:3] == ["-m", "alice_speaking.cli.perissue"]
    # --spawn-dir / --session-id / --mode passed through.
    assert "--spawn-dir" in cmd
    assert "--session-id" in cmd
    assert "--mode" in cmd
    mode_idx = cmd.index("--mode")
    assert cmd[mode_idx + 1] == "build"
    sid_idx = cmd.index("--session-id")
    session_id_arg = cmd[sid_idx + 1]
    sub = next(
        d for d in spawn_dir.iterdir() if d.is_dir() and d.name.startswith("spawn-")
    )
    assert (sub / "session_id").read_text() == session_id_arg
    # Detached so the dispatcher exiting doesn't take the agent with it.
    assert popens[0].kwargs.get("start_new_session") is True


def test_speaking_spawn_started_comment_shape(tmp_path) -> None:
    """The audit comment uses the ``[SM] speaking-spawn-started`` prefix
    and carries task / artifact / phase / runtime / spawn_id / ts —
    distinct from worker and thinking prefixes so the comments module
    can disambiguate without a body-shape cascade."""
    spawn_dir = tmp_path / "speaking-spawns"
    spawn_dir.mkdir()
    recorder = Recorder()

    def popen(*args, **kwargs):
        return FakePopen(*args, **kwargs)

    issue = _make_issue(802, sm_labels=("sm:designed",), art_labels=("art:code",))
    spawn_id = sm.spawn_speaking_agent(
        issue,
        "art:code",
        "jcronq/alice",
        spawn_dir=spawn_dir,
        python_bin="/opt/alice-venv/bin/python",
        post_comment=recorder,
        popen=popen,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert spawn_id is not None
    started = [b for _r, n, b in recorder.posted if n == 802]
    assert len(started) == 1
    body = started[0]
    assert body.startswith("[SM] speaking-spawn-started")
    # Distinct from the worker-pool and thinking-lane prefixes.
    assert not body.startswith("[SM] spawn-started ")
    assert not body.startswith("[SM] thinking-spawn-started")
    assert "task=#802" in body
    assert "artifact=art:code" in body
    assert "phase=per_issue_build" in body
    assert "runtime=claude-agent-sdk:opus" in body
    assert f"spawn_id={spawn_id}" in body
    assert f"ts={_frozen_now()}" in body


def test_render_speaking_spawn_started_comment_exact_shape() -> None:
    """Unit test on the renderer so the wire format is locked in."""
    out = sm.render_speaking_spawn_started_comment(
        42, "art:code", "spawn-42-1000", timestamp="2026-05-13T00:00:00+00:00"
    )
    assert out == (
        "[SM] speaking-spawn-started task=#42 artifact=art:code "
        "phase=per_issue_build runtime=claude-agent-sdk:opus "
        "spawn_id=spawn-42-1000 ts=2026-05-13T00:00:00+00:00"
    )


def test_has_live_speaking_spawn_for_issue_matches_live_reaps_dead(tmp_path) -> None:
    """``has_live_speaking_spawn_for_issue`` returns True for a dir with a
    live PID, False for dead, and reaps the dead dir into
    ``.finished/``. Consults only the speaking lane dir."""
    import os as _os

    spawn_dir = tmp_path / "speaking-spawns"
    spawn_dir.mkdir()

    # #100: live (this process).
    live = spawn_dir / "spawn-100-1"
    live.mkdir()
    (live / "pidfile").write_text(str(_os.getpid()))

    # #200: dead (impossible PID).
    dead = spawn_dir / "spawn-200-1"
    dead.mkdir()
    (dead / "pidfile").write_text("99999999")

    assert sm.has_live_speaking_spawn_for_issue(100, spawn_dir) is True
    assert live.exists()  # live dir preserved

    assert sm.has_live_speaking_spawn_for_issue(200, spawn_dir) is False
    # Dead dir got reaped to .finished/.
    assert not dead.exists()
    assert (spawn_dir / ".finished" / "spawn-200-1").exists()

    # No spawn at all for #300 → False, no side effects.
    assert sm.has_live_speaking_spawn_for_issue(300, spawn_dir) is False


def test_has_live_speaking_spawn_does_not_see_other_pools(tmp_path) -> None:
    """The speaking, thinking, and worker lanes are independent. A live
    spawn in another pool for #N must NOT make
    ``has_live_speaking_spawn_for_issue(N)`` return True."""
    import os as _os

    worker_dir = tmp_path / "worker-spawns"
    worker_dir.mkdir()
    thinking_dir = tmp_path / "thinking-spawns"
    thinking_dir.mkdir()
    speaking_dir = tmp_path / "speaking-spawns"
    speaking_dir.mkdir()

    live_worker = worker_dir / "spawn-500-1"
    live_worker.mkdir()
    (live_worker / "pidfile").write_text(str(_os.getpid()))
    live_thinking = thinking_dir / "spawn-500-1"
    live_thinking.mkdir()
    (live_thinking / "pidfile").write_text(str(_os.getpid()))

    assert sm.has_live_spawn_for_issue(500, worker_dir) is True
    assert sm.has_live_thinking_spawn_for_issue(500, thinking_dir) is True
    assert sm.has_live_speaking_spawn_for_issue(500, speaking_dir) is False


def test_count_running_speaking_spawns_independent_pool(tmp_path) -> None:
    """count_running_speaking_spawns reflects only the speaking-lane dir;
    used by the future ``_process_designed`` wiring to gate against
    :data:`MAX_CONCURRENT_SPEAKING_SPAWNS` without conflating other
    pools' counts."""
    import os as _os

    speaking_dir = tmp_path / "speaking-spawns"
    speaking_dir.mkdir()
    thinking_dir = tmp_path / "thinking-spawns"
    thinking_dir.mkdir()
    worker_dir = tmp_path / "worker-spawns"
    worker_dir.mkdir()

    # Two live speaking-agent spawns.
    for n, ts in ((101, "1"), (102, "1")):
        d = speaking_dir / f"spawn-{n}-{ts}"
        d.mkdir()
        (d / "pidfile").write_text(str(_os.getpid()))
    # Other-pool spawns don't count toward the speaking total.
    td = thinking_dir / "spawn-200-1"
    td.mkdir()
    (td / "pidfile").write_text(str(_os.getpid()))
    wd = worker_dir / "spawn-300-1"
    wd.mkdir()
    (wd / "pidfile").write_text(str(_os.getpid()))

    assert sm.count_running_speaking_spawns(speaking_dir) == 2
    assert sm.count_running_thinking_spawns(thinking_dir) == 1
    assert sm.count_running_spawns(worker_dir) == 1


def test_speaking_spawn_concurrency_cap_blocks_at_N_live_spawns(tmp_path) -> None:
    """When the speaking lane is full (count == MAX_CONCURRENT_SPEAKING_SPAWNS),
    the caller should not fire another spawn. This issue ships the
    machinery; the gate logic itself lives in the future
    ``_process_designed`` wiring. The test locks in the contract: the
    counter returns the expected value the caller will gate against."""
    import os as _os

    speaking_dir = tmp_path / "speaking-spawns"
    speaking_dir.mkdir()

    cap = sm.MAX_CONCURRENT_SPEAKING_SPAWNS
    assert cap == 2

    for i in range(cap):
        d = speaking_dir / f"spawn-{700 + i}-1"
        d.mkdir()
        (d / "pidfile").write_text(str(_os.getpid()))

    assert sm.count_running_speaking_spawns(speaking_dir) == cap
    # The caller's gate: ``count_running_speaking_spawns() >= cap`` →
    # don't spawn. This is the contract.
    assert sm.count_running_speaking_spawns(speaking_dir) >= cap


def test_speaking_spawn_concurrency_cap_constant_and_env_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``MAX_CONCURRENT_SPEAKING_SPAWNS`` defaults to 2 and is overridden
    by ``ALICE_MAX_CONCURRENT_SPEAKING_SPAWNS``. The cap is enforced by
    the caller — this test locks in the constant's contract."""
    import importlib

    assert sm.MAX_CONCURRENT_SPEAKING_SPAWNS == 2

    monkeypatch.setenv("ALICE_MAX_CONCURRENT_SPEAKING_SPAWNS", "5")
    reloaded = importlib.reload(sm)
    try:
        assert reloaded.MAX_CONCURRENT_SPEAKING_SPAWNS == 5
    finally:
        # Restore the module-level constant for the rest of the suite.
        monkeypatch.delenv("ALICE_MAX_CONCURRENT_SPEAKING_SPAWNS", raising=False)
        importlib.reload(sm)


def test_speaking_spawn_dir_is_separate_from_other_default_dirs() -> None:
    """The default speaking-lane spawn dir is distinct from
    :data:`SPAWN_DIR` and :data:`SM_THINKING_SPAWN_DIR` so the three
    pools don't share on-disk state."""
    assert sm.SM_SPEAKING_SPAWN_DIR != sm.SPAWN_DIR
    assert sm.SM_SPEAKING_SPAWN_DIR != sm.SM_THINKING_SPAWN_DIR
    assert sm.SM_SPEAKING_SPAWN_DIR == pathlib.Path(
        "/state/worker/sm-speaking-spawns"
    )


def test_speaking_spawn_started_prefix_distinct_from_other_prefixes() -> None:
    """The audit prefixes are distinct so the comments dedup module
    can disambiguate. None is a prefix of another."""
    assert sm.SPEAKING_SPAWN_STARTED_PREFIX == "[SM] speaking-spawn-started"
    assert sm.SPEAKING_SPAWN_STARTED_PREFIX != sm.SPAWN_STARTED_PREFIX
    assert sm.SPEAKING_SPAWN_STARTED_PREFIX != sm.THINKING_SPAWN_STARTED_PREFIX
    # Prevent accidental match against the wrong cascade branch.
    assert not sm.SPEAKING_SPAWN_STARTED_PREFIX.startswith(sm.SPAWN_STARTED_PREFIX)
    assert not sm.SPAWN_STARTED_PREFIX.startswith(sm.SPEAKING_SPAWN_STARTED_PREFIX)
    assert not sm.SPEAKING_SPAWN_STARTED_PREFIX.startswith(
        sm.THINKING_SPAWN_STARTED_PREFIX
    )
    assert not sm.THINKING_SPAWN_STARTED_PREFIX.startswith(
        sm.SPEAKING_SPAWN_STARTED_PREFIX
    )


def test_speaking_spawn_aborts_on_failed_comment_post(tmp_path) -> None:
    """If the audit-comment POST fails (auth / rate limit / transport),
    the spawn is aborted: no Popen, exception re-raised. Mirrors the
    thinking-lane semantics — without the dedup marker the next pass
    would re-spawn."""
    spawn_dir = tmp_path / "speaking-spawns"
    spawn_dir.mkdir()

    def failing_post(_r, _n, _b):
        raise sm.GHCommandError(returncode=1, stderr="rate limit", args=[])

    popens: list[FakePopen] = []

    def popen(*args, **kwargs):
        p = FakePopen(*args, **kwargs)
        popens.append(p)
        return p

    issue = _make_issue(803, sm_labels=("sm:designed",), art_labels=("art:code",))

    with pytest.raises(sm.GHCommandError):
        sm.spawn_speaking_agent(
            issue,
            "art:code",
            "jcronq/alice",
            spawn_dir=spawn_dir,
            python_bin="/opt/alice-venv/bin/python",
            post_comment=failing_post,
            popen=popen,
            now_iso=_frozen_now,
            log=lambda _m: None,
        )

    assert popens == []
    # Spawn dir exists but pidfile does NOT — reaper sweeps it next pass.
    sub = next(
        d for d in spawn_dir.iterdir() if d.is_dir() and d.name.startswith("spawn-")
    )
    assert (sub / "prompt.txt").is_file()
    assert not (sub / "pidfile").exists()


def test_speaking_spawn_non_integer_issue_number_returns_none(tmp_path) -> None:
    """Defensive: a malformed payload (issue number is None / str) must
    not crash; spawn_speaking_agent returns None and posts nothing."""
    spawn_dir = tmp_path / "speaking-spawns"
    spawn_dir.mkdir()
    recorder = Recorder()
    popens: list[FakePopen] = []

    def popen(*args, **kwargs):
        p = FakePopen(*args, **kwargs)
        popens.append(p)
        return p

    issue = {
        "number": "not-an-int",
        "title": "broken",
        "labels": [{"name": "sm:designed"}, {"name": "art:code"}],
        "author": {"login": "jcronq"},
    }
    result = sm.spawn_speaking_agent(
        issue,
        "art:code",
        "jcronq/alice",
        spawn_dir=spawn_dir,
        python_bin="/opt/alice-venv/bin/python",
        post_comment=recorder,
        popen=popen,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )
    assert result is None
    assert recorder.posted == []
    assert popens == []


def test_speaking_shim_module_is_importable_and_exits_cleanly() -> None:
    """The placeholder shim is a real Python module — the dispatcher
    path can be exercised without the speaking runtime. A future
    sub-issue replaces this with the real PhaseRunner.PER_ISSUE_BUILD
    dispatch + Task-tool sub-agent invocation."""
    import importlib

    shim = importlib.import_module("alice_forge.speaking_shim")
    assert hasattr(shim, "main")


def test_speaking_shim_main_exits_zero_with_valid_args(tmp_path) -> None:
    """Calling speaking_shim.main with a valid --spawn-dir / --session-id
    / --mode returns 0 (placeholder behavior)."""
    from alice_forge import speaking_shim

    spawn_dir = tmp_path / "spawn-dir"
    spawn_dir.mkdir()
    (spawn_dir / "prompt.txt").write_text("placeholder prompt")
    rc = speaking_shim.main(
        [
            "--spawn-dir",
            str(spawn_dir),
            "--session-id",
            "11111111-2222-3333-4444-555555555555",
            "--mode",
            "build",
        ]
    )
    assert rc == 0


def test_speaking_shim_main_exits_nonzero_when_prompt_missing(tmp_path) -> None:
    """A spawn dir without ``prompt.txt`` is malformed → the shim exits
    non-zero so the reaper sees a clean failure."""
    from alice_forge import speaking_shim

    spawn_dir = tmp_path / "spawn-dir"
    spawn_dir.mkdir()
    rc = speaking_shim.main(
        [
            "--spawn-dir",
            str(spawn_dir),
            "--session-id",
            "11111111-2222-3333-4444-555555555555",
        ]
    )
    assert rc == 1


# ---------------------------------------------------------------------------
# Issue #173 — auto-rebase on CONFLICTING PRs at sm:reviewing
# ---------------------------------------------------------------------------


def _rebase_fixtures():
    """Bundle the common rebase test setup."""
    recorder = Recorder()
    label_rec = LabelRecorder()
    close_rec = CloseRecorder()

    def find_pr(_repo: str, n: int) -> dict | None:
        return {
            "number": 500 + n,
            "url": f"https://github.com/jcronq/alice/pull/{500 + n}",
            "state": "OPEN",
        }

    def merge_status(_repo: str, _pr: int) -> dict:
        return {
            "merged": False,
            "merge_commit_oid": None,
            "pr_url": None,
            "head_ref_name": None,
        }

    return recorder, label_rec, close_rec, find_pr, merge_status


def test_reviewing_pr_mergeable_clean_does_not_rebase(
    state_path: pathlib.Path,
) -> None:
    """MERGEABLE + open PR → existing path (no rebase, no spawn).

    The dispatcher only acts on CONFLICTING; MERGEABLE means the
    worker's self-merge is expected to land, and dispatcher should
    keep its hands off.
    """
    recorder, label_rec, close_rec, find_pr, merge_status = _rebase_fixtures()
    issues = [_make_issue(170, sm_labels=("sm:reviewing",))]

    mergeable_calls: list[tuple[str, int]] = []

    def pr_mergeable(repo: str, pr_number: int) -> dict:
        mergeable_calls.append((repo, pr_number))
        return {
            "mergeable": "MERGEABLE",
            "head_ref_name": "feat/work-170",
            "head_ref_oid": "abc123",
        }

    def attempt_rebase(_branch: str) -> dict:
        raise AssertionError("rebase must not fire on MERGEABLE")

    def spawn_rebase(*_args, **_kw) -> str | None:
        raise AssertionError("spawn must not fire on MERGEABLE")

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda _r: issues,
        post_comment=recorder,
        edit_labels=label_rec,
        close_issue=close_rec,
        find_linked_pr=find_pr,
        pr_merge_status=merge_status,
        master_ci_status=_no_call,
        pr_mergeable=pr_mergeable,
        attempt_rebase=attempt_rebase,
        spawn_rebase=spawn_rebase,
        has_live_spawn=lambda _n: False,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert mergeable_calls == [("jcronq/alice", 670)]
    assert recorder.posted == []
    assert label_rec.calls == []
    assert close_rec.closed == []
    assert report.rebase_pushed == 0
    assert report.rebase_spawned == 0
    assert report.rebase_escalated == 0


def test_reviewing_pr_unknown_mergeable_waits(
    state_path: pathlib.Path,
) -> None:
    """UNKNOWN mergeable → no action (GH still computing); retry next cycle."""
    recorder, label_rec, _, find_pr, merge_status = _rebase_fixtures()
    issues = [_make_issue(171, sm_labels=("sm:reviewing",))]
    logged: list[str] = []

    def pr_mergeable(_repo: str, _pr: int) -> dict:
        return {
            "mergeable": "UNKNOWN",
            "head_ref_name": "feat/work-171",
            "head_ref_oid": "deadbeef",
        }

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda _r: issues,
        post_comment=recorder,
        edit_labels=label_rec,
        close_issue=CloseRecorder(),
        find_linked_pr=find_pr,
        pr_merge_status=merge_status,
        master_ci_status=_no_call,
        pr_mergeable=pr_mergeable,
        attempt_rebase=lambda _b: (_ for _ in ()).throw(
            AssertionError("rebase must not fire on UNKNOWN")
        ),
        spawn_rebase=lambda *_a, **_k: (_ for _ in ()).throw(
            AssertionError("spawn must not fire on UNKNOWN")
        ),
        has_live_spawn=lambda _n: False,
        now_iso=_frozen_now,
        log=logged.append,
    )

    assert exit_code == 0
    assert recorder.posted == []
    assert report.rebase_pushed == 0
    assert report.rebase_spawned == 0
    assert report.rebase_escalated == 0
    # The skip-log line should mention UNKNOWN so the operator can grep.
    assert any("mergeable='UNKNOWN'" in m for m in logged)


def test_reviewing_pr_conflicting_tier1_rebase_pushes(
    state_path: pathlib.Path,
) -> None:
    """CONFLICTING + successful rebase → push happens, no spawn, audit
    comment posted.

    Mirrors the issue spec: ``Stub gh-pr-view to return CONFLICTING +
    a successful subprocess rebase → assert push happens, no spawn
    fires.``
    """
    recorder, label_rec, close_rec, find_pr, merge_status = _rebase_fixtures()
    issues = [_make_issue(172, sm_labels=("sm:reviewing",))]
    rebase_calls: list[str] = []

    def pr_mergeable(_repo: str, _pr: int) -> dict:
        return {
            "mergeable": "CONFLICTING",
            "head_ref_name": "feat/work-172",
            "head_ref_oid": "feedface",
        }

    def attempt_rebase(branch: str) -> dict:
        rebase_calls.append(branch)
        return {
            "ok": True,
            "reason": "rebased onto origin/master and force-pushed",
        }

    def spawn_rebase(*_args, **_kw) -> str | None:
        raise AssertionError("spawn must not fire when Tier 1 succeeds")

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda _r: issues,
        post_comment=recorder,
        edit_labels=label_rec,
        close_issue=close_rec,
        find_linked_pr=find_pr,
        pr_merge_status=merge_status,
        master_ci_status=_no_call,
        pr_mergeable=pr_mergeable,
        attempt_rebase=attempt_rebase,
        spawn_rebase=spawn_rebase,
        has_live_spawn=lambda _n: False,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    # Rebase ran exactly once on the PR's branch.
    assert rebase_calls == ["feat/work-172"]
    # An audit comment was posted.
    bodies = [body for _r, _n, body in recorder.posted]
    assert len(bodies) == 1
    assert bodies[0].startswith(sm.REBASE_PUSHED_PREFIX)
    assert "branch=feat/work-172" in bodies[0]
    # No label/close churn — the issue stays at sm:reviewing for the
    # next cycle to pick up after CI re-runs.
    assert label_rec.calls == []
    assert close_rec.closed == []
    assert report.rebase_pushed == 1
    assert report.rebase_spawned == 0
    assert report.rebase_escalated == 0
    assert (
        172,
        "tier1-pushed",
        "rebased onto origin/master and force-pushed",
    ) in report.rebase_records
    # State ledger: not marked attempted (Tier 1 path doesn't dedup).
    state_data = json.loads(state_path.read_text())
    assert 172 not in state_data["rebase_attempted"]


def test_reviewing_pr_conflicting_tier2_spawns_on_rebase_failure(
    state_path: pathlib.Path,
) -> None:
    """CONFLICTING + rebase fails → spawn fires + ``[SM] rebase-needed``
    audit comment posted + state marks attempted.

    Mirrors the issue spec: ``Stub gh-pr-view to return CONFLICTING +
    rebase fails → assert spawn fires with the rebase-prompt config and
    the audit comment is posted.``
    """
    recorder, label_rec, close_rec, find_pr, merge_status = _rebase_fixtures()
    issues = [_make_issue(173, sm_labels=("sm:reviewing",))]
    spawn_calls: list[tuple[int, str, str, str]] = []

    def pr_mergeable(_repo: str, _pr: int) -> dict:
        return {
            "mergeable": "CONFLICTING",
            "head_ref_name": "feat/work-173",
            "head_ref_oid": "facefeed",
        }

    def attempt_rebase(_branch: str) -> dict:
        return {
            "ok": False,
            "reason": "auto-rebase failed at src/alice_forge/dispatcher.py",
        }

    def spawn_rebase(
        issue: dict, repo: str, branch: str, reason: str
    ) -> str | None:
        spawn_calls.append((issue["number"], repo, branch, reason))
        return "spawn-173-1700000000"

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda _r: issues,
        post_comment=recorder,
        edit_labels=label_rec,
        close_issue=close_rec,
        find_linked_pr=find_pr,
        pr_merge_status=merge_status,
        master_ci_status=_no_call,
        pr_mergeable=pr_mergeable,
        attempt_rebase=attempt_rebase,
        spawn_rebase=spawn_rebase,
        has_live_spawn=lambda _n: False,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    # Spawn fired exactly once with the rebase context.
    assert spawn_calls == [
        (
            173,
            "jcronq/alice",
            "feat/work-173",
            "auto-rebase failed at src/alice_forge/dispatcher.py",
        )
    ]
    # ``[SM] rebase-needed`` audit comment was posted.
    bodies = [body for _r, _n, body in recorder.posted]
    assert len(bodies) == 1
    assert bodies[0].startswith(sm.REBASE_NEEDED_PREFIX)
    assert "branch=feat/work-173" in bodies[0]
    assert 'reason="auto-rebase failed at src/alice_forge/dispatcher.py"' in bodies[0]
    # Label/close untouched — the rebase spawn handles the next move.
    assert label_rec.calls == []
    assert close_rec.closed == []
    # Counters.
    assert report.rebase_pushed == 0
    assert report.rebase_spawned == 1
    assert report.rebase_escalated == 0
    # Persisted dedup signal so a follow-up cycle can detect Tier 3.
    state_data = json.loads(state_path.read_text())
    assert 173 in state_data["rebase_attempted"]


def test_reviewing_pr_conflicting_tier2_waits_when_spawn_alive(
    state_path: pathlib.Path,
) -> None:
    """CONFLICTING + Tier 2 spawn still alive → no Tier 3, no re-spawn.

    Belt-and-suspenders: the dispatcher should leave a live rebase
    worker alone rather than re-fire either path on every cadence.
    """
    recorder, label_rec, _, find_pr, merge_status = _rebase_fixtures()
    issues = [_make_issue(174, sm_labels=("sm:reviewing",))]

    def pr_mergeable(_repo: str, _pr: int) -> dict:
        return {
            "mergeable": "CONFLICTING",
            "head_ref_name": "feat/work-174",
            "head_ref_oid": "cafefeed",
        }

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda _r: issues,
        post_comment=recorder,
        edit_labels=label_rec,
        close_issue=CloseRecorder(),
        find_linked_pr=find_pr,
        pr_merge_status=merge_status,
        master_ci_status=_no_call,
        pr_mergeable=pr_mergeable,
        attempt_rebase=lambda _b: (_ for _ in ()).throw(
            AssertionError("rebase must not fire while spawn is alive")
        ),
        spawn_rebase=lambda *_a, **_k: (_ for _ in ()).throw(
            AssertionError("spawn must not re-fire while one is alive")
        ),
        has_live_spawn=lambda _n: True,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert recorder.posted == []
    assert label_rec.calls == []
    assert report.rebase_pushed == 0
    assert report.rebase_spawned == 0
    assert report.rebase_escalated == 0


def test_reviewing_pr_conflicting_tier3_escalates_when_spawn_dead(
    state_path: pathlib.Path,
) -> None:
    """CONFLICTING + prior Tier 2 marked + no live spawn → Tier 3
    escalation comment posted + state marks escalated.

    Mirrors the issue spec: ``Stub gh-pr-view to return CONFLICTING +
    spawn dies → assert escalation surface is filed.``
    """
    # Pre-seed the state file with a prior rebase_attempted entry.
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "version": sm.STATE_VERSION,
                "hello_commented": [],
                "verify_failed_posted": [],
                "needs_study_hinted": [],
                "design_revisions": {},
                "rebase_attempted": [175],
                "rebase_escalated_posted": [],
            }
        )
    )

    recorder, label_rec, _, find_pr, merge_status = _rebase_fixtures()
    issues = [_make_issue(175, sm_labels=("sm:reviewing",))]

    def pr_mergeable(_repo: str, _pr: int) -> dict:
        return {
            "mergeable": "CONFLICTING",
            "head_ref_name": "feat/work-175",
            "head_ref_oid": "1234beef",
        }

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda _r: issues,
        post_comment=recorder,
        edit_labels=label_rec,
        close_issue=CloseRecorder(),
        find_linked_pr=find_pr,
        pr_merge_status=merge_status,
        master_ci_status=_no_call,
        pr_mergeable=pr_mergeable,
        attempt_rebase=lambda _b: (_ for _ in ()).throw(
            AssertionError("Tier 1 must not fire after Tier 2 already ran")
        ),
        spawn_rebase=lambda *_a, **_k: (_ for _ in ()).throw(
            AssertionError("Tier 2 must not re-fire when escalating")
        ),
        has_live_spawn=lambda _n: False,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    bodies = [body for _r, _n, body in recorder.posted]
    assert len(bodies) == 1
    assert bodies[0].startswith(sm.REBASE_ESCALATED_PREFIX)
    assert "branch=feat/work-175" in bodies[0]
    assert "spawned rebase worker dead" in bodies[0]
    assert label_rec.calls == []
    assert report.rebase_pushed == 0
    assert report.rebase_spawned == 0
    assert report.rebase_escalated == 1
    state_data = json.loads(state_path.read_text())
    assert 175 in state_data["rebase_escalated_posted"]


def test_reviewing_pr_conflicting_tier3_dedup_on_second_pass(
    state_path: pathlib.Path,
) -> None:
    """Once escalated, the dispatcher stays silent on subsequent cadences.

    Without this dedup the comment would re-post every minute while
    Jason is still triaging.
    """
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "version": sm.STATE_VERSION,
                "hello_commented": [],
                "verify_failed_posted": [],
                "needs_study_hinted": [],
                "design_revisions": {},
                "rebase_attempted": [176],
                "rebase_escalated_posted": [176],
            }
        )
    )

    recorder, label_rec, _, find_pr, merge_status = _rebase_fixtures()
    issues = [_make_issue(176, sm_labels=("sm:reviewing",))]

    def pr_mergeable(_repo: str, _pr: int) -> dict:
        return {
            "mergeable": "CONFLICTING",
            "head_ref_name": "feat/work-176",
            "head_ref_oid": "babecafe",
        }

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda _r: issues,
        post_comment=recorder,
        edit_labels=label_rec,
        close_issue=CloseRecorder(),
        find_linked_pr=find_pr,
        pr_merge_status=merge_status,
        master_ci_status=_no_call,
        pr_mergeable=pr_mergeable,
        attempt_rebase=lambda _b: (_ for _ in ()).throw(
            AssertionError("Tier 1 must not fire once escalated")
        ),
        spawn_rebase=lambda *_a, **_k: (_ for _ in ()).throw(
            AssertionError("Tier 2 must not re-fire once escalated")
        ),
        has_live_spawn=lambda _n: False,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert recorder.posted == []
    assert report.rebase_escalated == 0


def test_reviewing_pr_conflicting_missing_branch_stays(
    state_path: pathlib.Path,
) -> None:
    """CONFLICTING but ``head_ref_name`` missing → stay, log skip.

    Defensive: without a branch we can't drive any tier. Surfacing
    is reserved for the live escalation flow.
    """
    recorder, label_rec, _, find_pr, merge_status = _rebase_fixtures()
    issues = [_make_issue(177, sm_labels=("sm:reviewing",))]
    logged: list[str] = []

    def pr_mergeable(_repo: str, _pr: int) -> dict:
        return {
            "mergeable": "CONFLICTING",
            "head_ref_name": None,
            "head_ref_oid": None,
        }

    exit_code, _ = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda _r: issues,
        post_comment=recorder,
        edit_labels=label_rec,
        close_issue=CloseRecorder(),
        find_linked_pr=find_pr,
        pr_merge_status=merge_status,
        master_ci_status=_no_call,
        pr_mergeable=pr_mergeable,
        attempt_rebase=lambda _b: (_ for _ in ()).throw(
            AssertionError("must not rebase without a branch name")
        ),
        spawn_rebase=lambda *_a, **_k: (_ for _ in ()).throw(
            AssertionError("must not spawn without a branch name")
        ),
        has_live_spawn=lambda _n: False,
        now_iso=_frozen_now,
        log=logged.append,
    )

    assert exit_code == 0
    assert recorder.posted == []
    assert any("no head_ref_name" in m for m in logged)


def test_attempt_auto_rebase_happy_path_runs_expected_git_sequence(
    tmp_path: pathlib.Path,
) -> None:
    """Tier 1 helper drives the exact git sequence on a clean tree."""
    repo_path = tmp_path / "repo"
    repo_path.mkdir()
    calls: list[list[str]] = []

    def fake_git(args: list[str], _cwd: pathlib.Path) -> subprocess.CompletedProcess:
        calls.append(args)
        return subprocess.CompletedProcess(args=args, returncode=0, stdout="", stderr="")

    result = sm._attempt_auto_rebase(
        branch="feat/auto",
        repo_path=repo_path,
        run_git=fake_git,
        log=lambda _m: None,
        issue_number=99,
    )

    assert result["ok"] is True
    assert calls[0][0] == "status"
    assert calls[1][0:2] == ["fetch", "origin"]
    assert calls[2][0:3] == ["checkout", "-B", "feat/auto"]
    assert calls[3] == ["rebase", "origin/master"]
    assert calls[4][0:2] == ["push", "--force-with-lease"]
    assert ["checkout", "master"] in calls


def test_attempt_auto_rebase_aborts_on_conflict(
    tmp_path: pathlib.Path,
) -> None:
    """Rebase conflicts → abort the rebase, return ok=False, restore master."""
    repo_path = tmp_path / "repo"
    repo_path.mkdir()
    calls: list[list[str]] = []
    rebase_stderr = (
        "Auto-merging dispatcher.py\n"
        "CONFLICT (content): Merge conflict in src/alice_forge/dispatcher.py\n"
    )

    def fake_git(args: list[str], _cwd: pathlib.Path) -> subprocess.CompletedProcess:
        calls.append(args)
        if args[0] == "rebase" and "--abort" not in args:
            return subprocess.CompletedProcess(
                args=args, returncode=1, stdout="", stderr=rebase_stderr
            )
        return subprocess.CompletedProcess(args=args, returncode=0, stdout="", stderr="")

    result = sm._attempt_auto_rebase(
        branch="feat/auto",
        repo_path=repo_path,
        run_git=fake_git,
        log=lambda _m: None,
        issue_number=99,
    )

    assert result["ok"] is False
    assert "src/alice_forge/dispatcher.py" in result["reason"]
    assert ["rebase", "--abort"] in calls
    assert ["checkout", "master"] in calls


def test_attempt_auto_rebase_refuses_dirty_tree(
    tmp_path: pathlib.Path,
) -> None:
    """A dirty worker tree blocks the rebase — we never clobber edits."""
    repo_path = tmp_path / "repo"
    repo_path.mkdir()

    def fake_git(args: list[str], _cwd: pathlib.Path) -> subprocess.CompletedProcess:
        if args == ["status", "--porcelain"]:
            return subprocess.CompletedProcess(
                args=args, returncode=0, stdout=" M file.txt\n", stderr=""
            )
        raise AssertionError(f"unexpected git call on dirty tree: {args}")

    result = sm._attempt_auto_rebase(
        branch="feat/auto",
        repo_path=repo_path,
        run_git=fake_git,
        log=lambda _m: None,
    )

    assert result["ok"] is False
    assert "dirty" in result["reason"]


def test_attempt_auto_rebase_missing_repo_path(tmp_path: pathlib.Path) -> None:
    """A missing repo path returns ok=False without invoking git."""

    def boom_git(*_a, **_k) -> subprocess.CompletedProcess:
        raise AssertionError("git must not be called when repo path missing")

    result = sm._attempt_auto_rebase(
        branch="feat/auto",
        repo_path=tmp_path / "does-not-exist",
        run_git=boom_git,
        log=lambda _m: None,
    )

    assert result["ok"] is False
    assert "missing" in result["reason"]


def test_extract_rebase_conflict_file_parses_standard_output() -> None:
    """The conflict-file extractor pulls the path out of the git stderr."""
    stderr = (
        "Auto-merging foo.py\n"
        "CONFLICT (content): Merge conflict in foo.py\n"
        "error: Failed to merge in the changes.\n"
    )
    assert sm._extract_rebase_conflict_file("", stderr) == "foo.py"


def test_render_rebase_pushed_audit_comment_shape() -> None:
    body = sm.render_rebase_pushed_audit_comment(
        123, "feat/work-123", timestamp="2026-05-13T10:00:00+00:00"
    )
    assert body == (
        "[SM] rebase-pushed task=#123 branch=feat/work-123 "
        "ts=2026-05-13T10:00:00+00:00"
    )


def test_render_rebase_needed_audit_comment_shape() -> None:
    body = sm.render_rebase_needed_audit_comment(
        123,
        "feat/work-123",
        "auto-rebase failed at dispatcher.py",
        timestamp="2026-05-13T10:00:00+00:00",
    )
    assert body == (
        '[SM] rebase-needed task=#123 branch=feat/work-123 '
        'reason="auto-rebase failed at dispatcher.py" '
        "ts=2026-05-13T10:00:00+00:00"
    )


def test_render_rebase_escalation_comment_shape() -> None:
    body = sm.render_rebase_escalation_comment(
        123,
        "feat/work-123",
        "spawned rebase worker dead but PR still CONFLICTING",
        timestamp="2026-05-13T10:00:00+00:00",
    )
    assert body == (
        '[SM] rebase-escalated task=#123 branch=feat/work-123 '
        'reason="spawned rebase worker dead but PR still CONFLICTING" '
        "ts=2026-05-13T10:00:00+00:00"
    )


def test_state_round_trips_rebase_fields(state_path: pathlib.Path) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state = sm.DispatcherState()
    state.mark_rebase_attempted(10)
    state.mark_rebase_attempted(11)
    state.mark_rebase_escalated(11)
    sm.save_state(state_path, state)

    loaded = sm.load_state(state_path)
    assert loaded.rebase_attempted == [10, 11]
    assert loaded.rebase_escalated_posted == [11]
    assert loaded.has_rebase_attempted(10) is True
    assert loaded.has_rebase_escalated(11) is True
    assert loaded.has_rebase_escalated(10) is False


def test_state_clear_rebase_attempted_is_idempotent() -> None:
    state = sm.DispatcherState()
    state.mark_rebase_attempted(42)
    assert state.has_rebase_attempted(42) is True
    state.clear_rebase_attempted(42)
    assert state.has_rebase_attempted(42) is False
    state.clear_rebase_attempted(42)


# ---------------------------------------------------------------------------
# Issue #174 — open-done research_note close path
# ---------------------------------------------------------------------------


def _audit_comment(body: str, author: str = "jcronq") -> dict:
    """Build a fake ``gh issue view --json comments`` payload entry."""
    return {"body": body, "author": {"login": author}}


def test_open_done_research_note_with_exit_transition_closes_issue(
    state_path: pathlib.Path,
) -> None:
    """art:research_note at sm:done + OPEN + exit-transition comment →
    ``gh issue close`` fires, audit comment posted, ledger cleared.
    """
    recorder = Recorder()
    close_rec = CloseRecorder()
    open_done = [
        _make_issue(
            136,
            sm_labels=("sm:done",),
            art_labels=("art:research_note",),
        )
    ]
    comments = [
        _audit_comment(
            "[SM] transition from=selected to=done "
            'reason="research note at cortex-memory/research/note.md"'
        ),
        _audit_comment(
            "[SM] exit-transition=both findings=[[note]] spawned=#150 #151"
        ),
    ]

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda _r: [],
        list_stale_closed=lambda _r: [],
        list_open_done=lambda _r: open_done,
        list_comments=lambda _r, _n: comments,
        post_comment=recorder,
        close_issue=close_rec,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    # Close fires.
    assert close_rec.closed == [("jcronq/alice", 136)]
    # Audit comment recording the close was posted.
    bodies = [b for _r, _n, b in recorder.posted]
    assert any(
        "[SM] transition from=done to=done" in b
        and "art:research_note + exit-transition recorded" in b
        for b in bodies
    )
    # No exit-transition-required nag was posted (the exit was already on the issue).
    assert not any(
        b.startswith(sm.EXIT_TRANSITION_REQUIRED_PREFIX) for b in bodies
    )
    assert report.research_closed == 1
    assert report.exit_required_posted == 0


def test_open_done_research_note_with_spawn_code_value_closes(
    state_path: pathlib.Path,
) -> None:
    """``exit-transition=spawn-code findings=[[...]]`` is accepted just
    like ``both`` — only the presence + value validity matters for the
    close gate. The spawned-issue tracking is the worker's problem."""
    recorder = Recorder()
    close_rec = CloseRecorder()
    open_done = [
        _make_issue(
            148, sm_labels=("sm:done",), art_labels=("art:research_note",)
        )
    ]
    comments = [
        _audit_comment("[SM] exit-transition=spawn-code findings=[[my-note]]")
    ]

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda _r: [],
        list_stale_closed=lambda _r: [],
        list_open_done=lambda _r: open_done,
        list_comments=lambda _r, _n: comments,
        post_comment=recorder,
        close_issue=close_rec,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert close_rec.closed == [("jcronq/alice", 148)]
    assert report.research_closed == 1


def test_open_done_research_note_with_disseminate_value_closes(
    state_path: pathlib.Path,
) -> None:
    """``exit-transition=disseminate`` (no findings, no spawned) also closes."""
    recorder = Recorder()
    close_rec = CloseRecorder()
    open_done = [
        _make_issue(
            170, sm_labels=("sm:done",), art_labels=("art:research_note",)
        )
    ]
    comments = [_audit_comment("[SM] exit-transition=disseminate")]

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda _r: [],
        list_stale_closed=lambda _r: [],
        list_open_done=lambda _r: open_done,
        list_comments=lambda _r, _n: comments,
        post_comment=recorder,
        close_issue=close_rec,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert close_rec.closed == [("jcronq/alice", 170)]
    assert report.research_closed == 1


def test_open_done_research_note_closes_on_worker_transition_audit_comment(
    state_path: pathlib.Path,
) -> None:
    """Issue #195 regression.

    The research-writer worker is instructed (per the
    ``(sm:selected, art:research_note)`` dispatch row in
    :data:`alice_forge.dispatcher.SPAWN_ARTIFACT_HANDLERS`) to post a
    ``[SM] transition from=selected to=done reason="research note at
    <path>"`` audit comment when it finishes. Pre-#195 the dispatcher's
    close-path only accepted the never-emitted
    ``[SM] exit-transition=<value>`` form, so the gate never fired and
    every research-note completion required ``gh issue close`` by hand.
    The fix recognizes the worker's own transition audit comment as a
    valid close-signal. This test pins that behaviour: the worker
    comment alone, from a trusted author, closes the issue.
    """
    recorder = Recorder()
    close_rec = CloseRecorder()
    open_done = [
        _make_issue(
            105,
            sm_labels=("sm:done",),
            art_labels=("art:research_note",),
        )
    ]
    comments = [
        _audit_comment(
            "[SM] transition from=selected to=done "
            'reason="research note at cortex-memory/research/note.md"'
        )
    ]

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda _r: [],
        list_stale_closed=lambda _r: [],
        list_open_done=lambda _r: open_done,
        list_comments=lambda _r, _n: comments,
        post_comment=recorder,
        close_issue=close_rec,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    # Close fires on the worker's transition audit comment.
    assert close_rec.closed == [("jcronq/alice", 105)]
    # Audit comment records *which* signal opened the gate so the
    # trail explains the close.
    bodies = [b for _r, _n, b in recorder.posted]
    assert any(
        "[SM] transition from=done to=done" in b
        and "art:research_note + worker self-transition to=done" in b
        for b in bodies
    )
    # No exit-transition-required nag — the gate was already satisfied.
    assert not any(
        b.startswith(sm.EXIT_TRANSITION_REQUIRED_PREFIX) for b in bodies
    )
    assert report.research_closed == 1
    assert report.exit_required_posted == 0


def test_open_done_research_note_worker_transition_must_be_trusted(
    state_path: pathlib.Path,
) -> None:
    """Issue #195 safety check.

    The worker self-transition audit comment only counts as a
    close-signal when posted by a trusted author. A drive-by comment
    with the same body shape from an untrusted author must NOT close
    the issue; the dispatcher should fall back to posting the
    exit-transition-required reminder.
    """
    recorder = Recorder()
    close_rec = CloseRecorder()
    open_done = [
        _make_issue(
            201,
            sm_labels=("sm:done",),
            art_labels=("art:research_note",),
        )
    ]
    comments = [
        _audit_comment(
            "[SM] transition from=selected to=done "
            'reason="research note at cortex-memory/research/note.md"',
            author="drive-by",
        )
    ]

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda _r: [],
        list_stale_closed=lambda _r: [],
        list_open_done=lambda _r: open_done,
        list_comments=lambda _r, _n: comments,
        post_comment=recorder,
        close_issue=close_rec,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert close_rec.closed == []  # NOT closed — author untrusted
    # Reminder posted instead.
    assert report.exit_required_posted == 1
    assert report.research_closed == 0


def test_open_done_research_note_explicit_exit_transition_wins(
    state_path: pathlib.Path,
) -> None:
    """When both close-signals are present the explicit
    ``[SM] exit-transition=<value>`` shape wins over the worker
    transition audit comment, because it carries the
    disseminate/spawn-code/both metadata. The audit-comment reason
    string reflects the winning signal.
    """
    recorder = Recorder()
    close_rec = CloseRecorder()
    open_done = [
        _make_issue(
            202,
            sm_labels=("sm:done",),
            art_labels=("art:research_note",),
        )
    ]
    comments = [
        _audit_comment(
            "[SM] transition from=selected to=done "
            'reason="research note at cortex-memory/research/note.md"'
        ),
        _audit_comment("[SM] exit-transition=both findings=[[note]]"),
    ]

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda _r: [],
        list_stale_closed=lambda _r: [],
        list_open_done=lambda _r: open_done,
        list_comments=lambda _r, _n: comments,
        post_comment=recorder,
        close_issue=close_rec,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert close_rec.closed == [("jcronq/alice", 202)]
    bodies = [b for _r, _n, b in recorder.posted]
    # Explicit verb wins — reason carries "exit-transition recorded".
    assert any(
        "art:research_note + exit-transition recorded" in b for b in bodies
    )
    assert not any(
        "worker self-transition" in b for b in bodies
    )
    assert report.research_closed == 1


def test_open_done_research_note_without_exit_transition_posts_reminder(
    state_path: pathlib.Path,
) -> None:
    """art:research_note at sm:done + OPEN, no close-signal at all →
    dispatcher posts ``[SM] exit-transition-required`` reminder once
    and does NOT close the issue.

    Issue #195: the previous fixture seeded a ``[SM] transition
    from=selected to=done`` worker audit comment, which is now itself
    a recognized close-signal (see :func:`_research_close_signal`). To
    keep the "no signal → reminder" branch covered we drop that comment
    and assert against an empty stream instead.
    """
    recorder = Recorder()
    close_rec = CloseRecorder()
    open_done = [
        _make_issue(
            149, sm_labels=("sm:done",), art_labels=("art:research_note",)
        )
    ]
    comments: list[dict] = []  # no close-signal of any kind

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda _r: [],
        list_stale_closed=lambda _r: [],
        list_open_done=lambda _r: open_done,
        list_comments=lambda _r, _n: comments,
        post_comment=recorder,
        close_issue=close_rec,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    # Did NOT close.
    assert close_rec.closed == []
    # Reminder posted exactly once.
    reminders = [
        b for _r, _n, b in recorder.posted
        if b.startswith(sm.EXIT_TRANSITION_REQUIRED_PREFIX)
    ]
    assert len(reminders) == 1
    assert "task=#149" in reminders[0]
    assert 'expected=one-of="disseminate|spawn-code|both"' in reminders[0]
    assert report.research_closed == 0
    assert report.exit_required_posted == 1
    # Ledger flipped.
    data = json.loads(state_path.read_text())
    assert data["exit_required_posted"] == [149]


def test_open_done_reminder_is_deduped_across_runs(
    state_path: pathlib.Path,
) -> None:
    """Second cadence with the same OPEN + sm:done + no exit-transition
    state must not re-post the reminder — the state ledger guards
    against per-cycle spam."""
    recorder = Recorder()
    close_rec = CloseRecorder()
    open_done = [
        _make_issue(
            149, sm_labels=("sm:done",), art_labels=("art:research_note",)
        )
    ]

    # First pass: posts the reminder.
    sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda _r: [],
        list_stale_closed=lambda _r: [],
        list_open_done=lambda _r: open_done,
        list_comments=lambda _r, _n: [],
        post_comment=recorder,
        close_issue=close_rec,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )
    assert sum(
        1
        for _r, _n, b in recorder.posted
        if b.startswith(sm.EXIT_TRANSITION_REQUIRED_PREFIX)
    ) == 1

    # Second pass: same state, no new reminder.
    sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda _r: [],
        list_stale_closed=lambda _r: [],
        list_open_done=lambda _r: open_done,
        list_comments=lambda _r, _n: [],
        post_comment=recorder,
        close_issue=close_rec,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )
    # Still exactly one reminder across both passes.
    assert sum(
        1
        for _r, _n, b in recorder.posted
        if b.startswith(sm.EXIT_TRANSITION_REQUIRED_PREFIX)
    ) == 1
    assert close_rec.closed == []


def test_open_done_reminder_adopts_existing_on_issue_after_state_reset(
    state_path: pathlib.Path,
) -> None:
    """Defense-in-depth: if the local ledger is empty but the reminder
    is already on the issue (state-file reset / re-deploy), the
    dispatcher must adopt the on-issue evidence rather than re-spam."""
    recorder = Recorder()
    close_rec = CloseRecorder()
    open_done = [
        _make_issue(
            149, sm_labels=("sm:done",), art_labels=("art:research_note",)
        )
    ]
    comments = [
        _audit_comment(
            "[SM] exit-transition-required task=#149 "
            'expected=one-of="disseminate|spawn-code|both" '
            "ts=2026-05-12T10:00:00+00:00"
        )
    ]

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda _r: [],
        list_stale_closed=lambda _r: [],
        list_open_done=lambda _r: open_done,
        list_comments=lambda _r, _n: comments,
        post_comment=recorder,
        close_issue=close_rec,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    # No new reminder posted.
    new_reminders = [
        b
        for _r, _n, b in recorder.posted
        if b.startswith(sm.EXIT_TRANSITION_REQUIRED_PREFIX)
    ]
    assert new_reminders == []
    # No close (still no exit-transition).
    assert close_rec.closed == []
    # Ledger adopted the on-issue evidence so future passes still dedup.
    data = json.loads(state_path.read_text())
    assert data["exit_required_posted"] == [149]
    assert report.exit_required_posted == 0


def test_open_done_reminder_rejects_untrusted_existing_evidence(
    state_path: pathlib.Path,
) -> None:
    """A drive-by reminder from an untrusted author must NOT count for
    dedup — the dispatcher should still post its own reminder under
    a trusted identity."""
    recorder = Recorder()
    close_rec = CloseRecorder()
    open_done = [
        _make_issue(
            149, sm_labels=("sm:done",), art_labels=("art:research_note",)
        )
    ]
    comments = [
        _audit_comment(
            "[SM] exit-transition-required task=#149", author="drive-by"
        )
    ]

    sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda _r: [],
        list_stale_closed=lambda _r: [],
        list_open_done=lambda _r: open_done,
        list_comments=lambda _r, _n: comments,
        post_comment=recorder,
        close_issue=close_rec,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )
    new_reminders = [
        b
        for _r, _n, b in recorder.posted
        if b.startswith(sm.EXIT_TRANSITION_REQUIRED_PREFIX)
    ]
    assert len(new_reminders) == 1


def test_open_done_research_note_rejects_untrusted_exit_transition(
    state_path: pathlib.Path,
) -> None:
    """A drive-by ``[SM] exit-transition`` comment must NOT close the
    issue — the close gate trusts only TRUSTED_AUTHORS."""
    recorder = Recorder()
    close_rec = CloseRecorder()
    open_done = [
        _make_issue(
            136, sm_labels=("sm:done",), art_labels=("art:research_note",)
        )
    ]
    comments = [
        _audit_comment(
            "[SM] exit-transition=both findings=[[note]]", author="drive-by"
        )
    ]

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda _r: [],
        list_stale_closed=lambda _r: [],
        list_open_done=lambda _r: open_done,
        list_comments=lambda _r, _n: comments,
        post_comment=recorder,
        close_issue=close_rec,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert close_rec.closed == []  # NOT closed
    # Reminder is posted instead (the drive-by didn't count as a gate-satisfier).
    assert report.exit_required_posted == 1
    assert report.research_closed == 0


def test_open_done_non_research_artifact_is_skipped_for_safety(
    state_path: pathlib.Path,
) -> None:
    """``art:code`` at OPEN + sm:done is an aberration — the canonical
    sm:reviewing → sm:done path should have closed it. Don't auto-close
    without the PR-merged + CI-green pedigree; log and leave for a
    human."""
    recorder = Recorder()
    close_rec = CloseRecorder()
    open_done = [
        _make_issue(200, sm_labels=("sm:done",), art_labels=("art:code",))
    ]
    comments = [
        _audit_comment("[SM] exit-transition=both findings=[[some-note]]")
    ]

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda _r: [],
        list_stale_closed=lambda _r: [],
        list_open_done=lambda _r: open_done,
        list_comments=lambda _r, _n: comments,
        post_comment=recorder,
        close_issue=close_rec,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    # Did NOT close — close path is gated on the PR-merged pedigree for art:code.
    assert close_rec.closed == []
    # No exit-required reminder either — the art:research_note gate
    # doesn't apply.
    assert all(
        not b.startswith(sm.EXIT_TRANSITION_REQUIRED_PREFIX)
        for _r, _n, b in recorder.posted
    )
    assert report.research_closed == 0
    assert report.exit_required_posted == 0


def test_open_done_sweep_does_not_interfere_with_art_code_reviewing_path(
    state_path: pathlib.Path,
) -> None:
    """Regression: the canonical art:code path (sm:reviewing + merged
    PR + green CI) still closes the issue. The new open-done sweep is
    additive, not a replacement, and the art:code transitions don't
    accidentally route through the research-note gate.
    """
    recorder = Recorder()
    label_rec = LabelRecorder()
    close_rec = CloseRecorder()
    issues = [
        _make_issue(
            91,
            sm_labels=("sm:reviewing",),
            art_labels=("art:code",),
        )
    ]

    def find_pr(_repo: str, _n: int) -> dict | None:
        return {
            "number": 90,
            "url": "https://github.com/jcronq/alice/pull/90",
            "state": "MERGED",
        }

    def merge_status(_repo: str, _pr: int) -> dict:
        return {
            "merged": True,
            "merge_commit_oid": "cafebabe",
            "pr_url": "https://github.com/jcronq/alice/pull/90",
            "head_ref_name": "feat/x",
        }

    def ci(_repo: str, _sha: str) -> dict:
        return {"conclusion": "success", "run_url": "https://x"}

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda _r: issues,
        list_stale_closed=lambda _r: [],
        list_open_done=lambda _r: [],  # empty — the issue is at sm:reviewing
        post_comment=recorder,
        edit_labels=label_rec,
        close_issue=close_rec,
        find_linked_pr=find_pr,
        pr_merge_status=merge_status,
        master_ci_status=ci,
        enable_verify=False,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    # Canonical close path fired.
    assert close_rec.closed == [("jcronq/alice", 91)]
    assert (91, "sm:reviewing", "sm:done") in report.transitions
    assert report.transitioned == 1
    # Research-note sweep counters untouched.
    assert report.research_closed == 0
    assert report.exit_required_posted == 0


def test_open_done_closed_sweep_still_works(
    state_path: pathlib.Path,
) -> None:
    """Regression: the #94 closed-stale sweep continues to route a
    closed issue without an exit-transition comment to its terminal
    label. The open-done sweep is a separate pass and must not
    short-circuit the existing logic."""
    recorder = Recorder()
    label_rec = LabelRecorder()
    close_rec = CloseRecorder()
    # Closed issue at sm:selected with no linked PR → routes to sm:rejected.
    stale = [_make_issue(120, sm_labels=("sm:selected",))]

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda _r: [],
        list_stale_closed=lambda _r: stale,
        list_open_done=lambda _r: [],
        find_linked_pr=lambda _r, _n: None,
        post_comment=recorder,
        edit_labels=label_rec,
        close_issue=close_rec,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.swept == 1
    assert (120, "sm:selected", "sm:rejected") in report.transitions
    # Closed-stale sweep never re-closes.
    assert close_rec.closed == []


# ---------------------------------------------------------------------------
# Issue #176 — dependency-aware queue
# ---------------------------------------------------------------------------


def _make_issue_with_body(
    number: int,
    body: str,
    *,
    author: str = "jcronq",
    sm_labels: tuple[str, ...] = ("sm:selected",),
    art_labels: tuple[str, ...] = ("art:config_change",),
) -> dict:
    # Default art:config_change so the v1 worker spawn lane fires for
    # this fixture's tests (sub-issue #186 routes ``(sm:selected,
    # art:code)`` through the thinking-agent lane instead, which uses
    # different machinery). Tests that need the thinking-agent path
    # pass ``art_labels=("art:code",)`` explicitly.
    issue = _make_issue(
        number, author=author, sm_labels=sm_labels, art_labels=art_labels
    )
    issue["body"] = body
    return issue


def _dep_get_issue(state_by_n: dict[int, tuple[str, str | None]]):
    """Build a fake ``get_issue(number) -> payload`` from a state map.

    ``state_by_n`` maps issue number → ``(gh_state, sm_label_or_None)``.
    A number missing from the map → returns None (404).
    """

    def get_issue(n: int) -> dict | None:
        if n not in state_by_n:
            return None
        gh_state, sm_label = state_by_n[n]
        labels = []
        if sm_label is not None:
            labels.append({"name": sm_label})
        return {"number": n, "state": gh_state, "labels": labels}

    return get_issue


def test_deps_all_resolved_spawns(state_path, tmp_path) -> None:
    """Issue body with ``Depends on #N`` where #N is closed sm:done → spawn fires."""
    spawn_dir = tmp_path / "spawns"
    spawn_dir.mkdir()
    recorder = Recorder()
    popens: list[FakePopen] = []

    def popen(*args, **kwargs):
        p = FakePopen(*args, **kwargs)
        popens.append(p)
        return p

    def spawn(issue, art_label, repo):
        return sm.spawn_agent(
            issue,
            art_label,
            repo,
            spawn_dir=spawn_dir,
            popen=popen,
            post_comment=recorder,
            now_iso=_frozen_now,
            log=lambda _m: None,
        )

    issues = [_make_issue_with_body(600, "Depends on #500")]
    get_issue = _dep_get_issue({500: ("CLOSED", "sm:done")})

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        list_issues=lambda _r: issues,
        list_stale_closed=lambda _r: [],
        post_comment=recorder,
        edit_labels=LabelRecorder(),
        close_issue=CloseRecorder(),
        find_linked_pr=_no_pr,
        pr_merge_status=_no_call,
        master_ci_status=_no_call,
        count_running=lambda: 0,
        spawn=spawn,
        get_issue=get_issue,
        proactive_reap=lambda: (0, 0),
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.spawned == 1
    assert report.spawn_skipped_blocked_deps == 0
    assert len(popens) == 1


def test_deps_open_dep_skips_spawn_no_label_change(state_path, tmp_path) -> None:
    """``Depends on #N`` where #N still open sm:selected → no spawn, no label change."""
    spawn_dir = tmp_path / "spawns"
    spawn_dir.mkdir()
    recorder = Recorder()
    label_rec = LabelRecorder()
    popens: list[FakePopen] = []
    logged: list[str] = []

    def popen(*args, **kwargs):
        p = FakePopen(*args, **kwargs)
        popens.append(p)
        return p

    def spawn(issue, art_label, repo):
        return sm.spawn_agent(
            issue,
            art_label,
            repo,
            spawn_dir=spawn_dir,
            popen=popen,
            post_comment=recorder,
            now_iso=_frozen_now,
            log=lambda _m: None,
        )

    issues = [_make_issue_with_body(601, "Depends on #500")]
    get_issue = _dep_get_issue({500: ("OPEN", "sm:selected")})

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        list_issues=lambda _r: issues,
        list_stale_closed=lambda _r: [],
        post_comment=recorder,
        edit_labels=label_rec,
        close_issue=CloseRecorder(),
        find_linked_pr=_no_pr,
        pr_merge_status=_no_call,
        master_ci_status=_no_call,
        count_running=lambda: 0,
        spawn=spawn,
        get_issue=get_issue,
        proactive_reap=lambda: (0, 0),
        now_iso=_frozen_now,
        log=logged.append,
    )

    assert exit_code == 0
    assert report.spawned == 0
    assert popens == []
    assert report.spawn_skipped_blocked_deps == 1
    # No spawn-started comment posted (spec: "no spawn-started comment").
    bodies = [b for _r, _n, b in recorder.posted]
    assert not any(b.startswith("[SM] spawn-started") for b in bodies)
    # No label change on the gated issue (spec: "no label change").
    assert label_rec.calls == []
    # Skip log line is emitted.
    assert any(
        "spawn skip #601" in m and "blocked by #500" in m for m in logged
    ), f"missing skip log line in {logged!r}"


def test_deps_rejected_dep_transitions_to_blocked(state_path, tmp_path) -> None:
    """``Depends on #N`` where #N closed sm:rejected → transition to sm:blocked."""
    spawn_dir = tmp_path / "spawns"
    spawn_dir.mkdir()
    recorder = Recorder()
    label_rec = LabelRecorder()

    def spawn(*_a, **_kw):  # pragma: no cover — must not be called
        raise AssertionError("spawn should not fire when dep is rejected")

    issues = [_make_issue_with_body(602, "Depends on #500")]
    get_issue = _dep_get_issue({500: ("CLOSED", "sm:rejected")})

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        list_issues=lambda _r: issues,
        list_stale_closed=lambda _r: [],
        post_comment=recorder,
        edit_labels=label_rec,
        close_issue=CloseRecorder(),
        find_linked_pr=_no_pr,
        pr_merge_status=_no_call,
        master_ci_status=_no_call,
        count_running=lambda: 0,
        spawn=spawn,
        get_issue=get_issue,
        proactive_reap=lambda: (0, 0),
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.transitioned == 1
    assert (602, "sm:selected", "sm:blocked") in report.transitions
    # Label edit: add sm:blocked, remove sm:selected.
    assert len(label_rec.calls) == 1
    edit = label_rec.calls[0]
    assert edit["number"] == 602
    assert edit["add"] == ["sm:blocked"]
    assert edit["remove"] == ["sm:selected"]
    # Transition comment carries the rejected-dep reason + the
    # ``unblocked_by`` field so the audit trail records what should
    # un-stick the issue.
    bodies = [b for _r, _n, b in recorder.posted if _n == 602]
    transition = [b for b in bodies if b.startswith("[SM] transition")]
    assert len(transition) == 1
    assert "from=selected" in transition[0]
    assert "to=blocked" in transition[0]
    assert 'reason="dependency #500 was rejected"' in transition[0]
    assert 'unblocked_by="speaking to re-scope"' in transition[0]


def test_deps_multiple_all_resolved_spawns(state_path, tmp_path) -> None:
    """Multiple deps, all resolved sm:done → spawn fires."""
    spawn_dir = tmp_path / "spawns"
    spawn_dir.mkdir()
    recorder = Recorder()
    popens: list[FakePopen] = []

    def popen(*args, **kwargs):
        p = FakePopen(*args, **kwargs)
        popens.append(p)
        return p

    def spawn(issue, art_label, repo):
        return sm.spawn_agent(
            issue,
            art_label,
            repo,
            spawn_dir=spawn_dir,
            popen=popen,
            post_comment=recorder,
            now_iso=_frozen_now,
            log=lambda _m: None,
        )

    issues = [_make_issue_with_body(603, "Depends on #500, #501\nBlocked by #502")]
    get_issue = _dep_get_issue(
        {
            500: ("CLOSED", "sm:done"),
            501: ("CLOSED", "sm:done"),
            502: ("CLOSED", "sm:done"),
        }
    )

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        list_issues=lambda _r: issues,
        list_stale_closed=lambda _r: [],
        post_comment=recorder,
        edit_labels=LabelRecorder(),
        close_issue=CloseRecorder(),
        find_linked_pr=_no_pr,
        pr_merge_status=_no_call,
        master_ci_status=_no_call,
        count_running=lambda: 0,
        spawn=spawn,
        get_issue=get_issue,
        proactive_reap=lambda: (0, 0),
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.spawned == 1
    assert len(popens) == 1


def test_deps_multiple_one_unresolved_skips_spawn(state_path, tmp_path) -> None:
    """Multiple deps, one still open → no spawn."""
    spawn_dir = tmp_path / "spawns"
    spawn_dir.mkdir()
    recorder = Recorder()
    label_rec = LabelRecorder()
    popens: list[FakePopen] = []
    logged: list[str] = []

    def popen(*args, **kwargs):
        p = FakePopen(*args, **kwargs)
        popens.append(p)
        return p

    def spawn(issue, art_label, repo):
        return sm.spawn_agent(
            issue,
            art_label,
            repo,
            spawn_dir=spawn_dir,
            popen=popen,
            post_comment=recorder,
            now_iso=_frozen_now,
            log=lambda _m: None,
        )

    issues = [_make_issue_with_body(604, "Depends on #500, #501")]
    get_issue = _dep_get_issue(
        {500: ("CLOSED", "sm:done"), 501: ("OPEN", "sm:selected")}
    )

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        list_issues=lambda _r: issues,
        list_stale_closed=lambda _r: [],
        post_comment=recorder,
        edit_labels=label_rec,
        close_issue=CloseRecorder(),
        find_linked_pr=_no_pr,
        pr_merge_status=_no_call,
        master_ci_status=_no_call,
        count_running=lambda: 0,
        spawn=spawn,
        get_issue=get_issue,
        proactive_reap=lambda: (0, 0),
        now_iso=_frozen_now,
        log=logged.append,
    )

    assert exit_code == 0
    assert report.spawned == 0
    assert popens == []
    assert report.spawn_skipped_blocked_deps == 1
    # Only the open dep gets cited in the skip log line.
    skip_lines = [m for m in logged if "spawn skip #604" in m]
    assert any("#501" in m for m in skip_lines)
    assert not any("#500" in m for m in skip_lines)
    assert label_rec.calls == []


def test_deps_nonexistent_dep_treated_as_resolved(state_path, tmp_path) -> None:
    """``Depends on #99999`` where #99999 doesn't exist → warn, treat as resolved."""
    spawn_dir = tmp_path / "spawns"
    spawn_dir.mkdir()
    recorder = Recorder()
    popens: list[FakePopen] = []
    logged: list[str] = []

    def popen(*args, **kwargs):
        p = FakePopen(*args, **kwargs)
        popens.append(p)
        return p

    def spawn(issue, art_label, repo):
        return sm.spawn_agent(
            issue,
            art_label,
            repo,
            spawn_dir=spawn_dir,
            popen=popen,
            post_comment=recorder,
            now_iso=_frozen_now,
            log=lambda _m: None,
        )

    issues = [_make_issue_with_body(605, "Depends on #99999")]
    # get_issue returns None for #99999 (typo / moved / 404).
    get_issue = _dep_get_issue({})

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        list_issues=lambda _r: issues,
        list_stale_closed=lambda _r: [],
        post_comment=recorder,
        edit_labels=LabelRecorder(),
        close_issue=CloseRecorder(),
        find_linked_pr=_no_pr,
        pr_merge_status=_no_call,
        master_ci_status=_no_call,
        count_running=lambda: 0,
        spawn=spawn,
        get_issue=get_issue,
        proactive_reap=lambda: (0, 0),
        now_iso=_frozen_now,
        log=logged.append,
    )

    assert exit_code == 0
    # Spawn proceeds — a typo can't permanently stall the queue.
    assert report.spawned == 1
    assert len(popens) == 1
    # Warning log line is emitted so the operator notices the missing ref.
    assert any(
        "dep #99999 not found" in m for m in logged
    ), f"missing 404 warning in {logged!r}"


def test_deps_blocked_by_synonym_gates_spawn(state_path, tmp_path) -> None:
    """``Blocked by #N`` is treated the same as ``Depends on #N``."""
    spawn_dir = tmp_path / "spawns"
    spawn_dir.mkdir()
    recorder = Recorder()
    popens: list[FakePopen] = []
    logged: list[str] = []

    def popen(*args, **kwargs):
        p = FakePopen(*args, **kwargs)
        popens.append(p)
        return p

    def spawn(issue, art_label, repo):
        return sm.spawn_agent(
            issue,
            art_label,
            repo,
            spawn_dir=spawn_dir,
            popen=popen,
            post_comment=recorder,
            now_iso=_frozen_now,
            log=lambda _m: None,
        )

    issues = [_make_issue_with_body(606, "Blocked by #500")]
    get_issue = _dep_get_issue({500: ("OPEN", "sm:selected")})

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        list_issues=lambda _r: issues,
        list_stale_closed=lambda _r: [],
        post_comment=recorder,
        edit_labels=LabelRecorder(),
        close_issue=CloseRecorder(),
        find_linked_pr=_no_pr,
        pr_merge_status=_no_call,
        master_ci_status=_no_call,
        count_running=lambda: 0,
        spawn=spawn,
        get_issue=get_issue,
        proactive_reap=lambda: (0, 0),
        now_iso=_frozen_now,
        log=logged.append,
    )

    assert exit_code == 0
    assert report.spawned == 0
    assert report.spawn_skipped_blocked_deps == 1
    assert any("blocked by #500" in m for m in logged)


def test_deps_amendment_comment_adds_dependency(state_path, tmp_path) -> None:
    """Trusted-author comment adding ``Depends on #N`` after the issue
    was filed is respected by the dependency parser."""
    spawn_dir = tmp_path / "spawns"
    spawn_dir.mkdir()
    recorder = Recorder()
    popens: list[FakePopen] = []
    logged: list[str] = []

    def popen(*args, **kwargs):
        p = FakePopen(*args, **kwargs)
        popens.append(p)
        return p

    def spawn(issue, art_label, repo):
        return sm.spawn_agent(
            issue,
            art_label,
            repo,
            spawn_dir=spawn_dir,
            popen=popen,
            post_comment=recorder,
            now_iso=_frozen_now,
            log=lambda _m: None,
        )

    # Body has no deps; the dep arrives as an amendment comment.
    issues = [_make_issue_with_body(607, "Sub-issue: wire up X.")]
    amendment = [
        {
            "body": "Depends on #500",
            "author": {"login": "jcronq"},
        }
    ]
    get_issue = _dep_get_issue({500: ("OPEN", "sm:selected")})

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        list_issues=lambda _r: issues,
        list_stale_closed=lambda _r: [],
        list_comments=lambda _r, _n: amendment,
        post_comment=recorder,
        edit_labels=LabelRecorder(),
        close_issue=CloseRecorder(),
        find_linked_pr=_no_pr,
        pr_merge_status=_no_call,
        master_ci_status=_no_call,
        count_running=lambda: 0,
        spawn=spawn,
        get_issue=get_issue,
        proactive_reap=lambda: (0, 0),
        now_iso=_frozen_now,
        log=logged.append,
    )

    assert exit_code == 0
    assert report.spawned == 0
    assert report.spawn_skipped_blocked_deps == 1
    assert any("blocked by #500" in m for m in logged)


def test_deps_amendment_from_untrusted_author_is_ignored(
    state_path, tmp_path
) -> None:
    """A drive-by commenter can't inject ``Depends on #N`` to stall an issue.

    Untrusted-author amendment comments are filtered out before the
    parser runs — same trust model as ``[SM]`` verb comments.
    """
    spawn_dir = tmp_path / "spawns"
    spawn_dir.mkdir()
    recorder = Recorder()
    popens: list[FakePopen] = []

    def popen(*args, **kwargs):
        p = FakePopen(*args, **kwargs)
        popens.append(p)
        return p

    def spawn(issue, art_label, repo):
        return sm.spawn_agent(
            issue,
            art_label,
            repo,
            spawn_dir=spawn_dir,
            popen=popen,
            post_comment=recorder,
            now_iso=_frozen_now,
            log=lambda _m: None,
        )

    issues = [_make_issue_with_body(608, "Sub-issue: wire up Y.")]
    untrusted_amendment = [
        {
            "body": "Depends on #500",
            "author": {"login": "random-drive-by"},
        }
    ]
    # If we did consult the comment, this would gate the spawn (and the
    # test would fail). Returning OPEN here verifies the comment was
    # NOT consulted.
    get_issue = _dep_get_issue({500: ("OPEN", "sm:selected")})

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        list_issues=lambda _r: issues,
        list_stale_closed=lambda _r: [],
        list_comments=lambda _r, _n: untrusted_amendment,
        post_comment=recorder,
        edit_labels=LabelRecorder(),
        close_issue=CloseRecorder(),
        find_linked_pr=_no_pr,
        pr_merge_status=_no_call,
        master_ci_status=_no_call,
        count_running=lambda: 0,
        spawn=spawn,
        get_issue=get_issue,
        proactive_reap=lambda: (0, 0),
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.spawned == 1


def test_deps_blocked_dep_dry_run_does_not_post(state_path) -> None:
    """Dry-run mode preserves the gate logic but does not post or persist."""
    recorder = Recorder()
    label_rec = LabelRecorder()

    issues = [_make_issue_with_body(609, "Depends on #500")]
    get_issue = _dep_get_issue({500: ("CLOSED", "sm:rejected")})

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        list_issues=lambda _r: issues,
        list_stale_closed=lambda _r: [],
        post_comment=recorder,
        edit_labels=label_rec,
        close_issue=CloseRecorder(),
        find_linked_pr=_no_pr,
        get_issue=get_issue,
        dry_run=True,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.transitioned == 1
    assert (609, "sm:selected", "sm:blocked") in report.transitions
    # Dry-run: no comments actually posted, no label edits applied.
    assert recorder.posted == []
    assert label_rec.calls == []


# ---------------------------------------------------------------------------
# Issue #186 — SPAWN_MAP cutover routing
# ---------------------------------------------------------------------------
#
# The cutover wires ``(sm:selected, art:code)`` to spawn_thinking_agent
# and ``(sm:designed, art:code)`` to spawn_speaking_agent. The v1
# claude-cli code-worker pool is no longer the path for art:code at
# sm:selected; it still fires for art:config_change and the research
# artifact rows.


def test_spawn_map_selected_art_code_row_targets_designer_cli_worker() -> None:
    """Issue #620 — the (sm:selected, art:code) row now targets the v1
    worker pool (persona=worker) with a model override pinning the
    one-shot ``claude --print`` subagent to Sonnet and an agent_spec
    pointer at the registered ``designer-cli`` AgentSpec. The pre-#620
    thinking SDK lane (persona=thinking, phase=per_issue_design) is
    gone from this row."""
    row = sm.SPAWN_MAP[("sm:selected", "art:code")]
    assert row["persona"] == "worker"
    assert row["runtime"] == "claude-cli"
    assert row["agent_spec"] == "designer-cli"
    assert row["model"] == "claude-sonnet-5"
    # No thinking-lane phase marker — the design phase is a one-shot
    # worker-pool spawn now, not a long-lived PhaseRunner pass.
    assert "phase" not in row
    # No worker-prompt legacy inline fields.
    assert "system_prompt_role" not in row
    assert "instruction_trailer" not in row


def test_spawn_map_designed_art_code_row_targets_speaking_persona() -> None:
    """The (sm:designed, art:code) row carries persona=speaking after the
    cutover."""
    row = sm.SPAWN_MAP[("sm:designed", "art:code")]
    assert row["persona"] == "speaking"
    assert row["runtime"] == "claude-agent-sdk:opus"
    assert row["phase"] == "per_issue_build"


def test_spawn_map_reviewing_art_code_row_preserved() -> None:
    """The (sm:reviewing, art:code) row from PR #109 must survive the
    cutover (regression). Its ``system_prompt_module`` is what the
    Sonnet code-reviewer wiring consumes; its ``agent_spec`` resolves
    to the registered ``reviewer`` :class:`AgentSpec` so the role tag
    (post-Phase 4 of #194) flows from the registry."""
    row = sm.SPAWN_MAP[("sm:reviewing", "art:code")]
    assert row["persona"] == "reviewer"
    assert row["agent_spec"] == "reviewer"
    assert (
        row["system_prompt_module"]
        == "alice_speaking.review.code_reviewer:CODE_REVIEWER_SYSTEM_PROMPT"
    )


def test_spawn_map_worker_rows_still_carry_claude_cli_runtime() -> None:
    """Non-code artifact rows at sm:selected still spawn the v1 worker
    pool (claude-cli). Locks in that the cutover only re-routes art:code
    — art:config_change / art:research_note / art:experiment stay on
    spawn_agent."""
    for art in ("art:config_change", "art:research_note", "art:experiment"):
        row = sm.SPAWN_MAP[("sm:selected", art)]
        assert row["persona"] == "worker", art
        assert row["runtime"] == "claude-cli", art


def _track_spawn(records):
    """Build a (spawn_callable, list-of-calls) pair so a test can
    assert which lane the dispatcher routed an issue through."""

    def call(issue, art_label, repo, *, design_note_path=None):
        sid = f"spawn-{issue['number']}-stub"
        records.append((issue["number"], art_label, sid))
        return sid

    return call


def test_phase2_selected_art_code_routes_to_worker_lane_with_designer_cli(
    state_path,
) -> None:
    """Issue #620 — sm:selected + art:code now routes to the v1 worker
    lane (``spawn``) with ``agent_spec=designer-cli``; the thinking SDK
    lane (``spawn_thinking``) must NOT fire. The spawn-dispatch-art-code
    transition (selected → designing) still fires after a successful
    design-lane spawn so the agent's ``[SM] design-ready`` lands at
    sm:designing."""
    worker_calls: list = []
    label_rec = LabelRecorder()

    def spawn_thinking_unused(*_a, **_kw):  # pragma: no cover — must not fire
        raise AssertionError(
            "thinking SDK lane fired for (sm:selected, art:code) post-#620"
        )

    def spawn_speaking_unused(*_a, **_kw):  # pragma: no cover — must not fire
        raise AssertionError("speaking spawn fired at sm:selected")

    issues = [_make_issue(700, art_labels=("art:code",))]
    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        list_issues=lambda _r: issues,
        list_stale_closed=lambda _r: [],
        post_comment=Recorder(),
        edit_labels=label_rec,
        close_issue=CloseRecorder(),
        find_linked_pr=_no_pr,
        pr_merge_status=_no_call,
        master_ci_status=_no_call,
        # v1 worker lane wired — this is the lane that should fire now.
        has_live_spawn=lambda _n: False,
        count_running=lambda: 0,
        spawn=_track_spawn(worker_calls),
        # Thinking lane wired but must NOT fire for art:code post-#620.
        has_live_thinking_spawn=lambda _n: False,
        count_running_thinking=lambda: 0,
        spawn_thinking=spawn_thinking_unused,
        # Speaking lane wired but only fires at sm:designed; assert it
        # stays untouched at sm:selected.
        has_live_speaking_spawn=lambda _n: False,
        count_running_speaking=lambda: 0,
        spawn_speaking=spawn_speaking_unused,
        proactive_reap=lambda: (0, 0),
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.spawned == 1
    assert worker_calls == [(700, "art:code", "spawn-700-stub")]
    assert report.spawn_records == [(700, "art:code", "spawn-700-stub")]
    # spawn-dispatch-art-code EventTransition still fires: a successful
    # design-lane spawn (whether the pre-#620 thinking agent or the
    # post-#620 designer-cli worker) swaps selected → designing so the
    # agent's eventual ``[SM] design-ready`` is picked up by the
    # DESIGNING handler.
    assert (700, "sm:selected", "sm:designing") in report.transitions
    edit = label_rec.calls[-1]
    assert edit["add"] == ["sm:designing"]
    assert edit["remove"] == ["sm:selected"]


def test_phase2_selected_art_config_change_still_routes_to_v1_worker(
    state_path,
) -> None:
    """sm:selected + art:config_change → v1 spawn fires, spawn_thinking
    must NOT. Pins the cutover's blast radius: only art:code re-routes."""
    worker_calls: list = []

    def spawn_thinking_unused(*_a, **_kw):  # pragma: no cover — must not fire
        raise AssertionError(
            "thinking spawn fired for art:config_change after cutover"
        )

    issues = [_make_issue(701, art_labels=("art:config_change",))]
    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        list_issues=lambda _r: issues,
        list_stale_closed=lambda _r: [],
        post_comment=Recorder(),
        edit_labels=LabelRecorder(),
        close_issue=CloseRecorder(),
        find_linked_pr=_no_pr,
        pr_merge_status=_no_call,
        master_ci_status=_no_call,
        has_live_spawn=lambda _n: False,
        count_running=lambda: 0,
        spawn=_track_spawn(worker_calls),
        has_live_thinking_spawn=lambda _n: False,
        count_running_thinking=lambda: 0,
        spawn_thinking=spawn_thinking_unused,
        proactive_reap=lambda: (0, 0),
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.spawned == 1
    assert worker_calls == [(701, "art:config_change", "spawn-701-stub")]


def test_phase2_selected_art_code_live_worker_spawn_does_not_double_spawn(
    state_path, tmp_path
) -> None:
    """Issue #620 — post-cutover, the designer-cli lane IS the v1
    worker lane for (sm:selected, art:code), so a live worker spawn
    dir is the normal dedup signal: the dispatcher must NOT fire a
    second subagent on top of a live one."""
    import os as _os

    v1_spawn_dir = tmp_path / "spawns"
    v1_spawn_dir.mkdir()
    live_v1 = v1_spawn_dir / "spawn-702-1778600000"
    live_v1.mkdir()
    (live_v1 / "pidfile").write_text(str(_os.getpid()))

    worker_calls: list = []

    def spawn_thinking_unused(*_a, **_kw):  # pragma: no cover — must not fire
        raise AssertionError(
            "thinking SDK lane fired for live-v1 dedup check post-#620"
        )

    issues = [_make_issue(702, art_labels=("art:code",))]
    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        list_issues=lambda _r: issues,
        list_stale_closed=lambda _r: [],
        post_comment=Recorder(),
        edit_labels=LabelRecorder(),
        close_issue=CloseRecorder(),
        find_linked_pr=_no_pr,
        pr_merge_status=_no_call,
        master_ci_status=_no_call,
        has_live_spawn=lambda n: sm.has_live_spawn_for_issue(n, v1_spawn_dir),
        count_running=lambda: 1,
        spawn=_track_spawn(worker_calls),
        has_live_thinking_spawn=lambda _n: False,
        count_running_thinking=lambda: 0,
        spawn_thinking=spawn_thinking_unused,
        proactive_reap=lambda: (0, 0),
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.spawned == 0
    assert worker_calls == []
    # Live v1 spawn dir was not reaped (it's still alive).
    assert live_v1.exists()


def test_phase2_selected_art_code_worker_concurrency_cap_skips(
    state_path,
) -> None:
    """Issue #620 — the designer-cli lane shares the v1 worker pool's
    concurrency cap. With the worker cap reached, ``spawn`` must not
    fire for art:code."""
    worker_calls: list = []

    issues = [_make_issue(703, art_labels=("art:code",))]
    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        list_issues=lambda _r: issues,
        list_stale_closed=lambda _r: [],
        post_comment=Recorder(),
        edit_labels=LabelRecorder(),
        close_issue=CloseRecorder(),
        find_linked_pr=_no_pr,
        pr_merge_status=_no_call,
        master_ci_status=_no_call,
        has_live_spawn=lambda _n: False,
        count_running=lambda: 5,
        spawn=_track_spawn(worker_calls),
        max_concurrent_spawns=2,
        has_live_thinking_spawn=lambda _n: False,
        count_running_thinking=lambda: 0,
        spawn_thinking=_no_call,
        proactive_reap=lambda: (0, 0),
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.spawned == 0
    assert worker_calls == []


def test_phase2_selected_art_code_dry_run_uses_designer_prompt_preview(
    state_path,
) -> None:
    """Issue #620 — dry-run on (sm:selected, art:code) previews the
    designer-cli worker-pool prompt (design framing, no PR wording)
    rather than the pre-#620 thinking SDK lane prompt."""
    worker_calls: list = []
    logged: list[str] = []

    issues = [_make_issue(704, art_labels=("art:code",))]
    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        list_issues=lambda _r: issues,
        list_stale_closed=lambda _r: [],
        post_comment=Recorder(),
        edit_labels=LabelRecorder(),
        close_issue=CloseRecorder(),
        find_linked_pr=_no_pr,
        pr_merge_status=_no_call,
        master_ci_status=_no_call,
        has_live_spawn=lambda _n: False,
        count_running=lambda: 0,
        spawn=_track_spawn(worker_calls),
        has_live_thinking_spawn=lambda _n: False,
        count_running_thinking=lambda: 0,
        spawn_thinking=_no_call,
        proactive_reap=lambda: (0, 0),
        dry_run=True,
        now_iso=_frozen_now,
        log=logged.append,
    )

    assert exit_code == 0
    assert report.spawned == 1
    # spawn callable not invoked in dry-run.
    assert worker_calls == []
    assert any(
        "DRY-RUN would spawn designer-cli on #704" in m for m in logged
    ), logged
    # Prompt preview is the designer-cli worker-pool template — role
    # label is "designer-cli agent" and the design framing wording
    # replaces the generic "implement the change" worker wording. The
    # preview is truncated to the first 240 chars so we only assert the
    # bits that reliably fall in that window.
    preview = [m for m in logged if "prompt preview" in m]
    assert preview
    assert "designer-cli" in preview[0]
    assert "design doc" in preview[0]
    # The generic worker framing ("implement the change") must never
    # appear in a design-agent prompt.
    assert "implement the change" not in preview[0]


def test_phase2_designed_art_code_routes_to_speaking_and_transitions(
    state_path,
) -> None:
    """sm:designed + art:code → spawn_speaking fires, label flips
    designed → building, [SM] transition audit comment posts. The
    legacy compact-signal path must NOT fire for art:code."""
    speaking_calls: list = []
    recorder = Recorder()
    label_rec = LabelRecorder()

    def live_spawn_dir_unused(_n):  # pragma: no cover — legacy lane shouldn't fire
        raise AssertionError(
            "compact-signal lane consulted for art:code after cutover"
        )

    issues = [
        _design_issue(
            720, sm_label="sm:designed", art_labels=("art:code",)
        )
    ]

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: [],
        post_comment=recorder,
        edit_labels=label_rec,
        live_spawn_dir=live_spawn_dir_unused,
        has_live_speaking_spawn=lambda _n: False,
        count_running_speaking=lambda: 0,
        spawn_speaking=_track_spawn(speaking_calls),
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.spawned == 1
    assert speaking_calls == [(720, "art:code", "spawn-720-stub")]
    # Label transition designed → building applied.
    assert report.transitioned == 1
    assert (720, "sm:designed", "sm:building") in report.transitions
    edit = label_rec.calls[0]
    assert edit["add"] == ["sm:building"]
    assert edit["remove"] == ["sm:designed"]
    # Transition audit comment carries the build-started reason.
    bodies = [b for _r, _n, b in recorder.posted]
    assert any(
        "from=designed to=building" in b and "build-started" in b
        for b in bodies
    )


def test_phase2_designed_art_code_live_speaking_spawn_skips(state_path) -> None:
    """Designed → speaking dedup: if a speaking spawn dir is already
    running for the issue, the dispatcher does not double-spawn and the
    label stays at sm:designed."""
    speaking_calls: list = []
    label_rec = LabelRecorder()

    issues = [
        _design_issue(
            721, sm_label="sm:designed", art_labels=("art:code",)
        )
    ]

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: [],
        post_comment=Recorder(),
        edit_labels=label_rec,
        has_live_speaking_spawn=lambda _n: True,
        count_running_speaking=lambda: 1,
        spawn_speaking=_track_spawn(speaking_calls),
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.spawned == 0
    assert speaking_calls == []
    assert label_rec.calls == []


def test_phase2_designed_art_code_concurrency_cap_skips(state_path) -> None:
    """Speaking lane has its own concurrency cap; with the cap reached
    we leave the issue at sm:designed for the next pass."""
    speaking_calls: list = []
    label_rec = LabelRecorder()

    issues = [
        _design_issue(
            722, sm_label="sm:designed", art_labels=("art:code",)
        )
    ]

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: [],
        post_comment=Recorder(),
        edit_labels=label_rec,
        has_live_speaking_spawn=lambda _n: False,
        count_running_speaking=lambda: 4,
        spawn_speaking=_track_spawn(speaking_calls),
        max_concurrent_speaking_spawns=2,
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.spawned == 0
    assert speaking_calls == []
    assert label_rec.calls == []


def test_phase2_designed_art_code_dry_run_records_intent_no_spawn(
    state_path,
) -> None:
    """Dry-run for the speaking lane records intent and previews the
    transition without invoking the spawn callable or applying labels."""
    speaking_calls: list = []
    recorder = Recorder()
    label_rec = LabelRecorder()
    logged: list[str] = []

    issues = [
        _design_issue(
            723, sm_label="sm:designed", art_labels=("art:code",)
        )
    ]

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: [],
        post_comment=recorder,
        edit_labels=label_rec,
        has_live_speaking_spawn=lambda _n: False,
        count_running_speaking=lambda: 0,
        spawn_speaking=_track_spawn(speaking_calls),
        dry_run=True,
        now_iso=_frozen_now,
        log=logged.append,
    )

    assert exit_code == 0
    assert report.spawned == 1
    assert report.transitioned == 1
    assert (723, "sm:designed", "sm:building") in report.transitions
    assert speaking_calls == []
    assert recorder.posted == []
    assert label_rec.calls == []
    assert any(
        "DRY-RUN would spawn speaking on #723" in m for m in logged
    ), logged


# ---------------------------------------------------------------------------
# Issue #327 — design_note_path resolution from design-ready slug
# ---------------------------------------------------------------------------


def _track_spawn_with_path(records):
    """Variant of ``_track_spawn`` that also captures ``design_note_path``.

    Used by #327 regression tests to verify the dispatcher resolves the
    ``[SM] design-ready note=[[<slug>]]`` slug to a real path and
    threads it through to the speaking-agent.
    """

    def call(issue, art_label, repo, *, design_note_path=None):
        sid = f"spawn-{issue['number']}-stub"
        records.append(
            (issue["number"], art_label, sid, design_note_path)
        )
        return sid

    return call


def test_designed_resolves_design_ready_slug_to_filesystem_path(
    state_path, tmp_path, monkeypatch
) -> None:
    """sm:designed + art:code + ``[SM] design-ready note=[[<slug>]]`` →
    dispatcher resolves the slug under ``DESIGNS_DIR`` and passes the
    real path to ``spawn_speaking``. Without this, the build worker
    crashes with ``design_note path does not exist: (unset)`` (issue
    #327).
    """
    from alice_forge.sm.legacy.handlers import designed as designed_mod

    designs_dir = tmp_path / "designs"
    designs_dir.mkdir()
    slug = "2026-05-22-issue730-foo"
    design_path = designs_dir / f"{slug}.md"
    design_path.write_text("# design body\n")
    monkeypatch.setattr(designed_mod, "DESIGNS_DIR", designs_dir)

    spawn_records: list = []
    issues = [
        _design_issue(
            730, sm_label="sm:designed", art_labels=("art:code",)
        )
    ]
    comments = [
        _audit_comment(
            f"[SM] design-ready note=[[{slug}]] author=alice",
            author="jcronq",
        ),
    ]

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: comments,
        post_comment=Recorder(),
        edit_labels=LabelRecorder(),
        has_live_speaking_spawn=lambda _n: False,
        count_running_speaking=lambda: 0,
        spawn_speaking=_track_spawn_with_path(spawn_records),
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.spawned == 1
    assert len(spawn_records) == 1
    n, art, sid, resolved_path = spawn_records[0]
    assert n == 730
    assert art == "art:code"
    assert resolved_path == design_path
    assert resolved_path.is_file()


def test_designed_design_ready_audit_echo_ignored_uses_agent_slug(
    state_path, tmp_path, monkeypatch
) -> None:
    """The dispatcher's ``[SM] design-ready-audit`` echo must NOT be
    treated as the source of the slug — the agent-emitted
    ``[SM] design-ready`` is authoritative. (If we picked the audit
    echo, a flaky audit could overwrite the agent's slug.)
    """
    from alice_forge.sm.legacy.handlers import designed as designed_mod

    designs_dir = tmp_path / "designs"
    designs_dir.mkdir()
    agent_slug = "agent-slug"
    audit_slug = "audit-slug"
    (designs_dir / f"{agent_slug}.md").write_text("# agent design\n")
    (designs_dir / f"{audit_slug}.md").write_text("# audit design\n")
    monkeypatch.setattr(designed_mod, "DESIGNS_DIR", designs_dir)

    spawn_records: list = []
    issues = [
        _design_issue(
            731, sm_label="sm:designed", art_labels=("art:code",)
        )
    ]
    # Order: agent posts first, dispatcher's audit echo follows. The
    # reversed-iteration in the resolver should pick the audit echo
    # FIRST by timestamp — the prefix filter must skip it.
    comments = [
        _audit_comment(
            f"[SM] design-ready note=[[{agent_slug}]] author=alice",
            author="jcronq",
        ),
        _audit_comment(
            f"[SM] design-ready-audit task=#731 note=[[{audit_slug}]]",
            author="jcronq",
        ),
    ]

    exit_code, _report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: comments,
        post_comment=Recorder(),
        edit_labels=LabelRecorder(),
        has_live_speaking_spawn=lambda _n: False,
        count_running_speaking=lambda: 0,
        spawn_speaking=_track_spawn_with_path(spawn_records),
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert len(spawn_records) == 1
    _, _, _, resolved_path = spawn_records[0]
    assert resolved_path == designs_dir / f"{agent_slug}.md"


def test_designed_no_design_ready_comment_spawns_with_none(
    state_path, tmp_path, monkeypatch
) -> None:
    """If no trusted ``[SM] design-ready`` comment exists, the
    dispatcher still spawns (pre-#327 fallback) but with
    ``design_note_path=None`` — caller-controlled error mode rather
    than blocking the issue forever.
    """
    from alice_forge.sm.legacy.handlers import designed as designed_mod

    monkeypatch.setattr(designed_mod, "DESIGNS_DIR", tmp_path / "designs")

    spawn_records: list = []
    issues = [
        _design_issue(
            732, sm_label="sm:designed", art_labels=("art:code",)
        )
    ]

    exit_code, _report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: [],
        post_comment=Recorder(),
        edit_labels=LabelRecorder(),
        has_live_speaking_spawn=lambda _n: False,
        count_running_speaking=lambda: 0,
        spawn_speaking=_track_spawn_with_path(spawn_records),
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert len(spawn_records) == 1
    _, _, _, resolved_path = spawn_records[0]
    assert resolved_path is None


def test_designed_unresolvable_slug_spawns_with_none_and_logs(
    state_path, tmp_path, monkeypatch
) -> None:
    """Slug present in the comment but ``<slug>.md`` doesn't exist on
    disk → spawn proceeds with ``design_note_path=None`` and the
    dispatcher logs the resolver miss. Operator-visible signal rather
    than silent failure.
    """
    from alice_forge.sm.legacy.handlers import designed as designed_mod

    monkeypatch.setattr(designed_mod, "DESIGNS_DIR", tmp_path / "designs")
    monkeypatch.setattr(
        designed_mod, "RESEARCH_NOTES_DIR", tmp_path / "research"
    )

    spawn_records: list = []
    logged: list[str] = []
    issues = [
        _design_issue(
            733, sm_label="sm:designed", art_labels=("art:code",)
        )
    ]
    comments = [
        _audit_comment(
            "[SM] design-ready note=[[ghost-slug]] author=alice",
            author="jcronq",
        ),
    ]

    exit_code, _report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: comments,
        post_comment=Recorder(),
        edit_labels=LabelRecorder(),
        has_live_speaking_spawn=lambda _n: False,
        count_running_speaking=lambda: 0,
        spawn_speaking=_track_spawn_with_path(spawn_records),
        now_iso=_frozen_now,
        log=logged.append,
    )

    assert exit_code == 0
    assert len(spawn_records) == 1
    _, _, _, resolved_path = spawn_records[0]
    assert resolved_path is None
    assert any(
        "ghost-slug" in m and "does not resolve" in m for m in logged
    ), logged


def test_designed_untrusted_design_ready_falls_back_to_none(
    state_path, tmp_path, monkeypatch
) -> None:
    """A ``[SM] design-ready`` from an untrusted author must NOT drive
    the resolver — otherwise any drive-by could point the build at an
    attacker-chosen design path.
    """
    from alice_forge.sm.legacy.handlers import designed as designed_mod

    designs_dir = tmp_path / "designs"
    designs_dir.mkdir()
    (designs_dir / "evil.md").write_text("# attacker\n")
    monkeypatch.setattr(designed_mod, "DESIGNS_DIR", designs_dir)

    spawn_records: list = []
    issues = [
        _design_issue(
            734, sm_label="sm:designed", art_labels=("art:code",)
        )
    ]
    comments = [
        _audit_comment(
            "[SM] design-ready note=[[evil]] author=alice",
            author="random-drive-by",
        ),
    ]

    exit_code, _report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=False,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda repo: issues,
        list_comments=lambda repo, n: comments,
        post_comment=Recorder(),
        edit_labels=LabelRecorder(),
        has_live_speaking_spawn=lambda _n: False,
        count_running_speaking=lambda: 0,
        spawn_speaking=_track_spawn_with_path(spawn_records),
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert len(spawn_records) == 1
    _, _, _, resolved_path = spawn_records[0]
    assert resolved_path is None


# ---------------------------------------------------------------------------
# Issue #202 — silent thinking-spawn loop guard
# ---------------------------------------------------------------------------
#
# Regression for the failure mode observed on #194 (~1125 respawns over
# 22h): the thinking-shim is a placeholder that exits clean without
# posting ``[SM] design-ready``. The dispatcher's pre-#202 dedup only
# consults the live spawn dir, so the next pass sees no live spawn and
# re-spawns. The guard added detects "audit comment posted but no
# design-ready ever followed AND no live spawn remains" and transitions
# the issue to sm:blocked rather than looping.


def test_selected_designer_cli_silent_completion_transitions_to_blocked(
    state_path,
) -> None:
    """Issue #620 — a prior ``[SM] spawn-started`` audit from a trusted
    author with no follow-up ``[SM] design-ready`` and no live spawn
    dir means the one-shot designer-cli worker exited silently. The
    silent-failure guard (originally #202 for the thinking lane) must
    still fire for the designer-cli lane so the dispatcher doesn't
    loop."""
    recorder = Recorder()
    label_rec = LabelRecorder()

    issues = [_make_issue(800, art_labels=("art:code",))]
    comments = [
        _audit_comment(
            "[SM] spawn-started task=#800 artifact=art:code "
            "runtime=claude-cli spawn_id=spawn-800-1778600000 "
            "ts=2026-05-13T15:21:00+00:00"
        ),
    ]

    def spawn_worker_unused(*_a, **_kw):  # pragma: no cover — must not fire
        raise AssertionError(
            "silent-spawn-failure guard let the dispatcher re-spawn (loop)"
        )

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=True,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda _r: issues,
        list_comments=lambda _r, _n: comments,
        post_comment=recorder,
        edit_labels=label_rec,
        find_linked_pr=_no_pr,
        pr_merge_status=_no_call,
        master_ci_status=_no_call,
        has_live_spawn=lambda _n: False,
        count_running=lambda: 0,
        spawn=spawn_worker_unused,
        has_live_thinking_spawn=lambda _n: False,
        count_running_thinking=lambda: 0,
        spawn_thinking=_no_call,
        proactive_reap=lambda: (0, 0),
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.spawned == 0
    assert report.transitioned == 1
    assert (800, "sm:selected", "sm:blocked") in report.transitions
    edit = label_rec.calls[-1]
    assert edit["add"] == ["sm:blocked"]
    assert edit["remove"] == ["sm:selected"]
    bodies = [b for _r, _n, b in recorder.posted]
    assert any(
        "from=selected to=blocked" in b
        and "without posting" in b
        and "design-ready" in b
        for b in bodies
    ), bodies


def test_selected_designer_cli_with_design_ready_transitions_to_design_review(
    state_path,
) -> None:
    """Issue #620 — if a prior ``[SM] design-ready`` from the
    designer-cli follows a ``[SM] spawn-started`` audit, the dispatcher
    must transition ``sm:selected → sm:design_review`` and NOT re-spawn
    another design-phase agent. Same orphan-recovery guarantee as
    #295's thinking-lane path, now parameterised to also recognise the
    v1 worker lane's ``[SM] spawn-started`` prefix."""
    worker_calls: list = []
    recorder = Recorder()
    label_rec = LabelRecorder()

    issues = [_make_issue(801, art_labels=("art:code",))]
    comments = [
        _audit_comment(
            "[SM] spawn-started task=#801 artifact=art:code "
            "runtime=claude-cli spawn_id=spawn-801-1778600000 "
            "ts=2026-05-13T15:21:00+00:00"
        ),
        _audit_comment(
            "[SM] design-ready note=[[2026-05-13-issue801-foo]] author=alice"
        ),
    ]

    def spawn_worker_unused(*_a, **_kw):  # pragma: no cover — must not fire
        raise AssertionError(
            "orphan-design-ready recovery did not transition; "
            "dispatcher re-spawned the design phase (loop)"
        )

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=True,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda _r: issues,
        list_comments=lambda _r, _n: comments,
        post_comment=recorder,
        edit_labels=label_rec,
        find_linked_pr=_no_pr,
        pr_merge_status=_no_call,
        master_ci_status=_no_call,
        has_live_spawn=lambda _n: False,
        count_running=lambda: 0,
        spawn=spawn_worker_unused,
        has_live_thinking_spawn=lambda _n: False,
        count_running_thinking=lambda: 0,
        spawn_thinking=_no_call,
        proactive_reap=lambda: (0, 0),
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.spawned == 0
    assert worker_calls == []
    assert report.transitioned == 1
    assert (801, "sm:selected", "sm:design_review") in report.transitions
    edit = label_rec.calls[-1]
    assert edit["add"] == ["sm:design_review"]
    assert edit["remove"] == ["sm:selected"]
    bodies = [b for _r, _n, b in recorder.posted]
    assert any(
        "from=selected to=design_review" in b
        and "orphan design-ready" in b
        and "2026-05-13-issue801-foo" in b
        for b in bodies
    ), bodies


def test_selected_designer_cli_first_pass_no_prior_audit_spawns(
    state_path,
) -> None:
    """Issue #620 — no prior ``[SM] spawn-started`` audit means this is
    a first-pass designer-cli spawn. The silent-failure guard must NOT
    short-circuit and the normal spawn path must fire; the
    spawn-dispatch-art-code transition must still swap
    sm:selected → sm:designing so the agent's ``[SM] design-ready``
    lands at the state that knows how to advance it."""
    worker_calls: list = []
    recorder = Recorder()
    label_rec = LabelRecorder()

    issues = [_make_issue(802, art_labels=("art:code",))]

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=True,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda _r: issues,
        list_comments=lambda _r, _n: [],
        post_comment=recorder,
        edit_labels=label_rec,
        find_linked_pr=_no_pr,
        pr_merge_status=_no_call,
        master_ci_status=_no_call,
        has_live_spawn=lambda _n: False,
        count_running=lambda: 0,
        spawn=_track_spawn(worker_calls),
        has_live_thinking_spawn=lambda _n: False,
        count_running_thinking=lambda: 0,
        spawn_thinking=_no_call,
        proactive_reap=lambda: (0, 0),
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.spawned == 1
    assert worker_calls == [(802, "art:code", "spawn-802-stub")]
    blocked_transitions = [
        t for t in report.transitions if t[2] == "sm:blocked"
    ]
    assert blocked_transitions == []
    # spawn-dispatch-art-code EventTransition: after a successful
    # first-pass designer-cli spawn the dispatcher swaps
    # sm:selected → sm:designing so design-ready lands at the
    # state that knows how to advance it.
    assert (802, "sm:selected", "sm:designing") in report.transitions
    edit = label_rec.calls[-1]
    assert edit["add"] == ["sm:designing"]
    assert edit["remove"] == ["sm:selected"]


def test_selected_designer_cli_silent_completion_untrusted_audit_ignored(
    state_path,
) -> None:
    """Issue #620 — a forged ``[SM] spawn-started`` from an untrusted
    author must NOT trip the silent-failure guard. Otherwise an outside
    commenter could force any sm:selected issue into sm:blocked just by
    pasting the audit prefix."""
    worker_calls: list = []
    recorder = Recorder()
    label_rec = LabelRecorder()

    issues = [_make_issue(803, art_labels=("art:code",))]
    comments = [
        _audit_comment(
            "[SM] spawn-started task=#803 artifact=art:code "
            "runtime=claude-cli spawn_id=spawn-803-forged "
            "ts=2026-05-13T15:21:00+00:00",
            author="random-drive-by",
        ),
    ]

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=True,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda _r: issues,
        list_comments=lambda _r, _n: comments,
        post_comment=recorder,
        edit_labels=label_rec,
        find_linked_pr=_no_pr,
        pr_merge_status=_no_call,
        master_ci_status=_no_call,
        has_live_spawn=lambda _n: False,
        count_running=lambda: 0,
        spawn=_track_spawn(worker_calls),
        has_live_thinking_spawn=lambda _n: False,
        count_running_thinking=lambda: 0,
        spawn_thinking=_no_call,
        proactive_reap=lambda: (0, 0),
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    # Forged audit ignored → normal first-pass spawn fires +
    # spawn-dispatch-art-code transition fires.
    assert report.spawned == 1
    assert worker_calls == [(803, "art:code", "spawn-803-stub")]
    blocked_transitions = [
        t for t in report.transitions if t[2] == "sm:blocked"
    ]
    assert blocked_transitions == []
    assert (803, "sm:selected", "sm:designing") in report.transitions


def test_designer_cli_spawn_dispatch_transitions_to_designing(state_path) -> None:
    """Issue #620 — a successful designer-cli spawn for
    (sm:selected, art:code) must atomically swap sm:selected →
    sm:designing (the ``spawn-dispatch-art-code`` EventTransition).
    Without this, design-ready arrives at sm:selected and the
    dispatcher re-spawns the design phase every poll — the 228-respawn
    loop observed on #295 (originally on the thinking lane; post-#620
    the same invariant applies to the designer-cli worker lane)."""
    worker_calls: list = []
    recorder = Recorder()
    label_rec = LabelRecorder()

    issues = [_make_issue(900, art_labels=("art:code",))]

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=True,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda _r: issues,
        list_comments=lambda _r, _n: [],
        post_comment=recorder,
        edit_labels=label_rec,
        find_linked_pr=_no_pr,
        pr_merge_status=_no_call,
        master_ci_status=_no_call,
        has_live_spawn=lambda _n: False,
        count_running=lambda: 0,
        spawn=_track_spawn(worker_calls),
        has_live_thinking_spawn=lambda _n: False,
        count_running_thinking=lambda: 0,
        spawn_thinking=_no_call,
        proactive_reap=lambda: (0, 0),
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.spawned == 1
    assert worker_calls == [(900, "art:code", "spawn-900-stub")]
    assert report.transitioned == 1
    assert (900, "sm:selected", "sm:designing") in report.transitions
    edit = label_rec.calls[-1]
    assert edit["add"] == ["sm:designing"]
    assert edit["remove"] == ["sm:selected"]
    bodies = [b for _r, _n, b in recorder.posted]
    assert any(
        "from=selected to=designing" in b
        and "spawn-dispatch-art-code" in b
        and "spawn-900-stub" in b
        for b in bodies
    ), bodies


def test_thinking_spawn_dispatch_no_transition_for_worker_persona(
    state_path,
) -> None:
    """Non-thinking spawns (art:config_change / art:experiment /
    art:research_note → worker persona) must NOT trigger the
    spawn-dispatch-art-code transition — those lanes go
    sm:selected → sm:reviewing via PR-open, not through sm:designing.
    """
    worker_calls: list = []
    recorder = Recorder()
    label_rec = LabelRecorder()

    issues = [_make_issue(901, art_labels=("art:config_change",))]

    exit_code, report = sm.run(
        repo="jcronq/alice",
        state_path=state_path,
        enable_spawn=True,
        enable_cleanup=False,
        enable_verify=False,
        list_issues=lambda _r: issues,
        list_comments=lambda _r, _n: [],
        post_comment=recorder,
        edit_labels=label_rec,
        find_linked_pr=_no_pr,
        pr_merge_status=_no_call,
        master_ci_status=_no_call,
        has_live_spawn=lambda _n: False,
        count_running=lambda: 0,
        spawn=_track_spawn(worker_calls),
        has_live_thinking_spawn=lambda _n: False,
        count_running_thinking=lambda: 0,
        spawn_thinking=_no_call,
        proactive_reap=lambda: (0, 0),
        now_iso=_frozen_now,
        log=lambda _m: None,
    )

    assert exit_code == 0
    assert report.spawned == 1
    assert worker_calls == [(901, "art:config_change", "spawn-901-stub")]
    designing_transitions = [
        t for t in report.transitions if t[2] == "sm:designing"
    ]
    assert designing_transitions == []


def test_phase2_audit_prefixes_distinct_across_personae() -> None:
    """The three spawn lanes post distinct ``[SM] *-spawn-started``
    prefixes so the comments module + viewer can disambiguate without a
    body-shape cascade. Regression for sub-issue #186's audit-comment
    contract."""
    assert sm.SPAWN_STARTED_PREFIX == "[SM] spawn-started"
    assert sm.THINKING_SPAWN_STARTED_PREFIX == "[SM] thinking-spawn-started"
    assert sm.SPEAKING_SPAWN_STARTED_PREFIX == "[SM] speaking-spawn-started"
    prefixes = {
        sm.SPAWN_STARTED_PREFIX,
        sm.THINKING_SPAWN_STARTED_PREFIX,
        sm.SPEAKING_SPAWN_STARTED_PREFIX,
    }
    assert len(prefixes) == 3
    # Neither prefix is a prefix of another (prevents accidental cascade
    # collision).
    for a in prefixes:
        for b in prefixes:
            if a is b:
                continue
            assert not a.startswith(b), f"{a!r} starts with {b!r}"
