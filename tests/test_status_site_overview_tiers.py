"""Overview split by who owns the next action (issue #691).

Unit: ``split_by_owner`` and friends. Integration: the four new
``section.update`` payloads carry typed rows. Static: the shell's tier
order. Browser (skipped without playwright + chromium + network):
TOP is first, MIDDLE is info-only, BOTTOM renders, at light/dark and
1280/480.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from alice_forge.review_queue_renderer import DesignItem, PRItem
from status_site._sse import SectionBroadcaster
from status_site.server import (
    Config,
    OverviewPollers,
    make_server,
    section_renderers,
    thinking_queue_rows,
)
from status_site.sources import pipeline as P
from status_site.sources import pipeline_liveness as P_live

STATIC = Path(__file__).resolve().parent.parent / "src" / "status_site" / "static"
NOW = 1_800_000_000.0


def _row(n, state, age=None, repo="jcronq/alice"):
    return {"repo": repo, "number": n, "title": f"t{n}", "state": state, "age_seconds": age}


# ─── split_by_owner ────────────────────────────────────────────────


@pytest.mark.parametrize(
    "state,owner",
    [
        ("design_review", "jason"),
        ("selected", "alice"),
        ("designing", "alice"),
        ("designed", "alice"),
        ("building", "alice"),
        ("reviewing", "alice"),
        ("blocked", "alice"),
        ("something-new", "alice"),
    ],
)
def test_split_by_owner_routes_each_state(state, owner):
    out = P.split_by_owner([_row(1, state)])
    other = "alice" if owner == "jason" else "jason"
    assert [r["number"] for r in out[owner]] == [1]
    assert out[other] == []


def test_split_by_owner_mixed_and_empty():
    assert P.split_by_owner([]) == {"jason": [], "alice": []}
    rows = [_row(i, s) for i, s in enumerate(P.PIPELINE_STATES, 1)]
    out = P.split_by_owner(rows)
    assert [r["state"] for r in out["jason"]] == ["design_review"]
    assert len(out["alice"]) == len(P.PIPELINE_STATES) - 1


def test_blocks_sort_oldest_first_unknown_age_last():
    out = P.split_by_owner(
        [
            _row(1, "building", age=10),
            _row(2, "building", age=None),
            _row(3, "building", age=500),
            _row(4, "reviewing", age=500),
        ]
    )
    # tie on age → pipeline state order (building before reviewing)
    assert [r["number"] for r in out["alice"]] == [3, 4, 1, 2]


def test_age_label_seconds():
    assert P.age_label_seconds("<1h") == 1800.0
    assert P.age_label_seconds("5h") == 5 * 3600
    assert P.age_label_seconds("3d") == 3 * 86400
    assert P.age_label_seconds("") is None
    assert P.age_label_seconds("soon") is None


def test_merge_design_review_dedupes_preferring_pipeline_row():
    pipeline_rows = [_row(7, "design_review", age=100)]
    review = [
        DesignItem("jcronq/alice", 7, "dupe", "https://x/7", "1d"),
        DesignItem("jcronq/alice", 9, "extra", "https://x/9", "2d"),
    ]
    merged = P.merge_design_review(pipeline_rows, review)
    assert [(r["number"], r["age_seconds"]) for r in merged] == [(9, 2 * 86400), (7, 100)]
    assert merged[1]["title"] == "t7"
    assert merged[0]["link"] == "https://x/9"


# ─── section payloads ──────────────────────────────────────────────


def _cfg(tmp_path, **kw):
    status = tmp_path / "status"
    (status / "threads").mkdir(parents=True, exist_ok=True)
    (status / "index.md").write_text("# Overview\n")
    (status / "pages.json").write_text('[{"slug":"index","title":"Overview"}]')
    return Config(
        status_dir=status,
        surface_dir=tmp_path / "surface",
        upload_dir=tmp_path / "up",
        key="k",
        port=0,
        host="127.0.0.1",
        **kw,
    )


def _seed(cfg):
    cfg.pollers = OverviewPollers(cfg)
    cfg.pollers._set(
        "review_queue",
        {
            "design": [DesignItem("jcronq/alice", 50, "needs design look", "https://x/50", "2d")],
            "pr": [
                PRItem("jcronq/alice", 70, "new PR", "https://x/70", "<1h"),
                PRItem("jcronq/alice", 71, "old PR", "https://x/71", "3d"),
            ],
            "design_failed": [],
            "pr_failed": ["other/repo"],
        },
    )
    issues = [
        {"repo": "jcronq/alice", "number": 50, "title": "needs design look",
         "url": "https://x/50", "state": "design_review", "art": "", "updated_epoch": time.time() - 3600},
        {"repo": "jcronq/alice", "number": 60, "title": "building it",
         "url": "https://x/60", "state": "building", "art": "code", "updated_epoch": time.time() - 60},
    ]
    cfg.pollers._set("pipeline", {"issues": issues, "failed": []})
    (cfg.status_dir / "waiting-on-you.md").write_text("Call Randy about the thing")
    (cfg.status_dir / "external-todos.md").write_text("- Bambu LAN code")
    (cfg.status_dir / "known-issues.md").write_text("flaky thing")
    (cfg.status_dir / "asks.jsonl").write_text(
        json.dumps({"id": "a1", "text": "pick a color", "created": "2026-11-06T09:00:00-0500"}) + "\n"
    )


def _mark_issue_60_live(monkeypatch):
    """Since #892 an ``sm:building`` row is only in flight with a live worker
    behind it. The fixture's issue #60 has none, so hand the renderer a scan
    that shows one (this also keeps the test off the host's real ``ps``)."""
    fake_scan = P_live.LivenessScan(
        ps_output="alice 99 0.0 0.0 /usr/bin/claude --issue 60 --continue",
        worktrees=(),
        active_spawn_issues=frozenset(),
    )
    monkeypatch.setattr(
        P_live.LivenessScan, "collect",
        classmethod(lambda cls, **kw: fake_scan),
    )


def test_your_todo_payload_collects_everything_blocking_jason(tmp_path, monkeypatch):
    monkeypatch.setenv("ALICE_MIND", str(tmp_path / "nomind"))
    cfg = _cfg(tmp_path)
    _seed(cfg)
    data = section_renderers(cfg)["your_todo"]()

    # Open pull requests and designs in the pipeline are not his to do.
    assert "prs" not in data and data["reviews"] == data["design_review"] == []
    assert "https://x/" not in json.dumps(data)
    assert data["your_todo_md"] == "Call Randy about the thing"
    assert data["external_todos_md"] == "- Bambu LAN code"
    assert data["attention_reacts"] == []
    assert data["counts"]["reviews"] == 0 and data["counts"]["asks"] == 1


def test_in_flight_payload_is_alice_owned_only(tmp_path, monkeypatch):
    monkeypatch.setenv("ALICE_MIND", str(tmp_path / "nomind"))
    cfg = _cfg(tmp_path)
    _seed(cfg)
    cfg.surface_dir.mkdir()
    (cfg.surface_dir / "2026-11-06T10-00-00-one.md").write_text(
        "---\ntype: note\nsource: alice\n---\nbody\n"
    )
    _mark_issue_60_live(monkeypatch)
    data = section_renderers(cfg)["in_flight"]()
    assert [r["number"] for r in data["pipeline"]] == [60]
    assert [s["slug"] for s in data["surfaces"]] == ["one"]
    assert data["running"] == [] and data["tasks"] == []
    assert [r["number"] for r in data["prs"]] == [71, 70]  # oldest first
    # sm:design_review issue appears once even though both sources list it.
    assert [r["number"] for r in data["designs"]] == [50]
    assert data["review_failed"] == ["other/repo"]


def test_system_health_and_thinking_queue_payloads(tmp_path, monkeypatch):
    monkeypatch.setenv("ALICE_MIND", str(tmp_path / "nomind"))
    cfg = _cfg(tmp_path)
    _seed(cfg)
    (cfg.status_dir / ".thinking-queue.json").write_text(
        json.dumps(
            {
                "synced_at": time.time(),
                "items": [
                    {"number": 3, "title": "idea", "labels": [{"name": "sm:designing"}],
                     "updatedAt": "2026-11-06T10:00:00Z"},
                ],
            }
        )
    )
    r = section_renderers(cfg)
    health = r["system_health"]()
    assert health["known_issues_md"] == "flaky thing"
    assert len(health["deploy"]) == 1 and health["deploy"][0]["host"]
    assert {p["name"] for p in health["pollers"]} == {"review_queue", "pipeline"}
    tq = r["thinking_queue"]()
    assert tq["available"] and [x["number"] for x in tq["rows"]] == [3]
    assert tq["rows"][0]["phase"] == "Designing"


def test_thinking_queue_rows_unavailable_when_stale_or_missing():
    assert thinking_queue_rows(None)["available"] is False
    stale = {"synced_at": 0.0, "items": []}
    assert thinking_queue_rows(stale, now=10_000.0)["available"] is False


def test_new_sections_arrive_in_the_snapshot(tmp_path, monkeypatch):
    monkeypatch.setenv("ALICE_MIND", str(tmp_path / "nomind"))
    cfg = _cfg(tmp_path)
    _seed(cfg)
    b = SectionBroadcaster(section_renderers(cfg), tick_seconds=0.05)
    try:
        sections = b.snapshot()["sections"]
    finally:
        b.stop.set()
    for name in ("your_todo", "in_flight", "done_today", "thinking_queue", "system_health"):
        assert "markdown" in sections[name]
    # Legacy per-source sections keep serving /index.md splices.
    assert {"running_now", "waiting_on_you", "alice_queue"} <= set(sections)


def test_in_flight_surfaces_exclude_status_chat(tmp_path, monkeypatch):
    monkeypatch.setenv("ALICE_MIND", str(tmp_path / "nomind"))
    cfg = _cfg(tmp_path)
    _seed(cfg)
    cfg.surface_dir.mkdir(parents=True, exist_ok=True)
    for slug, typ in (("a-chat", "status-chat"), ("b-note", "note")):
        (cfg.surface_dir / f"{slug}.md").write_text(
            f"---\ntype: {typ}\ncreated: 2026-11-06T09:00:00-0500\n---\nhello\n"
        )
    surfaces = section_renderers(cfg)["in_flight"]()["surfaces"]
    assert "status-chat" not in {s["type"] for s in surfaces}
    assert "note" in {s["type"] for s in surfaces}


# ─── static shell ──────────────────────────────────────────────────


def test_shell_tiers_are_ordered_and_widgets_renamed():
    html = (STATIC / "index.html").read_text()
    assert "AliceQueueList" not in html
    for widget in ("YourTodoBoard", "InFlightBoard", "PipelineBoard", "FxTable", "FreshnessTile"):
        assert f"function {widget}(" in html
    order = [html.index(f'id: "{t}"') for t in ("top", "middle", "bottom", "thinking", "health")]
    assert order == sorted(order)
    assert 'sections: ["your_todo"]' in html and 'sections: ["in_flight"]' in html


def test_shell_collapses_empty_chrome_and_has_age_pill():
    html = (STATIC / "index.html").read_text()
    assert "(nothing waiting on you — 👋)" in html
    assert "function AgePill(" in html
    for cls in ("age-pill-warn", "age-pill-alert", "tier-stamp"):
        assert cls in html
    assert "(none)" not in html
    assert "deploy info unavailable" in html
    for gone in ('your_todo: "Your TODO"', "Alice's active work\"", 'done_today: "Done today"'):
        assert gone not in html


# ─── browser ───────────────────────────────────────────────────────

KEY = "tier-key"


@pytest.fixture
def served(tmp_path, monkeypatch):
    monkeypatch.setenv("ALICE_MIND", str(tmp_path / "nomind"))
    cfg = _cfg(tmp_path, sse_tick_seconds=0.2)
    cfg.key = KEY
    _seed(cfg)
    _mark_issue_60_live(monkeypatch)
    # A section that reports a problem opens itself (#769): no queue file, or a
    # host where the deployed commit can't be read (it looks at the live checkout).
    monkeypatch.setattr("status_site.server.deploy_status", lambda: {
        "host": "test", "sha": "abc1234", "subject": "x", "committed": ""})
    (cfg.status_dir / ".thinking-queue.json").write_text(
        json.dumps({"synced_at": time.time(), "items": []})
    )
    srv = make_server(cfg)
    cfg.broadcaster = SectionBroadcaster(section_renderers(cfg), tick_seconds=0.2)
    cfg.broadcaster.start()
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    cfg.broadcaster.stop.set()
    srv.shutdown()
    srv.server_close()


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("width", [1280, 480])
def test_overview_tiers_render_in_browser(served, scheme, width):
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as pw:
        try:
            browser = pw.chromium.launch()
        except Exception as e:  # noqa: BLE001 - no browser installed
            pytest.skip(f"chromium unavailable: {e}")
        ctx = browser.new_context(viewport={"width": width, "height": 900}, color_scheme=scheme)
        pg = ctx.new_page()
        try:
            pg.goto(f"{served}/?k={KEY}&theme={scheme}", wait_until="domcontentloaded")
            pg.wait_for_selector('[data-tier="top"] [data-board="your-todo"]', timeout=15000)
        except Exception as e:  # noqa: BLE001 - esm.sh unreachable
            browser.close()
            pytest.skip(f"shell did not load (offline?): {e}")
        pg.wait_for_selector('[data-tier="middle"] [data-board="in-flight"]')
        pg.wait_for_selector('[data-tier="bottom"] [data-section="done_today"]')

        tops = pg.evaluate(
            """() => ['top','middle','bottom','thinking','health'].map(id =>
                 document.querySelector(`[data-tier="${id}"]`).getBoundingClientRect().top)"""
        )
        assert tops == sorted(tops) and len(set(tops)) == 5

        # TOP: asks and external TODOs present and open, none of the agents' PRs.
        top_text = pg.inner_text('[data-tier="top"]')
        for needle in ("pick a color", "Call Randy", "Bambu LAN code"):
            assert needle in top_text
        for needle in ("new PR", "old PR", "needs design look"):
            assert needle not in top_text
            assert needle in pg.inner_text('[data-tier="middle"]')
        assert pg.locator('[data-tier="top"] details:not([open])').count() == 0

        # MIDDLE is info-only: nothing Jason can press, except the arrow that
        # unfolds a pipeline row's history (#848), one for issue #60.
        controls = pg.locator('[data-tier="middle"] button, [data-tier="middle"] input')
        assert [c.get_attribute("aria-label") for c in controls.all()] == ["expand history"]
        assert "building it" in pg.inner_text('[data-tier="middle"]')

        # Asides are collapsed disclosures.
        for tid in ("thinking", "health"):
            assert pg.get_attribute(f'[data-tier="{tid}"]', "open") is None
        browser.close()


def test_bg_workers_land_in_in_flight_and_done_today(tmp_path, monkeypatch):
    """Speaking's in-process workers (inner/state/workers.json) ride along
    in the snapshot: running → in_flight.workers, finished today →
    done_today.workers, and they count toward the in-flight total."""
    monkeypatch.delenv("ALICE_STATE_DB_PATH", raising=False)
    monkeypatch.delenv("ALICE_WORKERS_FILE", raising=False)
    mind = tmp_path / "mind"
    (mind / "inner" / "state").mkdir(parents=True)
    now = time.time()
    (mind / "inner" / "state" / "workers.json").write_text(json.dumps({"version": 1, "workers": [
        {"handle": "bg-run", "description": "Fix Activity tab", "status": "running", "started_at": now - 60},
        {"handle": "bg-done", "description": "Ship MUD fix", "status": "finished", "outcome": "done",
         "started_at": now - 120, "finished_at": now - 5,
         "pr_urls": ["https://github.com/jcronq/modern-mud/pull/3"]},
    ]}))
    monkeypatch.setenv("ALICE_MIND", str(mind))
    monkeypatch.setattr(P_live.LivenessScan, "collect", classmethod(
        lambda cls, **kw: P_live.LivenessScan(ps_output="", worktrees=(), active_spawn_issues=frozenset())))
    cfg = _cfg(tmp_path)
    r = section_renderers(cfg)
    inf = r["in_flight"]()
    assert [w["handle"] for w in inf["workers"]] == ["bg-run"]
    assert inf["markdown"] == "1 in flight"
    assert inf == r["in_flight"]()  # tick-stable: no per-second churn
    done = r["done_today"]()["workers"]
    assert [w["handle"] for w in done] == ["bg-done"]
    assert done[0]["prs"][0]["label"] == "modern-mud#3"
