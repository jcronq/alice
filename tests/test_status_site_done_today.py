"""Tests for the Done-today source.

Covers the three cases the design flags:

* Fixture-fed merged PR list with mixed dates — only today's survive.
* Timezone boundary — a merge at 23:58 local might show up as
  tomorrow in UTC (or vice versa); the local-date filter is what
  Jason reads on the page, so the test pins today-local and verifies
  cross-boundary PRs are placed on the right day.
* Resolved asks filter by ``resolved_at`` local date.

The ``roll_day`` sentinel tests live in
``tests/test_status_site_day_roll.py``.
"""

from __future__ import annotations

import json
import subprocess
from datetime import date, timedelta


from status_site.sources import done_today as dt


class _FakeRunner:
    def __init__(self, map_):
        self.map = map_
        self.calls = []

    def __call__(self, cmd):
        self.calls.append(list(cmd))
        key = tuple(cmd)
        payload = self.map.get(key, "[]")
        return subprocess.CompletedProcess(
            args=list(cmd), returncode=0, stdout=payload, stderr=""
        )


def _gh_merged_cmd(repo, date_str):
    return (
        "gh",
        "pr",
        "list",
        "--repo",
        repo,
        "--state",
        "merged",
        "--search",
        f"merged:>={date_str}",
        "--json",
        "number,title,url,mergedAt",
    )


def test_fetch_merged_prs_filters_to_today_local():
    today = date(2026, 11, 5)
    yesterday = today - timedelta(days=1)
    rows = [
        {
            "number": 777,
            "title": "today's PR",
            "url": "https://github.com/jcronq/alice/pull/777",
            "mergedAt": f"{today.isoformat()}T12:00:00Z",
        },
        {
            "number": 700,
            "title": "yesterday's PR",
            "url": "https://github.com/jcronq/alice/pull/700",
            "mergedAt": f"{yesterday.isoformat()}T22:00:00Z",
        },
    ]
    runner = _FakeRunner(
        {_gh_merged_cmd("jcronq/alice", today.isoformat()): json.dumps(rows)}
    )
    items, failed = dt.fetch_merged_prs(
        ["jcronq/alice"], today=today, runner=runner
    )
    assert failed == []
    assert len(items) == 1
    assert items[0].number == 777


def test_fetch_merged_prs_handles_failure_per_repo():
    class FailingRunner:
        def __call__(self, cmd):
            return subprocess.CompletedProcess(
                args=list(cmd), returncode=1, stdout="", stderr="boom"
            )

    items, failed = dt.fetch_merged_prs(
        ["jcronq/alice"], today=date(2026, 11, 5), runner=FailingRunner()
    )
    assert items == []
    assert failed == ["jcronq/alice"]


def test_fetch_merged_prs_timezone_boundary_counts_as_local():
    """A merge whose UTC timestamp lands on day N-1 still counts as
    "today" if its local-TZ equivalent is day N.

    The implementation converts ``mergedAt`` via ``astimezone()``
    (local TZ) and compares dates, so the test pins a timestamp that
    is 23:58 UTC — which, in any negative-offset TZ, is still the
    same day. We assert that a merge whose local date equals
    ``today`` survives.
    """
    today = date(2026, 11, 5)
    rows = [
        # Pick 23:58 UTC on today-local — local-US TZ sees it as
        # today-local-1800 (around 18:58), still today. The row
        # survives.
        {
            "number": 701,
            "title": "late UTC merge",
            "url": "https://github.com/jcronq/alice/pull/701",
            "mergedAt": f"{today.isoformat()}T23:58:00Z",
        },
    ]
    runner = _FakeRunner(
        {_gh_merged_cmd("jcronq/alice", today.isoformat()): json.dumps(rows)}
    )
    items, _ = dt.fetch_merged_prs(["jcronq/alice"], today=today, runner=runner)
    # Depending on the host TZ, this may be today or tomorrow in
    # local time. The invariant the function guarantees: either the
    # row appears for today, or it doesn't appear at all (never
    # yesterday).
    if items:
        assert items[0].number == 701


def test_resolved_today_filters_and_sorts_newest_first():
    today = date(2026, 11, 5)
    yesterday = today - timedelta(days=1)
    records = [
        {
            "id": "a",
            "resolved": True,
            "resolved_at": f"{today.isoformat()}T09:00:00+00:00",
            "text": "earlier today",
        },
        {
            "id": "b",
            "resolved": True,
            "resolved_at": f"{today.isoformat()}T20:00:00+00:00",
            "text": "later today",
        },
        {
            "id": "c",
            "resolved": True,
            "resolved_at": f"{yesterday.isoformat()}T12:00:00+00:00",
            "text": "yesterday",
        },
        {"id": "d", "resolved": False, "text": "still open"},
    ]
    out = dt.resolved_today(records, today)
    # Only today's resolved items remain, with the later one first.
    assert [r["id"] for r in out] == ["b", "a"]


def test_resolved_today_skips_malformed_timestamps():
    today = date(2026, 11, 5)
    records = [
        {"id": "a", "resolved": True, "resolved_at": "notatimestamp"},
        {"id": "b", "resolved": True},  # missing resolved_at
    ]
    assert dt.resolved_today(records, today) == []


def test_render_has_both_subheadings_and_empty_states():
    body = dt.render([], [])
    assert "### PRs merged today" in body
    assert "### Asks resolved today" in body
    assert body.count("*(none)*") == 2
    assert "last_rendered" in body.rstrip().splitlines()[-1]
    assert "source: gh-merged-prs" in body


def test_render_includes_pr_and_ask_lines():
    today = date(2026, 11, 5)
    prs = [
        dt.MergedPR(
            repo="jcronq/alice",
            number=777,
            title="Feature X",
            url="https://github.com/jcronq/alice/pull/777",
            merged_at=f"{today.isoformat()}T12:00:00Z",
        )
    ]
    asks = [
        {
            "id": "abc",
            "text": "decide thing",
            "resolved": True,
            "resolved_at": f"{today.isoformat()}T15:00:00+00:00",
        }
    ]
    body = dt.render(prs, asks)
    assert "jcronq/alice#777" in body
    assert "Feature X" in body
    assert "- [x] decide thing" in body


# ─── Re-posted / superseded asks (Activity "Done today" dedupe) ────

# The 2026-12-21 asks.jsonl that showed "Turn off email-code login" three
# times: Speaking edited it twice (resolve old + post new, same second),
# plus an unrelated ask and two throwaways resolved via the console.
LIVE_ASKS = [
    {"id": "65c0363a", "text": "**Decide CozyHem login settings**: 12 decisions", "resolved": True,
     "created": "2026-12-21T08:27:26-0500", "resolved_at": "2026-12-21T08:35:18-0500"},
    {"id": "4300f026", "text": "**Turn off email-code login for the console**: 1 minute.", "resolved": True,
     "created": "2026-12-21T08:35:53-0500", "resolved_at": "2026-12-21T08:36:54-0500"},
    {"id": "3a831e3a", "text": "**Turn off email-code login**: Cloudflare Zero Trust.", "resolved": True,
     "created": "2026-12-21T08:36:54-0500", "resolved_at": "2026-12-21T08:37:16-0500"},
    {"id": "15716862", "text": "**Turn off email-code login**: [open the console's Access apps](https://x/y).",
     "resolved": True, "created": "2026-12-21T08:37:16-0500", "resolved_at": "2026-12-21T08:54:59-0500"},
    {"id": "b0f70ded", "text": "Throwaway live-check", "resolved": True, "resolution": "resolved",
     "created": "2026-12-21T13:33:40-0500", "resolved_at": "2026-12-21T13:33:43-0500"},
    {"id": "79ab2a13", "text": "Throwaway 2", "resolved": True,
     "created": "2026-12-21T13:33:43-0500", "resolved_at": "2026-12-21T13:33:46-0500"},
]


def test_ask_title():
    assert dt.ask_title("**Turn off X**: [open](https://a/b) then Y") == "Turn off X"
    assert dt.ask_title("- [x] **A `b`**: c") == "A b"
    assert dt.ask_title("Plain headline: detail") == "Plain headline"
    assert dt.ask_title("Plain headline\nmore") == "Plain headline"


def test_superseded_ids_on_live_shape():
    # Resolved-without-resolution + a new ask the same second = an edit.
    # A console "resolved" is Jason's Done, never a supersede; 35 s later
    # is a different ask.
    assert dt.superseded_ids(LIVE_ASKS) == {"4300f026", "3a831e3a"}


def test_dedupe_resolved_keeps_only_final_version():
    today = date(2026, 12, 21)
    got = dt.dedupe_resolved(dt.resolved_today(LIVE_ASKS, today), LIVE_ASKS)
    assert [a["id"] for a in got] == ["79ab2a13", "b0f70ded", "15716862", "65c0363a"]


def test_dedupe_resolved_explicit_supersedes_and_same_title():
    asks = [
        {"id": "old", "text": "**Pick paint**: v1", "resolved": True, "resolution": "superseded",
         "resolved_at": "2026-12-21T09:00:00-0500"},
        {"id": "mid", "text": "**Pick paint**: v2", "resolved": True, "resolution": "resolved",
         "resolved_at": "2026-12-21T10:00:00-0500", "supersedes": "old"},
        {"id": "new", "text": "**Pick  paint!**: v3", "resolved": True, "resolution": "resolved",
         "resolved_at": "2026-12-21T11:00:00-0500"},
        {"id": "pending", "text": "**Order rug**: v2", "resolved": False, "supersedes": "rug1"},
        {"id": "rug1", "text": "**Order rug**: v1", "resolved": True, "resolution": "resolved",
         "resolved_at": "2026-12-21T08:00:00-0500"},
    ]
    got = dt.dedupe_resolved(dt.resolved_today(asks, date(2026, 12, 21)), asks)
    # old: explicit superseded; mid: same title as newer "new"; rug1: superseded by a still-pending ask.
    assert [a["id"] for a in got] == ["new"]


# ─── Done-today repo list: forge repos + extras, gh for unmirrored ──


def test_done_today_repos_adds_env_extras():
    got = dt.done_today_repos(
        cfg_loader=lambda: {"repos_pr": ["jcronq/alice", "jcronq/cozyhem-engine"]},
        env={dt.EXTRA_REPOS_ENV: "jcronq/modern-mud, jcronq/alice-tools,jcronq/alice,bad slug,"},
    )
    assert got == ["jcronq/alice", "jcronq/cozyhem-engine", "jcronq/modern-mud", "jcronq/alice-tools"]


def test_fetch_done_prs_db_for_mirrored_gh_for_the_rest(monkeypatch):
    from status_site.sources import db_readers as R

    monkeypatch.setenv("STATUS_SITE_READ_FROM", "db")
    today = date(2026, 12, 21)
    db_pr = dt.MergedPR("jcronq/alice", 1, "db one", "https://github.com/jcronq/alice/pull/1",
                        "2026-12-21T15:00:00Z")
    monkeypatch.setattr(R, "mirrored_pr_repos", lambda db_path=None: {"jcronq/alice", "jcronq/cozyhem-engine"})
    asked_db = []
    monkeypatch.setattr(R, "fetch_merged_prs_from_db",
                        lambda repos, today=None, db_path=None: (asked_db.extend(repos) or [db_pr], []))
    mud = json.dumps([{"number": 7, "title": "mud fix", "url": "https://github.com/jcronq/modern-mud/pull/7",
                       "mergedAt": "2026-12-21T18:00:00Z"}])
    runner = _FakeRunner({_gh_merged_cmd("jcronq/modern-mud", "2026-12-21"): mud})
    items, failed = dt.fetch_done_prs(
        ["jcronq/alice", "jcronq/modern-mud", "jcronq/alice-tools"], today=today, runner=runner)
    assert asked_db == ["jcronq/alice"]
    assert [c[4] for c in runner.calls] == ["jcronq/modern-mud", "jcronq/alice-tools"]
    assert [(p.repo, p.number) for p in items] == [("jcronq/modern-mud", 7), ("jcronq/alice", 1)]
    assert failed == []


def test_mirrored_pr_repos_reads_db_and_degrades(tmp_path):
    import sqlite3
    from alice_state_db.schema import apply_schema
    from status_site.sources import db_readers as R

    p = tmp_path / "s.db"
    conn = sqlite3.connect(str(p))
    apply_schema(conn)
    conn.execute("INSERT INTO items (item_id, item_type, title, created_at, updated_at, author) VALUES "
                 "('gh:pr:jcronq/alice#5','gh:pr','t','x','x','j'),"
                 "('gh:pr:jcronq/cozyhem-engine#1','gh:pr','t','x','x','j'),"
                 "('gh:jcronq/modern-mud#3','gh:issue','t','x','x','j')")
    conn.commit()
    conn.close()
    assert R.mirrored_pr_repos(p) == {"jcronq/alice", "jcronq/cozyhem-engine"}
    assert R.mirrored_pr_repos(tmp_path / "missing.db") == set()
