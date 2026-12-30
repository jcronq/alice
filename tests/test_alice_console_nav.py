"""alice-console primary nav: Tasks / Activity read the status-site snapshot."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "apps/alice-console"))
from backend import nav  # noqa: E402

SNAP = {"type": "snapshot", "ts": "2026-12-20T21:00:00-05:00", "sections": {
    "your_todo": {
        "your_todo_cards": [
            {"id": "task-1113", "title": "Pull dead drive", "kind": "woy", "detailsExcerpt": "sdb", "when": "3d"},
            {"id": "ask-7", "title": "An ask", "kind": "ask"},
        ],
        "your_todo_md": "- [ ] **Pull dead drive**: sdb\n- **Review changes: nursery**: vault write\n  more detail\n",
        "external_todos_md": "- **Renew passport**: by March",
        "reviews": [{"slug": "new-map", "title": "Look at the new map", "summary": "Redrawn.", "link": "http://site/?p=review-new-map"}],
        "design_review": [{"slug": "new-map", "title": "Look at the new map", "link": "http://site/?p=review-new-map"}],
    },
    "in_flight": {
        "running": [{"task_id": "task-1201", "title": "ship nav", "state": "active", "agent_count": 2, "elapsed": "5m"}],
        "pipeline": [{"repo": "jcronq/alice", "number": 858, "title": "overview vanishes", "state": "reviewing"}],
        "surfaces": [{"label": "status reply", "type": "status-reply", "age_seconds": 60}],
    },
    "blocked": {"rows": [{"repo": "jcronq/alice", "number": 350, "title": "signal view", "state": "blocked",
                          "blocked_reason": "worker vanished"}]},
    "done_today": {"prs": [{"title": "voice off", "link": "https://x/1034"}], "asks_resolved": [{"text": "pick paint"}]},
}}


def test_bullets_folds_continuations_and_skips_non_bullets():
    got = nav.bullets("# head\n- [ ] **A**: one\n  two\n- plain\n- **B** x\n*footer*")
    assert got == [{"title": "A", "detail": "one two"}, {"title": "B", "detail": "x"}]


def test_tasks_view_dedupes_cards_against_markdown():
    v = nav.tasks_view(SNAP)
    assert [w["id"] for w in v["waiting"]] == ["task-1113", "ask-7"]
    # Asks are actionable too (Done → resolve, Snooze → snooze).
    assert v["waiting"][0]["actionable"] and v["waiting"][1]["actionable"]
    assert [n["title"] for n in v["notes"]] == ["Review changes: nursery", "Renew passport"]
    assert v["notes"][0]["detail"] == "vault write more detail"
    assert [(r["slug"], r["summary"]) for r in v["reviews"]] == [("new-map", "Redrawn.")]
    assert v["count"] == 5


def test_activity_view_and_disjoint_from_tasks():
    a = nav.activity_view(SNAP)
    assert a["running"][0]["agents"] == 2 and a["surfaces"][0]["type"] == "status-reply"
    assert a["blocked"][0]["reason"] == "worker vanished"
    assert [d["title"] for d in a["done_today"]] == ["voice off", "pick paint"]
    assert a["live"] == 3
    t = nav.tasks_view(SNAP)
    t_titles = {x["title"] for x in t["waiting"] + t["notes"] + t["reviews"]}
    assert not t_titles & {x["title"] for x in a["running"] + a["pipeline"] + a["blocked"]}


def test_empty_snapshot_is_safe():
    assert nav.tasks_view({"sections": {}})["count"] == 0
    assert nav.activity_view({})["live"] == 0


@pytest.fixture
def client(monkeypatch, tmp_path):
    calls: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/events":
            if req.url.params.get("k") != "k1":
                return httpx.Response(403, json={"error": "bad key"})
            calls.append({"path": "events"})
            return httpx.Response(200, text=": hi\n\ndata: " + json.dumps(SNAP) + "\n\n")
        if req.url.path == "/api/woy/action":
            calls.append(json.loads(req.content))
            return httpx.Response(200, json={"ok": True})
        if req.url.path.startswith("/api/todos/"):
            calls.append({"path": req.url.path, **json.loads(req.content)})
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404)

    real = httpx.AsyncClient
    monkeypatch.setattr(nav.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    key = {"v": "k1"}
    app = FastAPI()
    app.include_router(nav.build_router(lambda: {"u": "jason"}, tmp_path, "http://status", lambda: key["v"]))
    c = TestClient(app)
    c.calls, c.key = calls, key  # type: ignore[attr-defined]
    return c


def test_tasks_endpoint_reads_snapshot_and_caches(client):
    assert client.get("/api/nav/tasks").json()["count"] == 5
    assert client.get("/api/nav/activity").json()["live"] == 3
    assert sum(1 for c in client.calls if c.get("path") == "events") == 1


def test_unavailable_when_key_wrong_or_missing(client):
    client.key["v"] = "nope"
    d = client.get("/api/nav/tasks").json()
    assert d["available"] is False and "403" in d["reason"]
    client.key["v"] = ""
    assert client.get("/api/nav/activity").json()["available"] is False


def test_task_action_proxies_with_key(client):
    r = client.post("/api/nav/task-action", json={"task_id": "task-1113", "action": "done"})
    assert r.status_code == 200
    assert client.calls[-1] == {"key": "k1", "action": "task-close", "task_id": "task-1113"}
    client.post("/api/nav/task-action", json={"task_id": "task-1113", "action": "snooze"})
    assert client.calls[-1]["action"] == "task-snooze"


@pytest.mark.parametrize("body", [{"task_id": "../x", "action": "done"}, {"task_id": "task-1113", "action": "rm"}])
def test_task_action_rejects_bad_input(client, body):
    assert client.post("/api/nav/task-action", json=body).status_code == 400


def test_task_action_on_ask_resolves_and_snoozes(client):
    r = client.post("/api/nav/task-action", json={"task_id": "15716862", "action": "done", "kind": "ask"})
    assert r.status_code == 200
    assert client.calls[-1] == {"path": "/api/todos/15716862/resolve", "key": "k1", "resolution": "resolved"}
    client.post("/api/nav/task-action", json={"task_id": "15716862", "action": "snooze", "kind": "ask"})
    assert client.calls[-1] == {"path": "/api/todos/15716862/snooze", "key": "k1"}
    assert client.post("/api/nav/task-action", json={"task_id": "../x", "action": "done", "kind": "ask"}).status_code == 400


def test_tasks_view_passes_ask_links_http_only():
    snap = {"sections": {"your_todo": {"your_todo_cards": [{
        "id": "a1", "kind": "ask", "title": "Turn off login", "detailsExcerpt": "1. a\n2. b",
        "links": [{"label": "Open", "url": "https://x.test/a"}, {"label": "bad", "url": "javascript:x"},
                  {"url": "https://y.test"}],
    }]}}}
    [w] = nav.tasks_view(snap)["waiting"]
    assert w["links"] == [{"label": "Open", "url": "https://x.test/a"}, {"label": "Open →", "url": "https://y.test"}]
    assert w["detail"] == "1. a\n2. b"


@pytest.fixture
def asset_client(monkeypatch, tmp_path):
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.url.path)
        if req.url.path == "/assets/style-bible/rooms/inn.webp":
            return httpx.Response(200, content=b"RIFFWEBP", headers={"content-type": "text/html"})
        return httpx.Response(404)

    real = httpx.AsyncClient
    monkeypatch.setattr(nav.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    app = FastAPI()
    app.include_router(nav.build_router(lambda: {"u": "jason"}, tmp_path, "http://status", lambda: "k1"))
    c = TestClient(app)
    c.seen = seen  # type: ignore[attr-defined]
    return c


def test_asset_proxy_serves_status_site_images_as_images(asset_client):
    r = asset_client.get("/api/nav/asset/style-bible/rooms/inn.webp")
    assert r.status_code == 200 and r.content == b"RIFFWEBP"
    assert r.headers["content-type"] == "image/webp"  # type from the extension, never upstream's
    assert asset_client.get("/api/nav/asset/style-bible/rooms/missing.webp").status_code == 404


@pytest.mark.parametrize("path", ["x.svg", "x.html", "a/../b.webp", ".x.webp", "a/b/c/d/e.webp"])
def test_asset_proxy_rejects_non_images_and_traversal(asset_client, path):
    assert asset_client.get(f"/api/nav/asset/{path}").status_code in (400, 404)
    assert not [p for p in asset_client.seen if not p.endswith(".webp") or ".." in p]


# ─── Speaking's background workers (in_flight.workers / done_today.workers) ───

WSNAP = {"type": "snapshot", "ts": "t", "sections": {
    "your_todo": {"your_todo_cards": [{"id": "task-9", "title": "Approve the deck", "kind": "woy", "when": "2h"}]},
    "in_flight": {
        "workers": [{"handle": "bg-aaa", "title": "Fix Activity tab", "started_at": 1000.0, "steers": 2}],
        "running": [], "pipeline": [], "surfaces": [],
    },
    "done_today": {
        "workers": [{"handle": "bg-bbb", "title": "Cozyhem fix", "outcome": "done", "finished_at": 900.0,
                     "duration_seconds": 600,
                     "prs": [{"url": "https://github.com/jcronq/cozyhem-engine/pull/77",
                              "label": "cozyhem-engine#77", "repo": "jcronq/cozyhem-engine"},
                             {"url": "javascript:alert(1)", "label": "x"}]}],
        "prs": [{"title": "dup", "link": "https://github.com/jcronq/cozyhem-engine/pull/77"},
                {"title": "other", "link": "https://github.com/jcronq/alice/pull/5"}],
    },
}}


def test_activity_view_includes_background_workers():
    a = nav.activity_view(WSNAP, now=1300.0)
    assert a["workers"] == [{"handle": "bg-aaa", "title": "Fix Activity tab", "started_at": 1000.0,
                             "steers": 2, "age_seconds": 300,
                             "last_active_at": None, "progress": [], "asked": []}]
    assert a["live"] == 1  # badge counts running workers
    dw = a["done_workers"][0]
    assert dw["outcome"] == "done" and [p["url"] for p in dw["prs"]] == [
        "https://github.com/jcronq/cozyhem-engine/pull/77"]
    # A PR the worker already links isn't listed twice.
    assert [d["title"] for d in a["done_today"]] == ["other"]
    assert a["waiting"] == [{"id": "task-9", "title": "Approve the deck", "kind": "woy", "when": "2h"}]


def test_activity_view_tolerates_garbage_workers():
    snap = {"sections": {"in_flight": {"workers": ["x", {"started_at": "nan?"}]},
                         "done_today": {"workers": [None, {"prs": "nope"}]}}}
    a = nav.activity_view(snap)
    assert a["live"] == 1 and a["workers"][0]["age_seconds"] is None
    assert a["done_workers"][0]["prs"] == []


# ─── Done-today asks: compact title + dedupe; stale pipeline rows ───

EMAIL_ASK = ("**Turn off email-code login**: [open the console's Access apps]"
             "(https://one.dash.cloudflare.com/abc/access/apps), then alice-console; untick One-time PIN.")


@pytest.mark.parametrize("text,title", [
    (EMAIL_ASK, "Turn off email-code login"),
    ("- [x] **Approve the deck**: by Friday", "Approve the deck"),
    ("**[Read the doc](https://x/y)**: soon", "Read the doc"),
    ("Pick paint: blue or green", "Pick paint"),
    ("Throwaway 2 for #1058", "Throwaway 2 for #1058"),
    ("\n\n  **Multi**: line\n1. step", "Multi"),
    ("", ""),
])
def test_ask_title_extracts_plain_verb_title(text, title):
    assert nav.ask_title(text) == title


def test_done_asks_compact_and_deduped():
    raw = [
        {"id": "c", "text": EMAIL_ASK, "md": EMAIL_ASK},
        {"id": "b", "text": "**Turn off email-code login**: Cloudflare Zero Trust, then Login methods."},
        {"id": "a", "text": "**Turn off Email-Code login!**: old wording"},
        {"id": "t", "text": "Throwaway 2", "md": "Throwaway 2"},
        "garbage", None,
    ]
    got = nav.done_asks(raw)
    assert [(d["id"], d["title"]) for d in got] == [("c", "Turn off email-code login"), ("t", "Throwaway 2")]
    assert got[0]["kind"] == "ask" and got[0]["md"] == EMAIL_ASK  # full text for tap-to-expand
    assert got[1]["md"] == ""  # nothing more to show than the title
    assert "](" not in got[0]["title"] and "**" not in got[0]["title"]


DAY = 86400


@pytest.mark.parametrize("row,inflight,stale", [
    ({"age_seconds": 44 * DAY, "reason": "worker vanished — no live signal found"}, False, True),
    ({"age_seconds": 2 * DAY, "reason": "worker vanished — no live signal found"}, False, False),
    ({"age_seconds": 44 * DAY, "reason": ""}, False, False),       # genuinely blocked: stays
    ({"age_seconds": 43 * DAY, "reason": ""}, True, True),         # "reviewing", nothing for 6 weeks
    ({"age_seconds": 3 * DAY, "reason": ""}, True, False),
    ({"age_seconds": None, "reason": "worker vanished"}, False, False),
])
def test_stale_reason(row, inflight, stale):
    assert bool(nav.stale_reason(row, inflight)) is stale


def test_activity_view_moves_stale_rows_to_stale_group():
    snap = {"sections": {
        "in_flight": {"pipeline": [
            {"repo": "jcronq/alice", "number": 858, "title": "old review", "state": "reviewing", "age_seconds": 43 * DAY},
            {"repo": "jcronq/alice", "number": 900, "title": "fresh", "state": "building", "age_seconds": 600},
        ]},
        "blocked": {"rows": [
            {"repo": "jcronq/alice", "number": 853, "title": "gh_poll", "state": "reviewing",
             "age_seconds": 44 * DAY, "blocked_reason": "worker vanished — no live signal found"},
            {"repo": "jcronq/alice", "number": 350, "title": "signal view", "state": "blocked", "age_seconds": 45 * DAY},
        ]},
        "done_today": {"asks_resolved": [{"id": "x", "text": EMAIL_ASK}]},
    }}
    a = nav.activity_view(snap)
    assert [p["number"] for p in a["pipeline"]] == [900]
    assert [p["number"] for p in a["blocked"]] == [350]
    assert [p["number"] for p in a["stale"]] == [858, 853]
    assert "worker vanished" in a["stale"][1]["stale_reason"] and "44d" in a["stale"][1]["stale_reason"]
    assert a["live"] == 1
    assert a["done_today"][0]["title"] == "Turn off email-code login"


# ─── Review pages in the Pages menu ───

ITEMS = [{"slug": f"old-{n}", "title": f"Old {n}", "state": "approved", "at": 1000 - n} for n in range(7)]
ITEMS.insert(3, {"slug": "new-map", "title": "Look at the new map", "state": "waiting", "at": 998})


@pytest.fixture
def pages_client(monkeypatch, tmp_path):
    site = {"items": httpx.Response(200, json={"items": ITEMS + [{"slug": "../x"}, "junk"]}), "asked": []}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/pages.json":
            if site.get("down"):
                raise httpx.ConnectError("down")
            return httpx.Response(200, json=[{"slug": "engine", "title": "Engine"}])
        site["asked"].append(req.url.params.get("k"))
        if isinstance(site["items"], Exception):
            raise site["items"]
        return site["items"]

    real = httpx.AsyncClient
    monkeypatch.setattr(nav.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    who = {"role": "owner", "p": "jason"}
    app = FastAPI()
    app.include_router(nav.build_router(lambda: who, tmp_path, "http://status", lambda: site.get("key", "k1")))
    c = TestClient(app)
    c.site, c.who = site, who  # type: ignore[attr-defined]
    return c


def test_pages_carry_the_reviews_but_not_all_old_ones(pages_client):
    d = pages_client.get("/api/nav/pages").json()
    assert [p["slug"] for p in d["pages"]] == ["engine"]
    assert [r["slug"] for r in d["reviews"]["waiting"]] == ["new-map"]
    assert [r["slug"] for r in d["reviews"]["done"]] == [f"old-{n}" for n in range(5)]
    assert d["reviews"]["done_total"] == 7
    assert len(pages_client.get("/api/nav/pages?done=25").json()["reviews"]["done"]) == 7
    assert pages_client.get("/api/nav/pages?done=-3").json()["reviews"]["done"] == []
    assert pages_client.site["asked"] == ["k1"] * 3


@pytest.mark.parametrize("answer, reviews", [
    (httpx.Response(404, json={"error": "not found"}), nav.NO_REVIEWS),   # an older status site
    (httpx.Response(500), None),
    (httpx.Response(200, text="<html>"), None),
    (httpx.ReadTimeout("slow"), None),
])
def test_pages_work_without_the_review_list(pages_client, answer, reviews):
    pages_client.site["items"] = answer
    d = pages_client.get("/api/nav/pages").json()
    assert [p["slug"] for p in d["pages"]] == ["engine"] and d["reviews"] == reviews


def test_pages_without_a_key_or_a_status_site(pages_client):
    pages_client.site["key"] = ""
    assert pages_client.get("/api/nav/pages").json()["reviews"] == nav.NO_REVIEWS
    assert pages_client.site["asked"] == []
    pages_client.site["down"] = True
    d = pages_client.get("/api/nav/pages").json()
    assert (d["pages"], d["reviews"], d["error"]) == ([], nav.NO_REVIEWS, "status site unreachable")


def test_reviews_are_not_even_fetched_for_anybody_else(pages_client):
    pages_client.who.update(role="household", p="sam")
    r = pages_client.get("/api/nav/pages")
    assert r.json()["reviews"] == nav.NO_REVIEWS and "new map" not in r.text
    assert pages_client.site["asked"] == []


# ─── the iPhone app's menu ───

def test_app_menu_counts_each_thing_once(client):
    d, tasks = client.get("/api/nav/app").json(), client.get("/api/nav/tasks").json()
    n = {m["id"]: m["count"] for m in d["menu"]}
    assert d["known"] and n["tasks"] + n["pages"] == tasks["count"] and n["pages"] == len(tasks["reviews"])
    assert [m["path"] for m in d["menu"]][:4] == ["/#chat", "/#tasks", "/#activity", "/#pages"]
    assert {m["count"] for m in nav.app_menu({"chat", "tasks", "pages"}, None)["menu"]} == {0}


def test_app_menu_lists_a_view_once_the_console_has_it():
    ids = lambda panels, viewer="": [m["id"] for m in nav.app_menu(panels, None, viewer)["menu"]]  # noqa: E731
    assert ids({"chat"}) == ["chat"] and ids({"chat", "secrets"}) == ["chat", "secrets"]
    d = nav.app_menu({"chat", "tasks", "secrets", "pages", "config", "account"}, None, "sam")
    assert [m["id"] for m in d["menu"] + d["settings"]] == ["chat", "tasks", "account"]


def test_the_owner_finds_his_secrets_in_the_app(client):
    """The page came separately; the app takes its list from here."""
    assert "secrets" in [m["id"] for m in client.get("/api/nav/app").json()["menu"]]
