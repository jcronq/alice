"""Tests for the gh-state mirror — deferred state write/read/cleanup paths.

These are the regression tests for #253: the dispatcher kept re-surfacing
issues that Speaking had already deferred because there was no write or
read path for ``type: deferred`` and the cleanup loop would have killed
manually-created ones. The tests below pin all three fixes.

The ``dispatched-in-flight`` tests pin the equivalent write/read/cleanup
contract introduced by [[2026-05-19-dispatched-inflight-write-path]] —
Speaking writes a record at worker-spawn time so Thinking's dispatcher
can skip the race window before a branch / PR exists.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from alice_forge import gh_state_mirror


@pytest.fixture
def gh_state_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect the module-level GH_STATE_DIR / LOG_FILE under tmp_path."""
    state_dir = tmp_path / "gh-state"
    state_dir.mkdir(parents=True)
    log_file = tmp_path / "inner" / "state" / "gh-state-mirror.log"
    monkeypatch.setattr(gh_state_mirror, "GH_STATE_DIR", state_dir)
    monkeypatch.setattr(gh_state_mirror, "LOG_FILE", log_file)
    return state_dir


# ─── write_deferred ───────────────────────────────────────────────────


def test_write_deferred_produces_correct_frontmatter(gh_state_dir: Path) -> None:
    path = gh_state_mirror.write_deferred(
        "jcronq/alice",
        247,
        reason="router module not on master yet",
        deferred_by="speaking",
        title="Router cost tracking is broken",
    )
    assert path.exists()
    text = path.read_text()
    # Frontmatter shape — every documented field present.
    assert text.startswith("---\n")
    assert "type: deferred\n" in text
    assert "issue_number: 247\n" in text
    assert "repo: jcronq/alice\n" in text
    assert 'reason: "router module not on master yet"\n' in text
    assert "deferred_by: speaking\n" in text
    assert "deferred_at:" in text
    assert "updated_at:" in text
    assert "slug: gh-state-jcronq/alice-247\n" in text
    assert "tags: [gh-state]\n" in text
    assert "note_type: gh-state\n" in text
    # Heading + body.
    assert "# jcronq/alice#247 — Router cost tracking is broken\n" in text
    assert "Deferred. router module not on master yet.\n" in text


def test_write_deferred_without_title_omits_title_suffix(gh_state_dir: Path) -> None:
    path = gh_state_mirror.write_deferred(
        "jcronq/alice",
        99,
        reason="needs design",
        deferred_by="thinking",
    )
    text = path.read_text()
    assert "title: jcronq/alice#99\n" in text
    assert "# jcronq/alice#99\n" in text


def test_write_deferred_escapes_quotes_in_reason(gh_state_dir: Path) -> None:
    path = gh_state_mirror.write_deferred(
        "jcronq/alice",
        100,
        reason='waiting on "router" rebase',
        deferred_by="speaking",
    )
    text = path.read_text()
    # YAML stays parseable — the embedded quotes are escaped, not raw.
    assert 'reason: "waiting on \\"router\\" rebase"\n' in text


def test_write_deferred_is_idempotent_overwrite(gh_state_dir: Path) -> None:
    """Writing twice updates the file in place — no orphan tempfiles left."""
    gh_state_mirror.write_deferred("jcronq/alice", 247, "first reason", "speaking")
    gh_state_mirror.write_deferred("jcronq/alice", 247, "second reason", "thinking")
    note = gh_state_dir / "jcronq/alice-247.md"
    assert note.exists()
    text = note.read_text()
    assert 'reason: "second reason"\n' in text
    assert "deferred_by: thinking\n" in text
    # No tempfile detritus from the atomic-write rename.
    leftovers = [p for p in gh_state_dir.iterdir() if p.suffix == ".tmp"]
    assert leftovers == []


# ─── read_state / is_deferred ─────────────────────────────────────────


def test_read_state_returns_none_when_missing(gh_state_dir: Path) -> None:
    assert gh_state_mirror.read_state("jcronq/alice", 999) is None
    assert gh_state_mirror.is_deferred("jcronq/alice", 999) is False


def test_read_state_parses_deferred_frontmatter(gh_state_dir: Path) -> None:
    gh_state_mirror.write_deferred(
        "jcronq/alice",
        247,
        reason="router module not on master",
        deferred_by="speaking",
        title="Router cost tracking",
    )
    state = gh_state_mirror.read_state("jcronq/alice", 247)
    assert state is not None
    assert state["type"] == "deferred"
    assert state["reason"] == "router module not on master"
    assert state["deferred_by"] == "speaking"
    assert state["issue_number"] == "247"
    assert gh_state_mirror.is_deferred("jcronq/alice", 247) is True


def test_is_deferred_true(gh_state_dir: Path) -> None:
    """``is_deferred`` returns True for a freshly-written deferred note.

    Direct coverage of the predicate the dispatcher's EC-7 guard
    (issue #297) consults at the top of its per-issue loop.
    """
    gh_state_mirror.write_deferred(
        "jcronq/alice", 247, reason="blocked", deferred_by="speaking"
    )
    assert gh_state_mirror.is_deferred("jcronq/alice", 247) is True


def test_is_deferred_false_for_pr(gh_state_dir: Path) -> None:
    """``is_deferred`` returns False for a mirror-written ``type: pr`` note.

    Only the operator's explicit deferral counts. An open PR is the
    mirror's normal in-flight signal and must not be treated as a
    dispatcher skip — otherwise the verify / sweep paths never fire.
    """
    gh_state_mirror.write_note_atomic(
        "jcronq/alice",
        500,
        {
            "_type": "pr",
            "state": "open",
            "merged": False,
            "isDraft": False,
            "baseRefName": "master",
            "title": "open PR",
            "createdAt": "2026-05-19T00:00:00Z",
            "updatedAt": "2026-05-19T00:00:00Z",
        },
    )
    assert gh_state_mirror.is_deferred("jcronq/alice", 500) is False


def test_is_deferred_false_for_missing(gh_state_dir: Path) -> None:
    """``is_deferred`` returns False when no gh-state note exists for the issue."""
    assert gh_state_mirror.is_deferred("jcronq/alice", 9999) is False


def test_read_state_parses_existing_issue_note(gh_state_dir: Path) -> None:
    gh_state_mirror.write_note_atomic(
        "jcronq/alice",
        300,
        {
            "_type": "issue",
            "state": "open",
            "title": "demo issue",
            "createdAt": "2026-05-19T00:00:00Z",
            "updatedAt": "2026-05-19T00:00:00Z",
        },
    )
    state = gh_state_mirror.read_state("jcronq/alice", 300)
    assert state is not None
    assert state["type"] == "issue"
    assert state["state"] == "open"
    assert gh_state_mirror.is_deferred("jcronq/alice", 300) is False


# ─── cleanup loop ─────────────────────────────────────────────────────


def _fake_gh_list_empty(*args: str) -> str:
    """gh stub that returns an empty JSON list for both issue and pr list."""
    return "[]"


def test_cleanup_preserves_deferred_when_no_open_issues(
    gh_state_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Even though no issue is open on the GitHub side, the deferred note
    must survive a cleanup pass. Before the fix, the cleanup loop's
    `type: issue` / `type: pr` filter would silently skip it — but the
    explicit guard guarantees future refactors don't accidentally enable
    a delete path.
    """
    # Seed a deferred note for an issue that GitHub will report as "not open".
    gh_state_mirror.write_deferred(
        "jcronq/alice",
        247,
        reason="router module not on master",
        deferred_by="speaking",
    )
    note = gh_state_dir / "jcronq/alice-247.md"
    assert note.exists()

    # Also seed a stale `type: issue` note for the same repo — it should be deleted.
    stale = gh_state_dir / "jcronq/alice-9999.md"
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_text(
        "---\n"
        "slug: gh-state-jcronq/alice-9999\n"
        "type: issue\n"
        "state: open\n"
        "---\n\n"
        "# stale issue\n"
    )

    # gh CLI returns empty lists → all live notes look "closed".
    # Restrict REPOS so we don't try to call the real gh for cozyhem-engine.
    monkeypatch.setattr(gh_state_mirror, "REPOS", ["jcronq/alice"])
    monkeypatch.setattr(gh_state_mirror, "gh", _fake_gh_list_empty)

    gh_state_mirror.main()

    assert note.exists(), "deferred note must survive cleanup"
    assert not stale.exists(), "stale type:issue note must be removed"
    # Re-read content to confirm we didn't accidentally rewrite it.
    text = note.read_text()
    assert "type: deferred\n" in text


def test_cleanup_skips_deferred_explicitly(
    gh_state_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The new guard — `if "type: deferred" in content: continue` —
    fires before the `type: issue` / `type: pr` branches. Confirm the
    guard short-circuits even when an attacker forges both markers
    in the same file (defense-in-depth)."""
    forged = gh_state_dir / "jcronq/alice-555.md"
    forged.parent.mkdir(parents=True, exist_ok=True)
    forged.write_text(
        "---\n"
        "slug: gh-state-jcronq/alice-555\n"
        "type: deferred\n"
        "type: issue\n"          # forged second key — guard should still win
        "state: open\n"
        "---\n\n"
        "# forged\n"
    )

    monkeypatch.setattr(gh_state_mirror, "REPOS", ["jcronq/alice"])
    monkeypatch.setattr(gh_state_mirror, "gh", _fake_gh_list_empty)

    gh_state_mirror.main()
    assert forged.exists()


# ─── dispatcher read-path integration ─────────────────────────────────


def test_dispatcher_read_path_skip_when_deferred(gh_state_dir: Path) -> None:
    """Models the thinking-side dispatcher's pre-surface check:
    before writing a dispatch surface for `<repo>#<N>`, call
    ``is_deferred(repo, N)``. Iff False, write the surface.
    """
    repo, number = "jcronq/alice", 247
    # No state yet → dispatcher would proceed.
    assert gh_state_mirror.is_deferred(repo, number) is False

    # Speaking defers the issue.
    gh_state_mirror.write_deferred(repo, number, "blocked on router", "speaking")

    # Next dispatcher cycle hits the gate and skips.
    assert gh_state_mirror.is_deferred(repo, number) is True


def test_dispatcher_proceeds_when_only_open_issue_state(gh_state_dir: Path) -> None:
    """An open `type: issue` note (mirror-written) must not be treated as
    deferred — the dispatcher should fall through to writing a surface."""
    gh_state_mirror.write_note_atomic(
        "jcronq/alice",
        300,
        {
            "_type": "issue",
            "state": "open",
            "title": "fresh",
            "createdAt": "2026-05-19T00:00:00Z",
            "updatedAt": "2026-05-19T00:00:00Z",
        },
    )
    assert gh_state_mirror.is_deferred("jcronq/alice", 300) is False


# ─── write_dispatched_inflight ────────────────────────────────────────


def test_write_dispatched_inflight_produces_correct_frontmatter(
    gh_state_dir: Path,
) -> None:
    path = gh_state_mirror.write_dispatched_inflight(
        "jcronq/alice",
        260,
        worker_id="bg-bdd502eaf9ef",
        title="CozyHemEventSubscriber",
    )
    assert path.exists()
    text = path.read_text()
    assert text.startswith("---\n")
    assert "type: dispatched-in-flight\n" in text
    assert "issue_number: 260\n" in text
    assert "repo: jcronq/alice\n" in text
    assert "worker_id: bg-bdd502eaf9ef\n" in text
    assert "created:" in text
    assert "updated:" in text
    assert "slug: gh-state-jcronq/alice-260\n" in text
    assert "tags: [gh-state]\n" in text
    assert "note_type: gh-state\n" in text
    assert "# jcronq/alice#260 — CozyHemEventSubscriber\n" in text
    assert "Dispatched-in-flight. Worker `bg-bdd502eaf9ef`." in text


def test_write_dispatched_inflight_without_title_omits_title_suffix(
    gh_state_dir: Path,
) -> None:
    path = gh_state_mirror.write_dispatched_inflight(
        "jcronq/alice", 99, worker_id="bg-test"
    )
    text = path.read_text()
    assert "title: jcronq/alice#99\n" in text
    assert "# jcronq/alice#99\n" in text


def test_write_dispatched_inflight_is_idempotent_overwrite(gh_state_dir: Path) -> None:
    """Writing twice updates the file in place — no orphan tempfiles left."""
    gh_state_mirror.write_dispatched_inflight("jcronq/alice", 260, "bg-first")
    gh_state_mirror.write_dispatched_inflight("jcronq/alice", 260, "bg-second")
    note = gh_state_dir / "jcronq/alice-260.md"
    assert note.exists()
    text = note.read_text()
    assert "worker_id: bg-second\n" in text
    assert "worker_id: bg-first\n" not in text
    leftovers = [p for p in gh_state_dir.iterdir() if p.suffix == ".tmp"]
    assert leftovers == []


# ─── is_dispatched_inflight ───────────────────────────────────────────


def test_is_dispatched_inflight_returns_false_when_missing(gh_state_dir: Path) -> None:
    assert gh_state_mirror.is_dispatched_inflight("jcronq/alice", 999) is False


def test_is_dispatched_inflight_true_after_write(gh_state_dir: Path) -> None:
    gh_state_mirror.write_dispatched_inflight("jcronq/alice", 260, "bg-x", "title")
    assert gh_state_mirror.is_dispatched_inflight("jcronq/alice", 260) is True


def test_is_dispatched_inflight_false_for_deferred_note(gh_state_dir: Path) -> None:
    gh_state_mirror.write_deferred("jcronq/alice", 247, "blocked", "speaking")
    assert gh_state_mirror.is_dispatched_inflight("jcronq/alice", 247) is False
    assert gh_state_mirror.is_deferred("jcronq/alice", 247) is True


def test_is_dispatched_inflight_false_for_open_issue_note(gh_state_dir: Path) -> None:
    gh_state_mirror.write_note_atomic(
        "jcronq/alice",
        300,
        {
            "_type": "issue",
            "state": "open",
            "title": "fresh",
            "createdAt": "2026-05-19T00:00:00Z",
            "updatedAt": "2026-05-19T00:00:00Z",
        },
    )
    assert gh_state_mirror.is_dispatched_inflight("jcronq/alice", 300) is False


# ─── cleanup: dispatched-in-flight timeout + preservation ─────────────


def _write_dispatched_inflight_with_created(
    gh_state_dir: Path, repo: str, number: int, worker_id: str, created: datetime
) -> Path:
    """Helper: write a dispatched-inflight note with an explicit ``created``
    timestamp so cleanup-pass timeout tests can plant aged records."""
    note_path = gh_state_dir / f"{repo}-{number}.md"
    note_path.parent.mkdir(parents=True, exist_ok=True)
    created_iso = created.isoformat()
    note_path.write_text(
        "---\n"
        f"slug: gh-state-{repo}-{number}\n"
        f"title: {repo}#{number}\n"
        "tags: [gh-state]\n"
        "note_type: gh-state\n"
        f"repo: {repo}\n"
        f"number: {number}\n"
        "type: dispatched-in-flight\n"
        f"issue_number: {number}\n"
        f"worker_id: {worker_id}\n"
        f'created: "{created_iso}"\n'
        f'updated: "{created_iso}"\n'
        "---\n\n"
        f"# {repo}#{number}\n\n"
        f"Dispatched-in-flight. Worker `{worker_id}`.\n"
    )
    return note_path


def test_cleanup_removes_stale_dispatched_inflight(
    gh_state_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dispatched-inflight note older than the timeout window must be removed."""
    stale = _write_dispatched_inflight_with_created(
        gh_state_dir,
        "jcronq/alice",
        260,
        "bg-stuck",
        created=datetime.now(timezone.utc)
        - timedelta(hours=gh_state_mirror.DISPATCHED_INFLIGHT_TIMEOUT_HOURS + 1),
    )
    assert stale.exists()

    monkeypatch.setattr(gh_state_mirror, "REPOS", ["jcronq/alice"])
    monkeypatch.setattr(gh_state_mirror, "gh", _fake_gh_list_empty)

    gh_state_mirror.main()

    assert not stale.exists()


def test_cleanup_preserves_fresh_dispatched_inflight(
    gh_state_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A recent dispatched-inflight note must survive both the timeout
    pass and the open-issues comparison (no GitHub-side counterpart)."""
    fresh = _write_dispatched_inflight_with_created(
        gh_state_dir,
        "jcronq/alice",
        260,
        "bg-inflight",
        created=datetime.now(timezone.utc) - timedelta(minutes=5),
    )
    assert fresh.exists()

    monkeypatch.setattr(gh_state_mirror, "REPOS", ["jcronq/alice"])
    monkeypatch.setattr(gh_state_mirror, "gh", _fake_gh_list_empty)

    gh_state_mirror.main()

    assert fresh.exists()
    text = fresh.read_text()
    assert "type: dispatched-in-flight\n" in text
    assert "worker_id: bg-inflight\n" in text


def test_cleanup_removes_malformed_created_timestamp(
    gh_state_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dispatched-inflight note with an unparseable ``created`` field is
    treated as expired — otherwise a malformed timestamp would wedge the
    dispatcher forever."""
    note = gh_state_dir / "jcronq/alice-260.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text(
        "---\n"
        "slug: gh-state-jcronq/alice-260\n"
        "type: dispatched-in-flight\n"
        "issue_number: 260\n"
        "worker_id: bg-broken\n"
        'created: "not-a-real-timestamp"\n'
        "---\n\n"
        "# jcronq/alice#260\n"
    )

    monkeypatch.setattr(gh_state_mirror, "REPOS", ["jcronq/alice"])
    monkeypatch.setattr(gh_state_mirror, "gh", _fake_gh_list_empty)

    gh_state_mirror.main()

    assert not note.exists()


def test_dispatcher_read_path_skip_when_dispatched_inflight(
    gh_state_dir: Path,
) -> None:
    """Models the thinking-side dispatcher's pre-surface check:
    before writing a dispatch surface for ``<repo>#<N>``, call
    :func:`is_dispatched_inflight`. If True, let-pass."""
    repo, number = "jcronq/alice", 260
    assert gh_state_mirror.is_dispatched_inflight(repo, number) is False
    gh_state_mirror.write_dispatched_inflight(repo, number, "bg-xyz")
    assert gh_state_mirror.is_dispatched_inflight(repo, number) is True


# ─── PR merged-field parsing (gh CLI mergedAt migration) ──────────────
#
# The gh CLI deprecated and removed the `merged` boolean field on
# `pr list --json`; the replacement is `mergedAt` — None when the PR
# isn't merged, an ISO timestamp when it is. The parser now derives
# our internal `merged` boolean from `mergedAt is not None`. These
# tests pin both branches so a future gh CLI shape regression is loud.


def test_write_note_atomic_pr_merged_true_when_mergedAt_present(
    gh_state_dir: Path,
) -> None:
    """gh returns ``mergedAt`` as an ISO timestamp once a PR is merged.
    The mirror must record ``merged: true`` in the frontmatter."""
    gh_state_mirror.write_note_atomic(
        "jcronq/alice",
        501,
        {
            "_type": "pr",
            "state": "closed",
            "mergedAt": "2026-01-01T00:00:00Z",
            "isDraft": False,
            "baseRefName": "master",
            "title": "merged PR",
            "createdAt": "2025-12-31T00:00:00Z",
            "updatedAt": "2026-01-01T00:00:00Z",
        },
    )
    note = gh_state_dir / "jcronq/alice-501.md"
    assert note.exists()
    text = note.read_text()
    assert "merged: true\n" in text
    assert "Merged: true." in text


def test_write_note_atomic_pr_merged_false_when_mergedAt_none(
    gh_state_dir: Path,
) -> None:
    """gh returns ``mergedAt: null`` for an open / unmerged PR. The
    mirror must record ``merged: false`` in the frontmatter."""
    gh_state_mirror.write_note_atomic(
        "jcronq/alice",
        502,
        {
            "_type": "pr",
            "state": "open",
            "mergedAt": None,
            "isDraft": False,
            "baseRefName": "master",
            "title": "open PR",
            "createdAt": "2026-05-19T00:00:00Z",
            "updatedAt": "2026-05-19T00:00:00Z",
        },
    )
    note = gh_state_dir / "jcronq/alice-502.md"
    assert note.exists()
    text = note.read_text()
    assert "merged: false\n" in text
    assert "Merged: false." in text


# ─── a whole run ──────────────────────────────────────────────────────


def _github(monkeypatch: pytest.MonkeyPatch, issues: dict[str, list[int]]) -> None:
    import json

    def gh(*args: str) -> str:
        repo = args[args.index("--repo") + 1]
        rows = issues.get(repo, []) if args[0] == "issue" else []
        return json.dumps([{"number": n, "title": f"Issue {n}", "state": "OPEN"} for n in rows])

    monkeypatch.setattr(gh_state_mirror, "gh", gh)
    monkeypatch.setattr(gh_state_mirror, "REPOS", list(issues))


def test_a_run_keeps_a_hold_on_an_open_issue(gh_state_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gh_state_mirror.write_deferred("o/r", 7, "needs a decision", "speaking")
    _github(monkeypatch, {"o/r": [7, 8]})
    gh_state_mirror.main()
    assert gh_state_mirror.is_deferred("o/r", 7)
    assert gh_state_mirror.read_state("o/r", 8)["type"] == "issue"


def test_a_run_keeps_a_fresh_in_flight_note(gh_state_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gh_state_mirror.write_dispatched_inflight("o/r", 7, "bg-1")
    _github(monkeypatch, {"o/r": [7]})
    gh_state_mirror.main()
    assert gh_state_mirror.is_dispatched_inflight("o/r", 7)


def test_an_expired_in_flight_note_does_not_break_the_next_repo(
    gh_state_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = gh_state_mirror.write_dispatched_inflight("o/a", 7, "bg-1")
    old = (datetime.now(timezone.utc) - timedelta(hours=9)).isoformat()
    path.write_text("\n".join(f'created: "{old}"' if x.startswith("created:") else x for x in path.read_text().split("\n")))
    _github(monkeypatch, {"o/a": [7], "o/b": [1]})
    gh_state_mirror.main()
    assert not path.exists()
    assert gh_state_mirror.read_state("o/b", 1)["type"] == "issue"
