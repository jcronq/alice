"""One notification for every new task (backend/task_alerts.py): once, to the right person, by day, and gone
when the task is. All delivery goes through a fake sender: no network, no real push service."""
from __future__ import annotations

import asyncio
import base64
import json
import secrets
import stat
import sys
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "apps" / "alice-console"))
pytest.importorskip("fastapi")
push = pytest.importorskip("backend.push")
ta = pytest.importorskip("backend.task_alerts")
apns = pytest.importorskip("backend.apns")
main = pytest.importorskip("backend.main")
from cryptography.hazmat.primitives import hashes, serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec, utils  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

PHONE, MAC = "https://web.push.apple.com/phone", "https://fcm.googleapis.com/fcm/send/mac"
TOKEN = "ab" * 32
KEYS = {"p256dh": "B" * 87, "auth": "tBHItJI5svbpez7KI4CCXg"}


def at(day: int, hour: int, minute: int = 0) -> float:
    return datetime(2026, 12, day, hour, minute, tzinfo=ta.HOME).timestamp()


def review(slug="map", news=1, urgent=False, title="Look at the new map"):
    return {"slug": slug, "title": title, "summary": "Private words.", "news": news, "urgent": urgent}


def snap(*reviews, cards=()):
    return {"sections": {"your_todo": {"reviews": list(reviews), "your_todo_cards": list(cards)}}}


class House:
    """A day with devices, tasks and a clock."""

    def __init__(self, tmp_path, monkeypatch):
        self.now = at(28, 12)
        self.status = {}
        self.sent: list[tuple[str, dict]] = []
        self.pushed: list[tuple[str, dict, dict]] = []
        self.answer = (200, "")
        monkeypatch.setattr(push.time, "time", lambda: self.now)
        monkeypatch.setattr(push, "_now_iso", lambda: datetime.fromtimestamp(self.now, push.timezone.utc).isoformat())
        self.store = push.SubscriptionStore(lambda: tmp_path / "subs.json")

        async def sender(sub, data, _vapid):
            self.sent.append((sub["endpoint"], json.loads(data)))
            return self.status.get(sub["endpoint"], 201)

        self.path = tmp_path / "task-alerts.json"
        self.push = push.Notifier(store=self.store, presence=push.Presence(clock=lambda: self.now), sender=sender, vapid=dict,
                                  clock=lambda: self.now)
        self.restart()

    def restart(self):
        self.apps = apns.Apns(lambda: self.path.parent, sender=self.apple, clock=lambda: self.now)
        self.alerts = ta.Alerts(self.push, self.apps, lambda: self.path, clock=lambda: self.now)

    async def apple(self, host, path, headers, body):
        self.pushed.append((host + path, headers, json.loads(body)))
        return self.answer

    def key(self):
        """A key as Apple gives it, made up here."""
        (self.path.parent / "apns").mkdir()
        k = ec.generate_private_key(ec.SECP256R1())
        (self.path.parent / "apns" / "AuthKey_ABCDE12345.p8").write_bytes(k.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        return k.public_key()

    def app(self, token=TOKEN, user="jason", **kw):
        self.apps.register(user, {"token": token, "topic": "com.example.alice", "team": "TEAM123456", "sandbox": True, **kw})

    def device(self, endpoint=PHONE, label="iPhone · home-screen app", user="jason"):
        return self.store.upsert(user, {"endpoint": endpoint, "keys": KEYS}, label)

    def look(self, s, user="jason", person="jason", primary=True):
        tasks = ta.tasks_of(s, person, primary)
        if tasks is not None:
            self.alerts.update(user, tasks)
            asyncio.run(self.alerts.send(user))

    def run(self, s, seconds=120, **who):
        """Time goes by, with a look every 20 seconds."""
        for _ in range(int(seconds // 20) + 1):
            self.look(s, **who)
            self.now += 20

    def titles(self, endpoint=PHONE):
        return [p["title"] for e, p in self.sent if e == endpoint]


@pytest.fixture
def house(tmp_path, monkeypatch):
    h = House(tmp_path, monkeypatch)
    h.look(snap())            # he is known, and nothing waits
    return h


def test_a_new_review_page_is_told_once_and_a_tap_opens_it(house):
    house.device()
    house.device(MAC, "Mac · Chrome")
    house.run(snap(review()), 3600)
    assert [e for e, _ in house.sent] == [PHONE, MAC]
    assert house.sent[0][1] == {"title": "Look at the new map", "body": "Have a look and answer.", "tag": "alice-task:review-map",
                                "msg_id": "", "url": "/review/map", "badge": 1}
    house.restart()
    house.run(snap(review()))
    assert len(house.sent) == 2
    assert stat.S_IMODE(house.path.stat().st_mode) == 0o600


def test_what_waited_before_the_first_start_is_not_told(tmp_path, monkeypatch):
    h = House(tmp_path, monkeypatch)
    h.device()
    h.run(snap(review()))
    assert h.sent == [] and h.alerts.view("jason") == {"known": True, "badge": 1, "alerts": []}
    h.run(snap(review(), review("two", title="The second")))
    assert h.titles() == ["The second"]


def test_an_update_tells_again_only_after_he_has_seen_it_and_with_something_new(house):
    house.device()
    house.run(snap(review(news=1)))
    house.run(snap(review(news=2)))                      # he hasn't looked yet: the one he has is enough
    assert len(house.sent) == 1
    house.alerts.seen("jason", "review-map", 1)          # an old page that was still open
    assert house.alerts.view("jason")["alerts"]
    house.alerts.seen("jason", "review-map", 2)
    assert house.alerts.view("jason") == {"known": True, "badge": 1, "alerts": []}
    house.run(snap(review(news=2, title="Look at the map, please")))
    assert len(house.sent) == 1
    house.run(snap(review(news=3)))
    assert len(house.sent) == 2


def test_answered_it_is_gone_everywhere_and_back_with_changes_it_is_new(house):
    house.device()
    house.run(snap(review()))
    house.look(snap())
    assert house.alerts.view("jason") == {"known": True, "badge": 0, "alerts": []}
    house.run(snap(review(news=2)))
    assert len(house.sent) == 2


def test_a_status_site_that_blinks_makes_nothing_new(house):
    house.device()
    house.run(snap(review()))
    house.look({"sections": {}})                         # says nothing about tasks
    assert house.alerts.view("jason")["badge"] == 1
    house.run(snap(), 300)
    house.run(snap(review()))
    assert len(house.sent) == 1


def test_gone_before_it_was_due_is_never_told(house):
    house.device()
    house.run(snap(review()), 20)
    house.run(snap(), 7200)
    assert house.sent == []


@pytest.mark.parametrize("hour,minute,want", [(22, 58, (28, 22, 59)), (22, 59, (29, 8, 0)), (23, 30, (29, 8, 0)), (3, 0, (28, 8, 0)), (7, 58, (28, 8, 0)), (8, 0, (28, 8, 1))])
def test_quiet_hours(hour, minute, want):
    assert ta.due_at(at(28, hour, minute) + ta.SETTLE_S, False) == at(*want)
    assert ta.due_at(at(28, hour, minute), True) == at(28, hour, minute)


def test_eight_in_the_morning_also_when_the_clocks_change():
    night = datetime(2026, 10, 31, 23, 30, tzinfo=ta.HOME).timestamp()
    assert datetime.fromtimestamp(ta.due_at(night, False), ta.HOME).strftime("%d %H:%M") == "01 08:00"


def test_the_night_holds_it_and_urgent_goes_through(house):
    house.device()
    house.now = at(28, 23, 30)
    house.run(snap(review()), 1800)
    assert house.sent == []
    assert house.alerts.view("jason")["alerts"][0]["at"] == at(29, 8)       # the app plans it for then
    house.run(snap(review(), review("fire", urgent=True, title="The heating is off")))
    assert house.titles() == ["The heating is off"]
    house.now = at(29, 8)
    house.run(snap(review(), review("fire", urgent=True)))
    assert house.titles() == ["The heating is off", "Look at the new map"]


def test_what_was_waiting_for_the_morning_and_becomes_urgent(house):
    house.device()
    house.now = at(28, 23, 30)
    house.run(snap(review()))
    house.run(snap(review(news=2, urgent=True)))
    assert len(house.sent) == 1


def test_only_whom_it_is_for(house):
    house.device()
    house.device(MAC, "iPhone · Safari", user="katie")
    cards = [{"id": "ab12cd34", "kind": "ask", "title": "**Pick a day** for the trip", "for": "katie", "detailsExcerpt": "secret"},
             {"id": "task-0007", "kind": "woy", "title": "Call the roofer"}, {"id": "9", "kind": "pr", "title": "a pull request"}]
    s = snap(review(), cards=cards)
    house.look(snap(), user="katie", person="katie", primary=False)
    for _ in range(5):
        house.look(s)
        house.look(s, user="katie", person="katie", primary=False)
        house.now += 30
    assert house.titles(PHONE) == ["Look at the new map", "Call the roofer"]
    assert house.titles(MAC) == ["Pick a day for the trip"]
    assert [p["url"] for _, p in house.sent] == ["/review/map", "/review/task-0007", "/review/ask-ab12cd34"]
    assert "secret" not in json.dumps(house.sent) and "Private" not in json.dumps(house.sent)


def chat(text):
    return {"id": "r1", "from": "alice", "at": "x", "text": text}


def test_a_chat_alert_about_the_page_was_the_notification(house):
    house.device()
    house.device(MAC, "Mac · Chrome")
    house.push.presence.report("jason", "tab", False)
    house.look(snap(review()))
    house.now += 10
    asyncio.run(house.push.on_alice_row(chat("The map is there: https://console.example/review/map")))
    assert [p["tag"] for _, p in house.sent] == ["alice-chat"] * 2
    house.run(snap(review()), 600)
    assert len(house.sent) == 2
    assert house.alerts.view("jason")["alerts"][0]["show"] is False


def test_chat_about_something_else_or_unsent_because_he_was_looking_changes_nothing(house):
    house.device()
    asyncio.run(house.push.on_alice_row(chat("Good morning")))
    house.push.presence.report("jason", "tab", True)
    house.look(snap(review()))
    asyncio.run(house.push.on_alice_row(chat("https://console.example/review/map")))
    house.run(snap(review()))
    assert house.titles() == ["Alice", "Look at the new map"]


def test_the_app_shows_it_only_where_push_doesnt(house):
    s = snap(review())
    house.run(s)
    a = house.alerts.view("jason")["alerts"][0]
    assert a["show"] is True and a["path"] == "/review/map"
    house.device()                                       # turned on afterwards: not told of what is old
    house.run(s)
    assert house.sent == [] and house.alerts.view("jason")["alerts"][0]["show"] is True
    house.run(snap(review(), review("two")))
    assert [a["show"] for a in house.alerts.view("jason")["alerts"]] == [True, False]
    house.store.delete_endpoint("jason", PHONE)          # and off again: the second was told, once
    assert [a["show"] for a in house.alerts.view("jason")["alerts"]] == [True, False]


def test_a_push_service_that_fails_is_tried_again_and_then_the_app_does_it(house):
    house.device()
    house.status[PHONE] = 503
    house.run(snap(review()), 300)
    tries = len(house.sent)
    assert tries > 3 and house.alerts.view("jason")["alerts"][0]["show"] is False
    house.run(snap(review()), 4000)
    tries = len(house.sent)
    house.status[PHONE] = 201
    house.run(snap(review()), 600)
    assert len(house.sent) == tries and house.alerts.view("jason")["alerts"][0]["show"] is True


def test_a_device_that_is_gone(house):
    house.device()
    house.status[PHONE] = 410
    house.run(snap(review()))
    assert len(house.sent) == 1 and house.store.all() == [] and house.alerts.view("jason")["alerts"][0]["show"] is True


def test_a_push_service_holds_one_message_for_the_chat_and_one_for_each_task():
    a, b = push.topic("alice-task:review-a"), push.topic("alice-task:review-b")
    assert push.topic("alice-chat") == push.topic("alice-chat-test") == "alice-chat"
    assert a != b and all(len(x) == 32 and x.replace("-", "").replace("_", "").isalnum() for x in (a, b))


def test_the_loop_survives_a_status_site_that_is_away(house):
    house.device()
    looks = []

    async def snapshot():
        looks.append(1)
        if len(looks) == 1:
            raise ta.nav.SnapshotUnavailable("away")
        if len(looks) == 2:
            raise RuntimeError("odd")
        house.now += 40
        return snap(review())

    async def go():
        t = asyncio.create_task(ta.watch_loop(house.alerts, snapshot, lambda: {"jason": ("jason", True)}, interval=0))
        while len(looks) < 8:
            await asyncio.sleep(0)
        t.cancel()

    asyncio.run(go())
    assert len(house.sent) == 1


@pytest.fixture
def client(tmp_path, monkeypatch):
    path = tmp_path / "auth.json"
    path.write_text(json.dumps({"username": "jason", "session_key": secrets.token_hex(16)}))
    monkeypatch.setattr(main, "AUTH_FILE", path)
    monkeypatch.setattr(main._TASK_ALERTS, "_read", None)
    main.app.dependency_overrides[main.require_session] = lambda: {"u": "jason"}
    yield TestClient(main.app)
    main.app.dependency_overrides.clear()


def test_routes(client):
    assert main._people_to_tell() == {"jason": ("jason", True)}
    assert client.get("/api/tasks/alerts").json() == {"known": False, "badge": 0, "alerts": []}
    main._TASK_ALERTS.update("jason", [])
    main._TASK_ALERTS.update("jason", [ta.Task("review-map", "Look", "/review/map")])
    assert client.get("/api/tasks/alerts").json()["alerts"][0]["id"] == "review-map"
    assert client.post("/api/tasks/alerts/seen", json={"id": "review-map", "news": "1"}).status_code == 400
    assert client.post("/api/tasks/alerts/seen", json={"id": "review-map", "news": 1}).status_code == 200
    assert client.get("/api/tasks/alerts").json() == {"known": True, "badge": 1, "alerts": []}


def test_signed_out_and_household_accounts_get_nothing(client):
    main.app.dependency_overrides.clear()
    assert client.get("/api/tasks/alerts").status_code == 401
    for method, path in (("GET", "/api/tasks/alerts"), ("POST", "/api/tasks/alerts/seen")):
        assert not main._principals.route_allowed({"role": "household"}, method, path)


# ─── the iPhone app, by Apple's push: a made-up key and a stand-in for Apple ───


def alerts_pushed(house):
    return [b["aps"]["alert"]["title"] for _, _, b in house.pushed if "alert" in b["aps"]]


def test_the_app_is_told_by_apple_and_the_console_on_the_same_phone_is_not(house):
    public = house.key()
    house.app()
    house.device()
    house.device(MAC, "Mac · Chrome")
    house.run(snap(review()), 1200)
    assert [e for e, _ in house.sent] == [MAC]
    (url, headers, body), = house.pushed
    assert url == f"https://api.sandbox.push.apple.com/3/device/{TOKEN}"
    assert body == {"aps": {"alert": {"title": "Look at the new map", "body": "Have a look and answer."}, "sound": "default", "badge": 1},
                    "id": "review-map", "path": "/review/map"}
    assert headers["apns-topic"] == "com.example.alice" and headers["apns-push-type"] == "alert" and headers["apns-collapse-id"] == "alice-task:review-map"
    head, claims, sig = headers["authorization"].removeprefix("bearer ").split(".")
    raw = base64.urlsafe_b64decode(sig + "==")
    public.verify(utils.encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big")), f"{head}.{claims}".encode(), ec.ECDSA(hashes.SHA256()))
    assert json.loads(base64.urlsafe_b64decode(head + "==")) == {"alg": "ES256", "kid": "ABCDE12345"}
    assert json.loads(base64.urlsafe_b64decode(claims + "=="))["iss"] == "TEAM123456"
    assert house.alerts.view("jason")["alerts"][0]["show"] is False
    assert stat.S_IMODE((house.path.parent / "app-devices.json").stat().st_mode) == 0o600


def test_without_his_key_everything_is_as_before(house):
    house.app()
    house.device()
    house.run(snap(review()))
    assert house.pushed == [] and house.titles() == ["Look at the new map"]


def test_opened_or_settled_the_app_is_told_without_a_sound(house):
    house.key()
    house.app()
    house.run(snap(review(), review("two")))
    assert len(alerts_pushed(house)) == 2
    house.pushed.clear()
    house.alerts.seen("jason", "review-map", 1)
    house.restart()
    house.run(snap(review(), review("two")))
    house.run(snap(review("two")))
    house.run(snap())
    assert [(b["aps"], h["apns-priority"]) for _, h, b in house.pushed] == [({"badge": n, "content-available": 1}, "5") for n in (2, 1, 0)]


def test_apple_doesnt_take_it_so_the_console_on_the_phone_does(house):
    house.key()
    house.app()
    house.device()
    house.answer = (500, "InternalServerError")
    house.run(snap(review()), 300)
    assert house.sent == [] and len(house.pushed) > 3
    house.run(snap(review()), 200)
    assert house.titles() == ["Look at the new map"]
    house.answer = (200, "")
    house.pushed.clear()
    house.run(snap(review()), 600)
    assert alerts_pushed(house) == [] and len(house.sent) == 1


def test_an_app_that_is_gone_is_forgotten(house):
    house.key()
    house.app()
    house.device()
    house.answer = (410, "Unregistered")
    house.run(snap(review()))
    assert len(house.pushed) == 1 and house.apps.of("jason") == [] and house.titles() == ["Look at the new map"]


def test_by_day_and_not_after_a_chat_alert_about_it(house):
    house.key()
    house.app()
    house.device()
    house.now = at(28, 23, 30)
    house.run(snap(review()), 3600)
    assert house.pushed == [] and house.sent == []
    house.now = at(29, 9)
    house.run(snap(review()))
    assert len(alerts_pushed(house)) == 1 and house.sent == []
    house.look(snap(review(), review("two")))
    asyncio.run(house.push.on_alice_row(chat("https://console.example/review/two")))
    house.run(snap(review(), review("two")))
    assert len(alerts_pushed(house)) == 1


def test_a_phone_belongs_to_whoever_is_signed_in_there(house):
    house.key()
    house.app()
    house.app(user="katie")
    assert house.apps.of("jason") == [] and len(house.apps.of("katie")) == 1
    house.apps.forget("katie")
    assert house.apps.of("katie") == []
    for bad in ({"token": "../x"}, {"topic": "a b"}, {"team": "x"}, {"sandbox": "yes"}):
        with pytest.raises(ValueError):
            house.app(**bad)


def test_a_signed_token_is_used_for_45_minutes(house):
    house.key()
    house.app()
    key = house.apps.key()
    first = house.apps._bearer(*key, "TEAM123456")
    house.now += 44 * 60
    assert house.apps._bearer(*key, "TEAM123456") == first
    house.now += 2 * 60
    assert house.apps._bearer(*key, "TEAM123456") != first


def test_the_app_registers(client):
    d = {"token": TOKEN, "topic": "com.example.alice", "team": "TEAM123456", "sandbox": True}
    assert client.post("/api/tasks/alerts/device", json=d).json() == {"push": False}
    assert client.post("/api/tasks/alerts/device", json={**d, "token": "x"}).status_code == 400
    assert not main._principals.route_allowed({"role": "household"}, "POST", "/api/tasks/alerts/device")
