"""alice-console and the status site: who may use which address.

The addresses come from the running programs, and each one has its line in a table here. A new
one that has none makes the test fail: decide who may use it, then write it down. What the
signed-in may do with somebody else's things is in test_alice_console_isolation_data.py.
"""
from __future__ import annotations

import http.client
import re
import sys
import threading
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "apps" / "alice-console"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

main = pytest.importorskip("backend.main")
from starlette.responses import PlainTextResponse  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402
from starlette.websockets import WebSocket, WebSocketDisconnect  # noqa: E402

from isolation_house import KEY  # noqa: E402
from status_site import server as site  # noqa: E402
from test_alice_console_principals import _add_katie, _b64, _cookie_for, home, pr  # noqa: E402,F401
from test_alice_console_security import _flat_routes  # noqa: E402

# Who gets past the door of the console.
PUBLIC = "everybody, signed in or not: code, pictures, and the ways to sign in"
SIGN_IN = "a page: who isn't signed in is sent to the sign-in"
OWN = "everybody who is signed in, and only for what is theirs"
OWNER = "the owner"

CONSOLE = {
    PUBLIC: """
        GET /login  POST /login  POST /logout  GET /setup  GET /healthz
        POST /login/passkey/options  POST /login/passkey/verify  POST /setup/passkey/options  POST /setup/passkey/verify
        GET /shared/alice-chat/alice-chat.js  MOUNT /shared/alice-chat
        GET /app.js  GET /in_app.js  GET /links.js  GET /nav.js  GET /review.js  GET /read_aloud.js  GET /model_notes.js  GET /connection.js  GET /pi_models_form.js
        GET /voice_config.js  GET /inference_cache.js  GET /login.js  GET /passkey.js  GET /account.js  GET /setup.js  GET /secrets.js
        GET /push.js  GET /sw.js  GET /style.css  GET /inference_cache.css  GET /favicon.ico  GET /manifest.webmanifest
        GET /apple-touch-icon.png  GET /icons/icon-192.png  GET /icons/icon-512.png  GET /icons/icon-maskable-512.png
        GET /api/push/vapid-public-key
        GET /welcome  GET /welcome.js  POST /api/first-run  GET /home.js  GET /home.css  GET /voice_extra.js
        GET /page.js  GET /pages.js  GET /page.css
    """,
    SIGN_IN: """
        GET /  GET /review/{slug}  GET /swipe/  GET /move/
    """,
    OWN: """
        GET /api/me
        GET /api/chat  POST /api/chat  GET /api/chat/stream  GET /api/chat/attachments/{path:path}
        POST /api/account/password  POST /api/account/sessions/revoke  POST /api/account/setup-link/remote
        GET /api/account/passkeys  POST /api/account/passkeys/register/options
        POST /api/account/passkeys/register/verify  POST /api/account/passkeys/{cred_id}/delete
        GET /api/account/avatar  POST /api/account/avatar  POST /api/account/avatar/preview
        GET /api/account/avatar/preview/{token}  POST /api/account/avatar/save  POST /api/account/avatar/delete
        GET /api/nav/tasks  POST /api/nav/task-action  GET /api/nav/app
        GET /api/calls/private  POST /api/calls/private/delete
        GET /api/voice/status  POST /api/voice/transcribe  POST /api/voice/speakable  POST /api/voice/speak
        GET /api/voice/clips  DELETE /api/voice/clips  GET /api/voice/clips/list  GET /api/voice/clips/{clip_id}/audio
        DELETE /api/voice/clips/{clip_id}  POST /api/voice/clips/{clip_id}/outcome
    """,
    OWNER: """
        POST /api/chat/mutate  POST /api/chat/cancel-queued  POST /api/chat/send-now  POST /api/chat/cut  POST /api/chat/react
        GET /api/config  GET /api/config/{name}  POST /api/config/{name}/diff  POST /api/config/{name}/apply
        GET /api/config/model-yml/structured  POST /api/config/model-yml/apply-hemisphere
        GET /api/config/pi-models/structured  POST /api/config/pi-models/apply
        GET /api/config/principals/structured  POST /api/config/principals/apply
        GET /api/model-options  GET /api/models  GET /api/credentials  POST /api/credentials/{key}
        GET /api/parts  POST /api/parts/{part}
        GET /api/links  POST /api/links
        GET /api/pages  POST /api/pages  GET /api/pages/{page}  POST /api/pages/{page}/{what}
        GET /api/pages/{page}/versions  GET /api/pages/{page}/versions/{n}  GET /api/pages/{page}/files/{name}
        GET /api/secrets  POST /api/secrets/save  POST /api/secrets/delete
        POST /api/secrets/service/save  POST /api/secrets/service/test  POST /api/secrets/service/delete  POST /api/secrets/service/old
        POST /api/account/fresh/options  POST /api/account/fresh/verify  POST /api/account/fresh/password
        GET /api/services  POST /api/services/{name}/{action}  POST /api/alice/restart
        GET /api/inference/state  GET /api/inference/history  GET /api/inference/cache
        GET /api/push/subscriptions  POST /api/push/subscribe  POST /api/push/unsubscribe
        POST /api/push/subscriptions/{sub_id}/delete  POST /api/push/test  POST /api/push/presence
        GET /api/voice/voices  POST /api/voice/voice  POST /api/voice/quiet  GET /api/voice/preview/{vid}
        GET /api/voice/listening  GET /api/voice/listening/{name}.wav
        GET /api/voice/speakers  PUT /api/voice/speakers/{name}  DELETE /api/voice/speakers/{name}
        DELETE /api/voice/speakers/{name}/phone
        POST /api/voice/clips/{clip_id}/speaker
        GET /api/voice/clusters  GET /api/voice/clusters/{cid}/sample  POST /api/voice/clusters/{cid}/confirm
        POST /api/voice/clusters/{cid}/ignore  POST /api/voice/clusters/{cid}/claim
        POST /api/voice/table/classify  GET /api/voice/fireside/names  POST /api/voice/fireside/warm
        POST /api/voice/fireside/decide  POST /api/voice/fireside/voice
        GET /api/voice/transcripts  POST /api/voice/transcripts  GET /api/voice/transcripts/{sid}
        POST /api/voice/transcripts/{sid}/lines  POST /api/voice/transcripts/{sid}/cleanup
        GET /api/voice/transcripts/{sid}/markdown
        GET /api/voice/conversation  GET /api/voice/conversation/audio/{tape}
        SOCKET /api/voice/conversation  SOCKET /api/voice/stream
        GET /api/nav/activity  GET /api/nav/pages  GET /api/nav/page/{slug}  GET /api/nav/asset/{path:path}
        GET /api/nav/about-me  GET /api/nav/model-notes  GET /api/nav/usage
        GET /api/app  GET /api/voice-extra  POST /api/voice-extra/test  POST /api/voice-extra/on  POST /api/voice-extra/off
        GET /api/review/{slug}  GET /api/review/{slug}/file/{file_id}  POST /api/review/{slug}/answer
        GET /api/read  GET /api/read/sound/{key}  POST /api/read/place
        GET /swipe/{path:path}  GET /move/{path:path}
    """,
}


def table(t: dict[str, str]) -> dict[tuple[str, str], str]:
    out = {}
    for who, text in t.items():
        words = text.split()
        for one in zip(words[::2], words[1::2], strict=True):
            assert one not in out, f"{one} has two lines"
            out[one] = who
    return out


TABLE = table(CONSOLE)


def routes() -> set[tuple[str, str]]:
    """Of the running program: (method, path); a web socket is ``SOCKET``."""
    from starlette.routing import Mount, WebSocketRoute

    out = set()
    for r in main.app.routes:
        if isinstance(r, Mount):
            out.add(("MOUNT", r.path))
            continue
        for path, methods in _flat_routes([r]):
            # A web socket has no methods: _flat_routes says none, or GET for a route by itself.
            methods = {"SOCKET"} if isinstance(r, WebSocketRoute) or not methods else methods - {"HEAD", "OPTIONS"}
            out |= {(m, path) for m in methods}
    return out


def concrete(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "x", path) + ("/chat-helpers.js" if path == "/shared/alice-chat" else "")


def test_every_address_of_the_console_has_its_line():
    now = routes()
    assert now - set(TABLE) == set(), "new: who may use it? Write it into the table"
    assert set(TABLE) - now == set(), "gone: take it out of the table"


async def _behind_the_door(scope, receive, send) -> None:
    """Stands where the console's routes are: nothing happens, it only says who came through."""
    if scope["type"] == "websocket":
        ws = WebSocket(scope, receive, send)
        await ws.accept()
        await ws.send_text("in")
        await ws.close()
    elif scope["type"] == "http":
        await PlainTextResponse("in")(scope, receive, send)


@pytest.fixture
def door(home):  # noqa: F811
    """The console's own door, as it is set up in the running program, without the rooms behind it."""
    d = home["dir"]
    _add_katie(d)
    text = (d / "principals.yaml").read_text()
    for p in ("sam", "gone"):
        (d / "users" / p).mkdir()
        (d / "users" / p / "auth.json").write_text(
            (d / "users/katie/auth.json").read_text().replace('"katie"', f'"{p}"'))
    (d / "principals.yaml").write_text(text + "  sam:\n    role: household\n")   # and not gone
    pr.REGISTRY.clear()
    (gate,) = [m for m in main.app.user_middleware if m.cls is main._security.SecurityMiddleware]
    app = gate.cls(_behind_the_door, *gate.args, **gate.kwargs)

    def come(who: "str | None", method: str, path: str) -> "int | str":
        c = TestClient(app, base_url="http://10.20.30.177:8089", client=("10.20.30.50", 40000), follow_redirects=False)
        if who:
            c.cookies.set(main.SESSION_COOKIE, _cookie_for(d, who))
        if method == "SOCKET":
            try:
                with c.websocket_connect(path) as ws:
                    return ws.receive_text()
            except WebSocketDisconnect:
                return "refused"
        r = c.request("GET" if method == "MOUNT" else method, "http://10.20.30.177:8089" + path)   # "//x" is no host
        return r.text if r.status_code == 200 else r.status_code

    return come


HOUSEHOLD = ("katie", "sam")


@pytest.mark.parametrize("who", [None, "gone", *HOUSEHOLD, "jason"])
def test_who_gets_through_the_door(door, who):
    wrong = {}
    for (method, path), may in TABLE.items():
        if may in (PUBLIC, SIGN_IN) or who == "jason" or who in HOUSEHOLD and may == OWN:
            want = "in"
        elif method == "SOCKET":
            want = "refused"
        else:
            want = 403 if who in HOUSEHOLD else 401
        got = door(who, method, concrete(path))
        if got != want:
            wrong[method, path] = got, want
    assert wrong == {}


@pytest.mark.parametrize("who", [None, "gone", *HOUSEHOLD])
def test_no_other_method_and_no_other_spelling_gets_through(door, who):
    """A method an address doesn't have, and addresses that are nearly another one."""
    got = {}
    for method, path in TABLE:
        if TABLE[method, path] != OWNER or method == "SOCKET":
            continue
        for m in ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "BREW"):
            for p in (concrete(path), concrete(path) + "/", "/" + concrete(path), concrete(path) + "%0a", concrete(path).upper()):
                if (m, path) in TABLE and TABLE[m, path] != OWNER or p.startswith(("/swipe//", "/move//")):
                    continue
                r = door(who, m, p)
                if r not in (401, 403):
                    got[m, p] = r
    assert got == {}


@pytest.mark.parametrize("path", [
    "/shared/alice-chat/../../api/config", "/shared/alice-chat/..%2f..%2fapi%2fconfig", "/review/../api/config",
    "/review/..%2f..%2fapi%2fconfig", "/review/x/../../api/credentials", "/shared/alice-chat/%2e%2e/%2e%2e/backend/main.py",
    "/shared/alice-chat/..%2f..%2f..%2fapps/alice-console/backend/main.py"])
def test_the_public_folders_lead_nowhere_else(home, path):  # noqa: F811
    """With the real rooms behind the door: these begin like something public."""
    c = TestClient(main.app, base_url="http://10.20.30.177:8089", client=("10.20.30.50", 40000), follow_redirects=False)
    r = c.request("GET", c.base_url.copy_with(raw_path=path.encode()))
    assert r.status_code in (302, 401, 404, 405), (path, r.status_code)


@pytest.mark.parametrize("who, want", [(None, 302), ("katie", 403), ("jason", 200)])
@pytest.mark.parametrize("name", ["swipe", "move"])
def test_the_pages_built_elsewhere_are_the_owners(home, tmp_path, monkeypatch, name, who, want):  # noqa: F811
    """Their address is a public one, so the door doesn't look at who it is."""
    monkeypatch.setenv(f"ALICE_CONSOLE_{name.upper()}_DIR", str(tmp_path))
    (tmp_path / "index.html").write_text("made for the owner")
    _add_katie(home["dir"])
    c = TestClient(main.app, base_url="http://10.20.30.177:8089", client=("10.20.30.50", 40000), follow_redirects=False)
    if who:
        c.cookies.set(main.SESSION_COOKIE, _cookie_for(home["dir"], who))
    r = c.get(f"/{name}/")
    assert r.status_code == want and ("made for the owner" in r.text) == (who == "jason")


# -- the status site ----------------------------------------------------------------
#
# It doesn't know who is asking: there is one key, and the console has it. Without it there is only
# the site's own code (docs/designs/status-site.md).

WITH_KEY = "only with the key"
OPEN = "open on the home network: code, and that the server is up"

SITE = {
    WITH_KEY: """
        POST /api/chat  POST /api/chat/send  POST /api/chat/cancel-queued  POST /api/chat/history-op  POST /api/chat/react
        POST /api/chat/send-now  POST /api/reply  POST /api/bug-action  POST /api/effort  POST /api/page-visibility
        POST /api/presence  POST /api/review-action  POST /api/review-todo-click  POST /api/stage-run  POST /api/steer
        POST /api/waiting-order  POST /api/woy-action  POST /api/woy-steer  POST /api/woy/action  POST _TODO_ROUTE_RE
        GET /api/events  GET /api/chat/stream  GET /api/activity  GET /api/review-items  GET /chat-upload/
        GET /review-file/([^/]+)/([^/]+)
        GET /api/chat  GET /api/threads  GET /api/history  GET /api/note  GET /api/review  GET /api/reviews  GET /index.md
        GET /api/pages  GET /api/effort  GET /api/item-timeline/  GET /api/item-state
        GET /api/waiting-order  GET /api/presence/status  GET /api/chat/voice-modes  GET /api/surfaces
        GET /api/pipeline-history  GET /bugs.md  GET /resources.md  GET CONTENT_NAME_RE  GET ASSET_PATH_RE
    """,
    OPEN: """
        GET /  GET /history/  GET /api/health  GET STATIC_FILES  GET _ALICE_CHAT_PREFIX
    """,
}
SITE_TABLE = table(SITE)
#: An address for a line that is a pattern.
EXAMPLE = {"_TODO_ROUTE_RE": "/api/todos/ask-1/resolve", "/chat-upload/": "/chat-upload/2026-12-20/x.txt",
           "/review-file/([^/]+)/([^/]+)": "/review-file/x/1-01-x.txt", "STATIC_FILES": "/chat-ux.js",
           "_ALICE_CHAT_PREFIX": "/shared/alice-chat/alice-chat.js", "CONTENT_NAME_RE": "/page.md",
           "ASSET_PATH_RE": "/assets/x.png", "/history/": "/history/x", "/api/item-timeline/": "/api/item-timeline/x"}


def site_addresses() -> set[str]:
    """What the running handler compares a path with. It has no list of routes, so this looks into
    its compiled code: every constant that begins like a path, every pattern and list by its name."""
    out: set[str] = set()

    def look(code: types.CodeType) -> None:
        for c in code.co_consts:
            for x in c if isinstance(c, (tuple, frozenset)) else (c,):
                if isinstance(x, types.CodeType):
                    look(x)
                elif isinstance(x, str) and x.startswith("/"):
                    out.add(x)
        for n in code.co_names:
            v = getattr(site, n, None)
            if isinstance(v, re.Pattern) or n in ("STATIC_FILES", "_ALICE_CHAT_PREFIX"):
                out.add(n)

    for f in vars(site.Handler).values():
        if isinstance(f, types.FunctionType):
            look(f.__code__)
    return out


def test_every_address_of_the_status_site_has_its_line():
    now, lines = site_addresses(), {p for _, p in SITE_TABLE}
    assert now - lines == set(), "new: who may use it? Write it into the table"
    assert lines - now == set(), "gone: take it out of the table"


@pytest.fixture
def status_site(tmp_path, monkeypatch):
    monkeypatch.setenv("ALICE_MIND", str(tmp_path))
    status = tmp_path / "status"
    (status / "assets").mkdir(parents=True)
    for name in ("index.md", "page.md", "assets/x.png"):
        (status / name).write_text("x")
    cfg = site.Config(status_dir=status, surface_dir=tmp_path / "surface", upload_dir=tmp_path / "up", key=KEY, port=0, host="127.0.0.1")
    cfg.broadcaster = object()             # there, and never reached without the key
    srv = site.make_server(cfg)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def ask(method: str, path: str, body: bytes | None = None, headers: dict | None = None) -> int:
        c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
        c.request(method, path, body=body, headers=headers or {})
        try:
            return c.getresponse().status
        finally:
            c.close()

    yield ask
    srv.shutdown()
    srv.server_close()


def test_what_the_status_site_gives_without_its_key(status_site):
    wrong = {}
    for (method, line), may in SITE_TABLE.items():
        path = EXAMPLE.get(line, line)
        if method == "POST":
            tries = [("POST", path, b, {"Content-Type": "application/json"})
                     for b in (b"{}", b'{"key": ""}', b'{"key": null}', b'{"key": "nearly"}', b'{"key": "%s "}' % KEY.encode())]
            if line == "/api/chat":
                tries.append(("POST", path, b"--x--", {"Content-Type": "multipart/form-data; boundary=x"}))
        else:
            tries = [(m, path + q, None, None) for m in ("GET", "HEAD") for q in ("", "?k=", "?k=nearly", f"?key={KEY}")]
        got = {status_site(*t) for t in tries}
        if may == WITH_KEY and got != {403} or may == OPEN and 403 in got:
            wrong[method, line] = got
    assert wrong == {}


@pytest.mark.parametrize("method", ["PUT", "PATCH", "DELETE", "OPTIONS"])
def test_the_status_site_has_no_other_methods(status_site, method):
    assert {status_site(method, EXAMPLE.get(p, p)) for _, p in SITE_TABLE} == {501}
