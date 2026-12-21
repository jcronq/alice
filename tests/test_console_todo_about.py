"""Ask Alice about a todo: console → status site → Speaking's surface.

The browser sends only ``about: {kind, id, title}``. alice-console looks
the item up in the sender's OWN Tasks list (backend/nav.py) and forwards
``about: {kind, id, title, excerpt, text}``; the status site stores
``about`` (no full text) on the chat row and writes the item into the
``status-chat`` surface (``about:`` frontmatter + "Jason is asking about
todo <id>: <title>" + the full text). Katie can only reference items
marked ``for: katie``.
"""
from __future__ import annotations

import importlib
import json
import time

import pytest

from tests import test_alice_console_principals as _cp
from tests import test_status_site_chat as _sc

# Shared fixtures (aliased, not imported by name: keeps ruff F811 quiet).
home, fake_site, site = _cp.home, _cp.fake_site, _sc.site
main, JASON_PW, _client, _katie_session, _login = (
    _cp.main, _cp.JASON_PW, _cp._client, _cp._katie_session, _cp._login)
KEY, post, surfaces = _sc.KEY, _sc.post, _sc.surfaces

nav = importlib.import_module("backend.nav")
ss = importlib.import_module("status_site.server")

TASK_BODY = "The garage door sensor keeps dropping off Zigbee.\nReplace the battery or move the router."
SNAP = {
    "type": "snapshot", "ts": "2026-12-21T18:00:00Z",
    "sections": {"your_todo": {
        "your_todo_cards": [
            {"id": "task-0042", "kind": "woy", "title": "Check the garage sensor",
             "detailsExcerpt": TASK_BODY, "when": "2h"},
            {"id": "ask-7f3a", "kind": "ask", "title": "Approve the **lawn** invoice",
             "detailsExcerpt": "1. Open the PDF\n2. Say yes or no"},
            {"id": "task-0050", "kind": "woy", "title": "Pick the nursery nightlight colour",
             "detailsExcerpt": "Warm amber or dim red?", "for": "katie"},
        ],
        "your_todo_md": "- **Jason-only note**: private", "prs": [{"title": "PR x", "link": ""}],
    }},
}


@pytest.fixture
def snap():
    cache = main._NAV_ROUTER.snapshot_cache
    old = dict(cache)
    cache.update(at=time.monotonic() + 3600, snap=json.loads(json.dumps(SNAP)))
    yield cache
    cache.clear()
    cache.update(old)


# ─── nav: lookup + scoping ───────────────────────────────────────────


def test_resolve_about_owner_and_kinds():
    t = nav.resolve_about(SNAP, "woy", "task-0042")
    assert t["kind"] == "task" and t["id"] == "task-0042" and t["title"] == "Check the garage sensor"
    assert t["text"] == f"Check the garage sensor\n\n{TASK_BODY}"
    assert t["excerpt"].startswith("The garage door sensor keeps dropping off Zigbee. Replace")
    assert nav.resolve_about(SNAP, "task", "task-0042")["id"] == "task-0042"     # "task" == woy
    assert nav.resolve_about(SNAP, "ask", "ask-7f3a")["kind"] == "ask"
    assert nav.resolve_about(SNAP, "ask", "task-0042") is None                  # kind must match
    assert nav.resolve_about(SNAP, "woy", "task-9999") is None
    assert nav.resolve_about(SNAP, "bogus", "task-0042") is None


def test_household_sees_and_references_only_her_items():
    assert nav.viewer_of({"role": "owner", "p": "jason"}) == ""
    assert nav.viewer_of({"role": "household", "p": "katie"}) == "katie"
    assert nav.viewer_of({}) == ""
    assert nav.resolve_about(SNAP, "woy", "task-0042", "katie") is None
    assert nav.resolve_about(SNAP, "woy", "task-0050", "katie")["title"].startswith("Pick the nursery")
    v = nav.tasks_view(SNAP, "katie")
    assert [w["id"] for w in v["waiting"]] == ["task-0050"] and v["notes"] == [] and v["reviews"] == []
    assert len(nav.tasks_view(SNAP)["waiting"]) == 3


def test_status_site_cards_carry_for():
    from status_site.sources import waiting_on_you, woy_tasks
    rows = woy_tasks.build_card_rows([{"task_id": "task-0050", "title": "x", "for": "katie",
                                       "created_epoch": time.time()}], now=time.time())
    assert rows[0]["for"] == "katie"
    assert "for" not in woy_tasks.build_card_rows([{"task_id": "task-1", "title": "y"}], now=time.time())[0]
    asks = waiting_on_you.build_card_rows([{"id": "a1", "text": "Do the thing", "for": "Katie",
                                            "created": "2026-12-21T10:00:00Z"}])
    assert asks[0]["for"] == "katie"


# ─── console: resolves server-side, forwards to the status site ──────


def test_console_forwards_resolved_about(home, fake_site, snap):
    c = _client()
    _login(c, "jason", JASON_PW)
    r = c.post("/api/chat", json={"text": "what's the fix here?", "client_id": "c1",
                                  "about": {"kind": "task", "id": "task-0042", "title": "SPOOFED"}})
    assert r.status_code == 200, r.text
    body = fake_site.calls[-1][2]
    assert body["about"]["title"] == "Check the garage sensor"          # server's title, not the browser's
    assert body["about"]["text"].endswith("move the router.") and body["about"]["kind"] == "task"
    # Junk / no reference: the message still goes, without ``about``.
    c.post("/api/chat", json={"text": "plain", "about": {"kind": "x", "id": "../etc"}})
    assert "about" not in fake_site.calls[-1][2]


def test_console_owner_keeps_reference_to_finished_item(home, fake_site, snap):
    c = _client()
    _login(c, "jason", JASON_PW)
    c.post("/api/chat", json={"text": "did this land?", "about": {"kind": "woy", "id": "task-0001",
                                                                   "title": "Old thing"}})
    a = fake_site.calls[-1][2]["about"]
    assert a["id"] == "task-0001" and a["title"] == "Old thing" and a["text"] == main.ABOUT_GONE_NOTE


def test_katie_can_only_reference_her_own(home, fake_site, snap):
    c = _katie_session(home)
    c.post("/api/chat", json={"text": "amber please", "about": {"kind": "task", "id": "task-0050"}})
    body = fake_site.calls[-1][2]
    assert body["thread"] == "katie" and body["about"]["id"] == "task-0050"
    c.post("/api/chat", json={"text": "what about this", "about": {"kind": "task", "id": "task-0042",
                                                                     "title": "Check the garage sensor"}})
    assert "about" not in fake_site.calls[-1][2]                          # Jason's item: dropped
    # Her Tasks list = her items; Done/Snooze only on hers.
    tasks = c.get("/api/nav/tasks").json()
    assert [w["id"] for w in tasks["waiting"]] == ["task-0050"] and tasks["notes"] == []
    r = c.post("/api/nav/task-action", json={"task_id": "task-0042", "action": "done", "kind": "woy"})
    assert r.status_code == 404
    assert c.get("/api/nav/activity").status_code == 403


def test_podman_prompt_carries_about():
    p = main._podman_prompt("what now?", None, about={"kind": "task", "id": "task-0042",
                                                     "title": "Check the garage sensor", "text": TASK_BODY})
    assert p.startswith("(Asking about todo task-0042: Check the garage sensor — The garage door")
    assert p.endswith("what now?")
    assert main.about_row({"kind": "task", "id": "t", "title": "T", "excerpt": "", "text": "long"}) == \
        {"kind": "task", "id": "t", "title": "T"}


# ─── status site: row + surface ──────────────────────────────────────


def _about(**kw):
    return {"kind": "task", "id": "task-0042", "title": "Check the garage sensor",
            "excerpt": "The garage door sensor keeps dropping off Zigbee.", "text":
            f"Check the garage sensor\n\n{TASK_BODY}", **kw}


def test_chat_about_validation():
    a, text = ss.chat_about(_about())
    assert a == {"kind": "task", "id": "task-0042", "title": "Check the garage sensor",
                 "excerpt": "The garage door sensor keeps dropping off Zigbee."}
    assert text.endswith("move the router.")
    assert ss.chat_about(json.dumps(_about()))[0]["id"] == "task-0042"     # multipart: JSON string
    for bad in (None, "", "{", [], {"kind": "woy", "id": "task-1"}, {"kind": "task", "id": "../x"},
                {"kind": "task", "id": ""}):
        assert ss.chat_about(bad) == (None, "")
    assert ss.chat_about({"kind": "ask", "id": "a1", "title": "x" * 500})[0]["title"] == "x" * 200


def test_surface_and_row_jason(site):
    cfg, port = site
    st, _ = post(port, {"key": KEY, "text": "what's the fix here?", "about": _about()})
    assert st == 200
    (doc,) = [s.read_text() for s in surfaces(cfg)]
    fm, body = doc.split("---\n")[1], doc.split("---\n", 2)[2]
    about_line = next(ln for ln in fm.splitlines() if ln.startswith("about: "))
    assert json.loads(about_line[len("about: "):]) == {"kind": "task", "id": "task-0042",
                                                     "title": "Check the garage sensor"}
    assert "Jason is asking about todo task-0042: Check the garage sensor\n" in body
    assert "  Replace the battery or move the router.\n" in body
    assert body.index("is asking about") < body.index("His new message:") < body.index("what's the fix here?")
    row = json.loads(cfg.chat_log_for(None).read_text().splitlines()[-1])
    assert row["about"] == {"kind": "task", "id": "task-0042", "title": "Check the garage sensor",
                            "excerpt": "The garage door sensor keeps dropping off Zigbee."}
    assert "text" not in row["about"]


def test_surface_katie_thread_and_ask_kind(site):
    cfg, port = site
    post(port, {"key": KEY, "text": "amber", "thread": "katie",
                "about": {"kind": "ask", "id": "a-1", "title": "Nightlight colour", "text": "Warm or red?"}})
    (doc,) = [s.read_text() for s in surfaces(cfg)]
    assert "chat_thread: katie" in doc and 'about: {"kind": "ask", "id": "a-1"' in doc
    assert "Katie is asking about waiting-on-you ask a-1: Nightlight colour" in doc
    assert json.loads(cfg.chat_log_for("katie").read_text().splitlines()[-1])["about"]["id"] == "a-1"


def test_no_about_no_change(site):
    cfg, port = site
    post(port, {"key": KEY, "text": "hi", "about": "garbage"})
    (doc,) = [s.read_text() for s in surfaces(cfg)]
    assert "about:" not in doc and "is asking about" not in doc
    assert "about" not in json.loads(cfg.chat_log_for(None).read_text().splitlines()[-1])


def test_end_to_end_console_payload_into_surface(home, fake_site, snap, site):
    """The exact JSON the console forwards → status site → surface file."""
    c = _client()
    _login(c, "jason", JASON_PW)
    c.post("/api/chat", json={"text": "how do I fix it?", "about": {"kind": "task", "id": "task-0042"}})
    payload = dict(fake_site.calls[-1][2])
    cfg, port = site
    payload["key"] = KEY
    assert post(port, payload)[0] == 200
    (doc,) = [s.read_text() for s in surfaces(cfg)]
    assert "Jason is asking about todo task-0042: Check the garage sensor" in doc
    assert "The garage door sensor keeps dropping off Zigbee." in doc and "how do I fix it?" in doc


def test_multipart_send_carries_about(home, fake_site, snap, tmp_path, monkeypatch):
    """A send with an attachment goes multipart; ``about`` rides as JSON."""
    monkeypatch.setattr(main, "CHAT_ATTACH_DIR", tmp_path / "att")
    c = _client()
    _login(c, "jason", JASON_PW)
    r = c.post("/api/chat", data={"text": "photo of it", "about": json.dumps({"kind": "task", "id": "task-0042"})},
               files=[("attachments", ("s.txt", b"hello", "text/plain"))])
    assert r.status_code == 200, r.text
    data = fake_site.calls[-1][2]
    assert json.loads(data["about"])["title"] == "Check the garage sensor"
    # …and the status site's multipart handler reads the field.
    assert ss.chat_about(data["about"])[0]["id"] == "task-0042"
