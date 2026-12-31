"""alice-console Web Push (backend/push.py): subscription store + ownership,
visibility gate, 30 s coalescing (newest wins), 404/410 pruning, the chat
watcher, payload previews, VAPID key handling and the routes.

All delivery goes through a fake sender: no network, no real push service.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import stat
import sys
from pathlib import Path

import pytest

_CONSOLE_DIR = Path(__file__).resolve().parents[1] / "apps" / "alice-console"
sys.path.insert(0, str(_CONSOLE_DIR))

pytest.importorskip("fastapi")
push = pytest.importorskip("backend.push")
main = pytest.importorskip("backend.main")
from fastapi.testclient import TestClient  # noqa: E402

APPLE = "https://web.push.apple.com/QGuQyavXutnMH"
FCM = "https://fcm.googleapis.com/fcm/send/abc:def"
KEYS = {
    "p256dh": "BNcRdreALRFXTkOOUHK1EtK2wtaz5Ry4YfYCA_0QTpQtUbVlUls0VJXg7A8u-Ts1XbjhazAkj7I99e8QcYP7DkM",
    "auth": "tBHItJI5svbpez7KI4CCXg",
}


def sub(endpoint: str = APPLE) -> dict:
    return {"endpoint": endpoint, "keys": dict(KEYS)}


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


class FakeSender:
    def __init__(self, status: int = 201) -> None:
        self.status = status
        self.sent: list[tuple[str, dict]] = []

    async def __call__(self, s: dict, data: str, vapid: dict) -> int:
        self.sent.append((s["endpoint"], json.loads(data)))
        return self.status


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def store(tmp_path):
    return push.SubscriptionStore(lambda: tmp_path / "push-subscriptions.json")


def make_notifier(store, clock, sender=None):
    presence = push.Presence(clock=clock)
    n = push.Notifier(
        store=store,
        presence=presence,
        sender=sender or FakeSender(),
        vapid=lambda: {"private_pem": "x", "public_key": "y"},
        clock=clock,
    )
    return n, presence


def alice(i: int, text: str | None = None) -> dict:
    return {
        "id": f"r{i}",
        "from": "alice",
        "at": f"2026-12-21T10:00:{i:02d}+00:00",
        "text": text or f"reply {i}",
    }


# ─── store CRUD + ownership ──────────────────────────────────────────


def test_upsert_list_and_file_mode(store, tmp_path):
    rec = store.upsert("jason", sub(), "iPhone · home-screen app")
    assert rec["user"] == "jason" and rec["label"] == "iPhone · home-screen app"
    assert rec["created"] and rec["last_ok"] is None and rec["keys"] == KEYS
    assert [s["id"] for s in store.for_user("jason")] == [rec["id"]]
    assert store.for_user("katie") == []
    mode = stat.S_IMODE((tmp_path / "push-subscriptions.json").stat().st_mode)
    assert mode == 0o600


def test_resubscribe_same_endpoint_replaces_not_duplicates(store):
    a = store.upsert("jason", sub(), "first")
    b = store.upsert("jason", sub(), "second")
    assert a["id"] == b["id"] and a["created"] == b["created"]
    assert [s["label"] for s in store.all()] == ["second"]


def test_ownership_delete_only_own(store):
    mine = store.upsert("jason", sub(APPLE), "mine")
    theirs = store.upsert("katie", sub(FCM), "theirs")
    assert store.delete("jason", theirs["id"]) is False
    assert store.delete_endpoint("jason", FCM) is False
    assert {s["id"] for s in store.all()} == {mine["id"], theirs["id"]}
    assert store.delete("jason", mine["id"]) is True
    assert [s["user"] for s in store.all()] == ["katie"]


def test_same_device_other_user_takes_over_with_new_id(store):
    a = store.upsert("jason", sub(), "x")
    b = store.upsert("katie", sub(), "x")
    assert b["id"] != a["id"] and [s["user"] for s in store.all()] == ["katie"]


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://web.push.apple.com/x",  # not https
        "https://evil.example.com/push",  # not a push service (SSRF guard)
        "https://web.push.apple.com.evil.com/x",
        "https://user:pw@fcm.googleapis.com/x",
        "https://127.0.0.1/x",
        "",
    ],
)
def test_rejects_non_push_endpoints(store, endpoint):
    with pytest.raises(ValueError):
        store.upsert("jason", sub(endpoint), "x")


def test_rejects_bad_keys(store):
    with pytest.raises(ValueError):
        store.upsert(
            "jason", {"endpoint": APPLE, "keys": {"p256dh": "", "auth": "x"}}, "x"
        )
    with pytest.raises(ValueError):
        store.upsert("jason", {"endpoint": APPLE}, "x")
    with pytest.raises(ValueError):
        store.upsert("jason", "nope", "x")


def test_device_cap(store, monkeypatch):
    monkeypatch.setattr(push, "MAX_SUBS_PER_USER", 2)
    store.upsert("jason", sub(APPLE + "1"), "a")
    store.upsert("jason", sub(APPLE + "2"), "b")
    with pytest.raises(ValueError):
        store.upsert("jason", sub(APPLE + "3"), "c")


def test_public_view_has_no_keys(store):
    v = push.public_view(store.upsert("jason", sub(), "x"))
    assert "keys" not in v and "user" not in v and v["service"] == "web.push.apple.com"


# ─── visibility gate ─────────────────────────────────────────────────


def test_presence_visible_hidden_and_ttl():
    clock = Clock()
    p = push.Presence(ttl=40, clock=clock)
    assert not p.watching("jason")
    p.report("jason", "tab1", True)
    assert p.watching("jason") and not p.watching("katie")
    p.report("jason", "tab1", False)
    assert not p.watching("jason")
    p.report("jason", "tab2", True)
    clock.t += 41  # no heartbeat: the tab is gone (iOS froze it)
    assert not p.watching("jason")


def test_any_visible_tab_suppresses_push(store):
    clock = Clock()
    n, presence = make_notifier(store, clock)
    store.upsert("jason", sub(), "phone")
    presence.report("jason", "desktop-tab", True)
    presence.report("jason", "phone-app", False)
    run(n.on_alice_row(alice(1)))
    assert n.sender.sent == []
    presence.report("jason", "desktop-tab", False)
    run(n.on_alice_row(alice(2)))
    assert [p["msg_id"] for _, p in n.sender.sent] == ["r2"]


def test_gate_is_per_user(store):
    clock = Clock()
    n, presence = make_notifier(store, clock)
    store.upsert("jason", sub(APPLE), "j")
    store.upsert("katie", sub(FCM), "k")
    presence.report("jason", "t", True)
    run(n.on_alice_row(alice(1)))
    assert [ep for ep, _ in n.sender.sent] == [FCM]


# ─── coalescing ──────────────────────────────────────────────────────


def test_burst_coalesces_newest_wins(store):
    clock = Clock()
    n, _ = make_notifier(store, clock)
    store.upsert("jason", sub(), "phone")
    run(n.on_alice_row(alice(1)))  # first: immediate
    clock.t += 5
    run(n.on_alice_row(alice(2)))
    clock.t += 5
    run(n.on_alice_row(alice(3)))
    run(n.tick())
    assert [p["msg_id"] for _, p in n.sender.sent] == ["r1"]
    clock.t += 19.9  # window = 30 s from the first send
    run(n.tick())
    assert len(n.sender.sent) == 1
    clock.t += 0.2
    run(n.tick())
    assert [p["msg_id"] for _, p in n.sender.sent] == ["r1", "r3"]  # r2 superseded
    run(n.tick())
    assert len(n.sender.sent) == 2


def test_window_is_per_device(store):
    clock = Clock()
    n, _ = make_notifier(store, clock)
    store.upsert("jason", sub(APPLE), "phone")
    run(n.on_alice_row(alice(1)))
    store.upsert("jason", sub(FCM), "laptop")  # new device: its own window
    clock.t += 3
    run(n.on_alice_row(alice(2)))
    assert [(ep, p["msg_id"]) for ep, p in n.sender.sent] == [
        (APPLE, "r1"),
        (FCM, "r2"),
    ]


def test_pending_dropped_if_he_looks_before_window_ends(store):
    clock = Clock()
    n, presence = make_notifier(store, clock)
    store.upsert("jason", sub(), "phone")
    run(n.on_alice_row(alice(1)))
    clock.t += 2
    run(n.on_alice_row(alice(2)))
    presence.report("jason", "tab", True)
    clock.t += 30
    run(n.tick())
    assert [p["msg_id"] for _, p in n.sender.sent] == ["r1"]


def test_after_quiet_window_next_reply_is_immediate(store):
    clock = Clock()
    n, _ = make_notifier(store, clock)
    store.upsert("jason", sub(), "phone")
    run(n.on_alice_row(alice(1)))
    clock.t += 31
    run(n.on_alice_row(alice(2)))
    assert [p["msg_id"] for _, p in n.sender.sent] == ["r1", "r2"]


# ─── pruning + delivery bookkeeping ──────────────────────────────────


@pytest.mark.parametrize("status", [404, 410])
def test_dead_subscription_pruned(store, status):
    clock = Clock()
    n, _ = make_notifier(store, clock, FakeSender(status))
    store.upsert("jason", sub(APPLE), "dead")
    store.upsert("jason", sub(FCM), "alive")
    n.sender = FakeSender(status)

    async def by_endpoint(s, data, vapid):
        return status if s["endpoint"] == APPLE else 201

    n.sender = by_endpoint
    run(n.on_alice_row(alice(1)))
    left = store.all()
    assert [s["endpoint"] for s in left] == [FCM] and left[0]["last_ok"]


def test_other_errors_keep_subscription(store):
    clock = Clock()
    n, _ = make_notifier(store, clock, FakeSender(500))
    store.upsert("jason", sub(), "x")
    run(n.on_alice_row(alice(1)))

    async def boom(*a):
        raise OSError("network down")

    n.sender = boom
    clock.t += 31
    run(n.on_alice_row(alice(2)))
    assert len(store.all()) == 1 and store.all()[0]["last_ok"] is None


def test_send_test_bypasses_gate_and_window(store):
    clock = Clock()
    n, presence = make_notifier(store, clock)
    rec = store.upsert("jason", sub(), "x")
    run(n.on_alice_row(alice(1)))
    presence.report("jason", "tab", True)
    assert run(n.send_test(rec)) == 201
    assert len(n.sender.sent) == 2 and n.sender.sent[1][1]["title"] == "Alice"


# ─── watcher + payload ───────────────────────────────────────────────


def test_watcher_seeds_then_reports_only_new_alice_rows():
    w = push.Watcher()
    hist = [alice(1), {"id": "j1", "from": "jason", "text": "hi"}, alice(2)]
    assert w.feed(hist) == []  # first snapshot: existing history, no push
    hist2 = hist + [
        {"id": "j2", "from": "jason", "text": "?"},
        {
            "from": "alice",
            "variant": "working",
            "turn_id": "t",
            "active": True,
            "steps": [],
            "text": "Working",
        },
        alice(3),
    ]
    assert [r["id"] for r in w.feed(hist2)] == ["r3"]
    assert w.feed(hist2) == []  # same snapshot again: nothing new
    reacted = [{**r, "reactions": {"👍": [{"from": "alice", "at": "t"}]}} for r in hist2]
    assert w.feed(reacted) == []  # a reaction is no message: no alert
    w.reset()
    assert w.feed(hist2 + [alice(4)]) == []  # re-armed: seeds again


def test_watch_loop_end_to_end(store):
    clock = Clock()
    n, _ = make_notifier(store, clock)
    snapshots = [[alice(1)], [alice(1), alice(2)]]
    calls = {"n": 0}

    async def fetch():
        i = min(calls["n"], len(snapshots) - 1)
        calls["n"] += 1
        return snapshots[i]

    async def go():
        t = asyncio.create_task(push.watch_loop(n, store, fetch, interval=0.01))
        await asyncio.sleep(0.05)  # no subscriptions: never polls
        assert calls["n"] == 0
        store.upsert("jason", sub(), "phone")
        await asyncio.sleep(0.1)
        t.cancel()

    run(go())
    assert [p["msg_id"] for _, p in n.sender.sent] == ["r2"]


def test_is_alice_reply_filters():
    assert push.is_alice_reply(alice(1))
    assert push.is_alice_reply(
        {"from": "alice", "text": "", "attachments": [{"name": "a.png"}]}
    )
    for bad in (
        {"from": "jason", "text": "x"},
        {"from": "alice", "text": "  "},
        {"from": "alice", "text": "x", "draft": True},
        {"from": "alice", "text": "x", "deleted": True},
        {"from": "alice", "text": "Working…", "variant": "trace"},
        None,
    ):
        assert not push.is_alice_reply(bad)


def test_preview_plain_text_truncated():
    row = {
        "text": "## Done\n\n**Bold** and _it_ with `code` and [a link](https://x.y).\n\n```py\nprint(1)\n```\n- item <b>x</b>"
    }
    p = push.preview(row)
    assert p == "Done Bold and it with code and a link. [code] item x"
    long = push.preview({"text": "word " * 100})
    assert len(long) == push.PREVIEW_CHARS and long.endswith("…")
    assert push.preview({"text": "", "attachments": [{}]}) == "Sent an attachment"
    assert push.preview({"text": "", "attachments": [{}, {}]}) == "Sent 2 attachments"


def test_payload_deep_links_to_message():
    p = push.payload_for(alice(7, "hi"))
    assert p == {
        "title": "Alice",
        "body": "hi",
        "tag": "alice-chat",
        "msg_id": "r7",
        "url": "/?m=r7#chat",
    }
    assert push.payload_for({"from": "alice", "text": "x"})["url"] == "/#chat"
    # A message about one review page opens that page.
    for link in ("https://console.example.com/review/new-map", "http://192.168.1.2:8095/?p=review-new-map"):
        assert push.payload_for({"id": "r8", "text": f"Have a look: {link}."})["url"] == "/review/new-map"
    two = "https://console.example.com/review/a and https://console.example.com/review/b"
    assert push.payload_for({"id": "r8", "text": two})["url"] == "/?m=r8#chat"


def test_vapid_key_created_once_mode_600(tmp_path):
    pytest.importorskip("cryptography")
    f = tmp_path / "vapid.json"
    a = push.load_or_create_vapid(f)
    b = push.load_or_create_vapid(f)
    assert a == b and stat.S_IMODE(f.stat().st_mode) == 0o600
    import base64

    raw = base64.urlsafe_b64decode(a["public_key"] + "==")
    assert len(raw) == 65 and raw[0] == 4  # uncompressed P-256 point
    assert "BEGIN PRIVATE KEY" in a["private_pem"]


def test_device_label():
    assert (
        push.device_label(
            "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148"
        )
        == "iPhone · Safari"
    )
    assert (
        push.device_label("Mozilla/5.0 (X11; Linux x86_64) Chrome/131.0 Safari/537.36")
        == "Linux · Chrome"
    )


# ─── routes ──────────────────────────────────────────────────────────


@pytest.fixture
def api(tmp_path, monkeypatch):
    f = tmp_path / "auth.json"
    f.write_text(
        json.dumps(
            {
                "username": "jason",
                "hash": "x",
                "salt": "x",
                "session_key": secrets.token_urlsafe(32),
            }
        )
    )
    monkeypatch.setattr(main, "AUTH_FILE", f)
    sender = FakeSender()
    monkeypatch.setattr(main.app.state.push, "sender", sender)
    main.app.state.push._dev.clear()
    who = {"u": "jason"}
    main.app.dependency_overrides[main.require_session] = lambda: dict(who)
    c = TestClient(main.app, base_url="https://testserver", client=("127.0.0.1", 40000))
    yield c, who, sender, tmp_path
    main.app.dependency_overrides.pop(main.require_session, None)


def test_sw_js_headers_and_public(tmp_path, monkeypatch):
    f = tmp_path / "auth.json"
    f.write_text(
        json.dumps(
            {
                "username": "jason",
                "hash": "x",
                "salt": "x",
                "session_key": secrets.token_urlsafe(32),
            }
        )
    )
    monkeypatch.setattr(main, "AUTH_FILE", f)
    main.app.dependency_overrides.pop(main.require_session, None)
    c = TestClient(main.app, base_url="http://testserver", client=("127.0.0.1", 40000))
    r = c.get("/sw.js")  # no session cookie
    assert r.status_code == 200
    assert r.headers["service-worker-allowed"] == "/"
    assert "no-cache" in r.headers["cache-control"]
    assert r.headers["content-type"].startswith("application/javascript")
    assert r.content == (_CONSOLE_DIR / "frontend" / "sw.js").read_bytes()
    assert 'addEventListener("fetch"' not in r.text  # never intercepts routes / auth
    k = c.get("/api/push/vapid-public-key")
    assert k.status_code == 200 and len(k.json()["public_key"]) > 80
    assert "private" not in k.text.lower()
    assert stat.S_IMODE((tmp_path / "vapid.json").stat().st_mode) == 0o600
    for path in ("/api/push/subscriptions",):
        assert c.get(path).status_code == 401
    for path in (
        "/api/push/subscribe",
        "/api/push/test",
        "/api/push/presence",
        "/api/push/unsubscribe",
    ):
        assert c.post(path, json={}).status_code == 401


def test_index_loads_push_js():
    html = (_CONSOLE_DIR / "frontend" / "index.html").read_text()
    assert '<script src="/push.js"></script>' in html and 'id="notifyToggle"' in html


def test_api_subscribe_list_test_unsubscribe(api):
    c, who, sender, tmp = api
    r = c.post(
        "/api/push/subscribe",
        json={"subscription": sub(), "label": "iPhone · home-screen app"},
    )
    assert r.status_code == 200, r.text
    lst = c.get("/api/push/subscriptions").json()["subscriptions"]
    assert len(lst) == 1 and "keys" not in lst[0] and lst[0]["endpoint"] == APPLE
    assert c.post("/api/push/test", json={"endpoint": APPLE}).json() == {"ok": True}
    assert sender.sent and sender.sent[-1][0] == APPLE
    # Another user can't see, test or delete it.
    (tmp / "principals.yaml").write_text(
        "principals:\n  jason: {role: owner, primary: true}\n  mallory: {role: household}\n")
    who.update(u="mallory", p="mallory")
    assert c.get("/api/push/subscriptions").json()["subscriptions"] == []
    assert c.post("/api/push/test", json={"endpoint": APPLE}).status_code == 404
    assert c.post(f"/api/push/subscriptions/{lst[0]['id']}/delete").status_code == 404
    assert (
        c.post("/api/push/unsubscribe", json={"endpoint": APPLE}).json()["removed"]
        is False
    )
    who.update(u="jason", p="jason")
    assert (
        c.post("/api/push/unsubscribe", json={"endpoint": APPLE}).json()["removed"]
        is True
    )
    assert c.get("/api/push/subscriptions").json()["subscriptions"] == []


def test_api_subscribe_rejects_foreign_endpoint(api):
    c, *_ = api
    r = c.post(
        "/api/push/subscribe", json={"subscription": sub("https://attacker.example/x")}
    )
    assert r.status_code == 400


def test_api_test_reports_gone_device(api):
    c, _who, sender, _ = api
    c.post("/api/push/subscribe", json={"subscription": sub()})
    sender.status = 410
    assert c.post("/api/push/test", json={"endpoint": APPLE}).status_code == 410
    assert c.get("/api/push/subscriptions").json()["subscriptions"] == []


def test_api_presence_feeds_gate(api):
    c, *_ = api
    assert (
        c.post(
            "/api/push/presence", json={"client_id": "t1", "visible": True}
        ).status_code
        == 204
    )
    assert main.app.state.push.presence.watching("jason")
    c.post("/api/push/presence", json={"client_id": "t1", "visible": False})
    assert not main.app.state.push.presence.watching("jason")
    assert c.post("/api/push/presence", json={"visible": True}).status_code == 400


def test_push_recent_rows_uses_paged_statussite(monkeypatch):
    seen = {}

    class R:
        def raise_for_status(self):
            pass

        def json(self):
            return {"messages": [alice(1)]}

    class C:
        async def get(self, path, params=None, headers=None):
            seen["path"], seen["params"] = path, params
            return R()

    async def fake_client():
        return C()

    monkeypatch.setattr(main, "CHAT_MODE", "statussite")
    monkeypatch.setattr(main, "_chat_client", fake_client)
    rows = run(main.push_recent_rows())
    assert rows == [alice(1)]
    assert seen["path"] == "/api/chat" and seen["params"]["limit"] == push.WATCH_ROWS
    assert seen["params"]["before"].startswith("9999")


def test_a_private_call_says_nothing_on_a_lock_screen():
    """Not a word, nor that there was one, nor how much was said."""
    from backend.calls.private import SAID

    row = {"from": "alice", "id": "a", "at": "x", "text": SAID, "kind": "reply"}
    assert push.payload_for(row)["body"] == push.payload_for({**row, "text": ""})["body"] == "New message"
    assert "private" not in json.dumps(push.payload_for(row)).lower()


# ─── real encryption round-trip (pywebpush, local fake push service) ──


def test_webpush_sender_encrypts_for_the_subscription(tmp_path):
    pytest.importorskip("pywebpush")
    http_ece = pytest.importorskip("http_ece")
    import base64
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    got = {}

    class H(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            got["headers"] = dict(self.headers)
            got["body"] = self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(201)
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.handle_request, daemon=True).start()
    ua_key = ec.generate_private_key(ec.SECP256R1())
    ua_pub = ua_key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    auth = secrets.token_bytes(16)
    b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()  # noqa: E731
    s = {
        "endpoint": f"http://127.0.0.1:{srv.server_port}/push/abc",
        "keys": {"p256dh": b64(ua_pub), "auth": b64(auth)},
    }
    vapid = push.load_or_create_vapid(tmp_path / "vapid.json")
    payload = json.dumps(push.payload_for(alice(1, "hello **there**")))
    status = run(push.webpush_sender(s, payload, vapid))
    srv.server_close()
    assert status == 201
    h = {k.lower(): v for k, v in got["headers"].items()}
    assert h["content-encoding"] == "aes128gcm" and h["urgency"] == "high"
    assert (
        h["authorization"].startswith("vapid t=")
        and f"k={vapid['public_key']}" in h["authorization"]
    )
    plain = http_ece.decrypt(
        got["body"], private_key=ua_key, auth_secret=auth, version="aes128gcm"
    )
    assert json.loads(plain) == {
        "title": "Alice",
        "body": "hello there",
        "tag": "alice-chat",
        "msg_id": "r1",
        "url": "/?m=r1#chat",
    }


def test_what_he_heard_on_the_phone_is_not_pushed(store):
    store.upsert("jason", sub(), "phone")
    sender = FakeSender()
    n, _ = make_notifier(store, Clock(), sender)
    n.heard = lambda row: row["id"] == "r1"
    run(n.on_alice_row(alice(1)))
    assert sender.sent == []
    run(n.on_alice_row(alice(2)))
    assert len(sender.sent) == 1
