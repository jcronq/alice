"""tools/household-ha: what an Alice may change in a house's Home Assistant, against a small stand-in for it.

The same against a real Home Assistant: tools/household-ha/test/real-ha.sh (needs Docker).
"""

from __future__ import annotations

import base64
import copy
import hashlib
import http.server
import importlib.machinery
import importlib.util
import json
import re
import struct
import subprocess
import sys
import threading
import time
import types
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[1] / "tools" / "household-ha"
ASKED = "Kim, Jan 3: 'please'"
PASSWORD = "made-up-password"
CARDS = {"views": [
    {"title": "Home", "type": "sections", "sections": [
        {"type": "grid", "cards": [{"type": "tile", "entity": "light.lamp"}, {"type": "tile", "entity": "lock.door"}]},
        {"type": "grid", "cards": []}]},
    {"title": "Old", "cards": [{"type": "vertical-stack", "cards": [{"type": "markdown", "content": "Hi"}]}]}]}


class House:
    """What the stand-in Home Assistant holds."""

    def __init__(self, config_dir: Path):
        self.pages = {"lovelace": copy.deepcopy(CARDS), "map": {"strategy": {"type": "map"}}, "file-page": {"views": []}}
        self.boards = [{"id": "lovelace", "url_path": "lovelace", "mode": "storage", "title": "Overview"},
                       {"id": "map", "url_path": "map", "mode": "storage", "title": "Map"},
                       {"url_path": "file-page", "mode": "yaml", "title": "In a file"}]
        self.core = {"default_panel": "lovelace"}
        self.entries = [{"entry_id": "01AAAAAABOX001", "domain": "box", "title": "Box", "state": "loaded", "reason": None,
                         "supports_options": True, "supports_reconfigure": False, "disabled_by": None}]
        self.options = {"01AAAAAABOX001": {"host": "10.0.0.5", "password": PASSWORD, "room": "Attic"}}
        self.issues = [{"domain": "box", "issue_id": "old", "is_fixable": True, "severity": "warning", "created": "x",
                        "translation_key": "old", "translation_placeholders": {"name": "Box"}, "ignored": False},
                       {"domain": "box", "issue_id": "worn", "is_fixable": False, "severity": "error", "created": "x"}]
        self.flows, self.sent, self.loses_saves, self.state = {}, [], False, "RUNNING"
        self.file = config_dir / ".storage" / "core.config_entries"
        self.store()

    def store(self):
        self.file.parent.mkdir(exist_ok=True)
        self.file.write_text(json.dumps({"data": {"entries": [
            {"entry_id": k, "options": v, "data": {}} for k, v in self.options.items()]}}))

    def answer(self, m):
        kind, path = m["type"], m.get("url_path")
        if kind == "get_config":
            return {"state": self.state, "recovery_mode": False}
        if kind == "frontend/get_system_data":
            return {"value": self.core}
        if kind == "frontend/set_system_data":
            self.core = m["value"]
            return None
        if kind == "get_panels":
            return {"home": {}, **{b["url_path"]: {"config": {"mode": b["mode"]}} for b in self.boards}}
        if kind == "lovelace/dashboards/list":
            return self.boards
        if kind == "lovelace/dashboards/create":
            self.boards.append({"id": "new", "url_path": path, "mode": "storage", "title": m["title"]})
            return self.boards[-1]
        if kind == "lovelace/dashboards/delete":
            self.boards = [b for b in self.boards if b.get("id") != m["dashboard_id"]]
            return None
        if kind == "lovelace/config":
            return self.pages[path]            # KeyError: config_not_found
        if kind == "lovelace/config/save":
            if not self.loses_saves:
                self.pages[path] = m["config"]
            return None
        if kind == "get_states":
            return [{"entity_id": e, "attributes": {"friendly_name": n, **a}} for e, n, a in (
                ("light.lamp", "Lamp", {}), ("lock.door", "Door", {}), ("cover.big_door", "Big door", {"device_class": "garage"}),
                ("switch.cam_record", "Cam", {}), ("sensor.clock", "Clock", {}))]
        if kind == "config/area_registry/list":
            return [{"area_id": "k", "name": "Kitchen"}]
        if kind == "config/device_registry/list":
            return []
        if kind == "config/entity_registry/list":
            return [{"entity_id": "light.lamp", "area_id": "k", "platform": "x"}]
        if kind == "frontend/get_translations":
            texts = {"config": {"step.user.data.host": "Address", "abort.already_configured": "It is there already"},
                     "options": {"step.init.data.host": "Address"},
                     "issues": {"old.title": "{name} is old", "old.description": "It wants a yes."}}
            return {"resources": {f"component.box.{m['category']}.{k}": v for k, v in texts.get(m["category"], {}).items()}}
        if kind == "config_entries/get":
            return self.entries
        if kind == "config_entries/flow/progress":
            return []
        if kind == "config_entries/disable":
            next(e for e in self.entries if e["entry_id"] == m["entry_id"])["disabled_by"] = m["disabled_by"]
            return {"require_restart": False}
        if kind == "repairs/list_issues":
            return {"issues": self.issues}
        raise AssertionError(kind)

    def form(self, flow_id, kind, old):
        def field(name, **more):
            return {"name": name, "type": "string", **({"description": {"suggested_value": old[name]}} if old.get(name) else {}),
                    **more}
        return {"type": "form", "flow_id": flow_id, "step_id": "user" if kind == "add" else "init", "errors": {}, "data_schema":
                [] if kind == "repair" else [field("host", required=True), field("room", optional=True),
                                             field("password", required=kind != "easy", optional=kind == "easy")]}

    def rest(self, method, path, body):
        if path.endswith("/flow_handlers"):
            return 200, ["box", "easybox"]
        if path.endswith("/reload"):
            return 200, {"require_restart": False}
        base, last = path.rsplit("/", 1)
        if last in ("flow", "fix"):
            kind = "repair" if last == "fix" else "options" if "/options/" in path else "easy" if body["handler"] == "easybox" else "add"
            flow_id = f"01AAAAAA{len(self.sent):03d}{len(self.flows):03d}"
            self.flows[flow_id] = (kind, body)
            return 200, self.form(flow_id, kind, self.options.get(body["handler"], {}))
        if last not in self.flows:
            return 404, {"message": "Invalid flow specified"}
        kind, start = self.flows[last]
        if method == "GET":
            return 200, self.form(last, kind, self.options.get(start["handler"], {}))
        del self.flows[last]
        if method == "DELETE":
            return 200, {}
        self.sent.append(body)
        if kind == "repair":
            self.issues = [i for i in self.issues if i["issue_id"] != start["issue_id"]]
            return 200, {"type": "create_entry", "flow_id": last}
        if body["host"] == "10.0.0.5" and kind == "easy":
            return 200, {"type": "abort", "flow_id": last, "reason": "already_configured"}
        entry_id = start["handler"] if kind == "options" else "01AAAAAANEW002"
        self.options[entry_id] = body
        if kind != "options":
            self.entries.append({**self.entries[0], "entry_id": entry_id, "domain": "easybox", "title": "Easy"})
        self.store()
        return 200, {"type": "create_entry", "flow_id": last, "result": True if kind == "options" else {"entry_id": entry_id}}


class Server(http.server.BaseHTTPRequestHandler):
    house: House

    def log_message(self, *args):
        pass

    def reply(self):
        assert self.headers["Authorization"] == "Bearer the-token"
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"null")
        status, result = self.house.rest(self.command, self.path, body)
        data = json.dumps(result).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_POST = do_DELETE = reply

    def do_GET(self):
        if self.path != "/api/websocket":
            return self.reply()
        key = self.headers["Sec-WebSocket-Key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
        self.wfile.write(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: "
                         + base64.b64encode(hashlib.sha1(key.encode()).digest()) + b"\r\n\r\n")
        self.close_connection = True
        self.put({"type": "auth_required"})
        self.put({"type": "auth_ok" if self.take()["access_token"] == "the-token" else "auth_invalid"})
        while message := self.take():
            try:
                self.put({"id": message["id"], "type": "result", "success": True, "result": self.house.answer(message)})
            except KeyError:
                self.put({"id": message["id"], "type": "result", "success": False,
                          "error": {"code": "config_not_found", "message": "No config found."}})

    def put(self, message):
        """In two pieces with a ping between, and with the long form of the length: all of that may come."""
        data = json.dumps(message).encode()
        first, second = data[:5], data[5:]
        self.wfile.write(bytes([0x01, len(first)]) + first + b"\x89\x02hi" + bytes([0x80, 127]) + struct.pack(">Q", len(second)) + second)

    def take(self):
        while True:
            head = self.rfile.read(2)
            if len(head) < 2:
                return None
            size = head[1] & 0x7F
            if size > 125:
                size = struct.unpack(">H" if size == 126 else ">Q", self.rfile.read(2 if size == 126 else 8))[0]
            mask, data = self.rfile.read(4), self.rfile.read(size)
            data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            if head[0] & 0x0F == 1:
                return json.loads(data)
            assert head[0] & 0x0F == 10 and data == b"hi"       # the answer to the ping


@pytest.fixture
def tool(tmp_path, monkeypatch, capsys):
    loader = importlib.machinery.SourceFileLoader("household_ha_main", str(TOOL / "household-ha"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    main = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, loader.name, main)
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    loader.exec_module(main)
    monkeypatch.syspath_prepend(str(TOOL))
    import household_ha_ui as ui
    monkeypatch.setattr(ui, "HIDDEN", set())
    monkeypatch.setattr(ui.time, "sleep", lambda s: None)

    config = tmp_path / "config"
    staged = tmp_path / "staging" / "ha-config"
    keep = tmp_path / "keep"
    for folder in (config, staged, keep):
        folder.mkdir(parents=True)
    (keep / "token").write_text("the-token")
    house = House(config)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), type("Bound", (Server,), {"house": house}))
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    main.STAGING, main.CONFIG, main.KEEP = str(tmp_path / "staging"), str(config), str(keep)
    main.URL = f"http://127.0.0.1:{server.server_port}/manifest.json"
    main.SETTINGS = {"assistant_user": "helper", "people": ["Kim", "Robin"]}

    class Tool:
        def __init__(self):
            self.house, self.keep, self.ui, self.main = house, keep, ui, main

        def write(self, name, text):
            (staged / f"{name}.yaml").write_text(text)

        def run(self, *args, code=0):
            """One call; everything it says."""
            capsys.readouterr()
            try:
                ui.main(main, list(args))
                got = 0
            except SystemExit as e:
                got = e.code
            out = "".join(capsys.readouterr())
            assert got == code, out
            return out

        def do(self, *args, code=0):
            fits = re.search(r"--apply (\w+)", self.run(*args))[1]
            return self.run(*args, "--apply", fits, "--asked", ASKED, code=code)

        @property
        def log(self):
            return (keep / "log").read_text()

    yield Tool()
    server.shutdown()
    server.server_close()


def flow_of(text):
    return re.search(r"answer (\w{6})", text)[1]


# ---- pages


def test_nothing_changes_without_the_code_and_who_asked(tool):
    tool.write("card", "type: tile\nentity: light.lamp\n")
    add = ("overview", "add", "--card", "card", "--to", "1.2")
    shown = tool.run(*add)
    fits = re.search(r"--apply (\w+)", shown)[1]
    assert "Nothing has been changed yet" in shown and "Lamp" in shown
    assert "--asked" in tool.run(*add, "--apply", fits, code=2)
    assert "Kim, Robin" in tool.run(*add, "--apply", fits, "--asked", "A stranger, Jan 3: do it", code=2)
    assert tool.house.pages["lovelace"] == CARDS
    tool.house.pages["lovelace"]["views"][1]["title"] = "Somebody was here"
    assert "doesn't fit" in tool.run(*add, "--apply", fits, "--asked", ASKED, code=2)
    tool.do(*add)
    assert tool.house.pages["lovelace"]["views"][0]["sections"][1]["cards"] == [{"type": "tile", "entity": "light.lamp"}]


def test_records_stay_in_order_when_the_second_turns(tool, monkeypatch):
    """The name of a record is its place in the order: read from one look at the clock, not from two."""
    real, now = time, [1_800_000_000_999_996_000]

    def tick():
        now[0] += 1000
        return now[0]
    monkeypatch.setattr(tool.ui, "h", tool.main)
    monkeypatch.setattr(tool.ui, "time", types.SimpleNamespace(
        time_ns=tick, strftime=lambda form, at=None: real.strftime(form, at or real.localtime(tick() // 10**9)),
        localtime=real.localtime))
    at = [tool.ui.keep("pages", {"done": True, "n": n})["at"] for n in range(6)]
    assert at == sorted(set(at))
    assert [r["n"] for r in tool.ui.records("pages")] == [5, 4, 3, 2, 1, 0]


def test_add_change_move_remove_and_all_the_way_back(tool):
    tool.write("card", "type: markdown\ncontent: Hello\n")
    tool.write("view", "title: New name\nicon: mdi:flower\n")
    tool.do("overview", "add", "--card", "card", "--to", "2.1", "--at", "1")          # into a stack
    tool.do("overview", "move", "2.1.1", "--to", "1.new")
    tool.do("overview", "change", "2", "--view", "view")
    tool.do("overview", "move", "2", "--at", "1")
    tool.do("overview", "remove", "1.1")
    page = tool.house.pages["lovelace"]
    assert page["views"][0] == {"title": "New name", "icon": "mdi:flower", "cards": []}
    assert page["views"][1]["sections"][2] == {"type": "grid", "cards": [{"type": "markdown", "content": "Hello"}]}
    for _ in range(5):
        tool.do("overview", "undo")
    assert tool.house.pages["lovelace"] == CARDS
    assert "no change of mine" in tool.run("overview", "undo", code=2)


def test_undo_does_not_run_over_somebody_elses_change(tool):
    tool.do("overview", "remove", "1.1.1")
    tool.house.pages["lovelace"]["views"][1]["title"] = "By hand"
    assert "somebody has changed" in tool.run("overview", "undo", code=2)


def test_a_page_that_was_not_kept_goes_back(tool):
    tool.house.loses_saves = True
    assert "put the old one back" in tool.do("overview", "remove", "1.1.1", code=4)
    assert "no change of mine" in tool.run("overview", "undo", code=2)


@pytest.mark.parametrize("card", [
    "type: tile\nentity: lock.door\n", "type: tile\nentity: cover.big_door\n", "type: tile\nentity: switch.cam_record\n",
    "type: button\ntap_action: {action: perform-action, perform_action: camera.turn_off}\n", "type: alarm-panel\n"])
def test_locks_alarm_garage_and_recording_need_the_extra_option(tool, card):
    tool.write("card", card)
    add = ("overview", "add", "--card", "card", "--to", "1.2")
    shown = tool.run(*add)
    assert "--security-ok" in shown
    assert "--security-ok" in tool.run(*add, "--apply", re.search(r"--apply (\w+)", shown)[1], "--asked", ASKED, code=2)
    tool.do(*add, "--security-ok")


def test_a_clock_is_not_a_lock(tool):
    tool.write("card", "type: tile\nentity: sensor.clock\n")
    assert "--security-ok" not in tool.run("overview", "add", "--card", "card", "--to", "1.2")
    assert "--security-ok" in tool.run("overview", "remove", "1.1.2")


def test_mistakes_in_a_card_are_named(tool):
    for text, says in (("type: tile\nentity: light.lmp\n", "Perhaps: light.lamp"), ("- a\n", "one mapping"),
                       ("entity: light.lamp\n", "needs a 'type:'"), ("type: iframe\nurl: http://a:b@c/\n", "password or key"),
                       ("type: x\nat: 2026-01-01\n", "quotes")):
        tool.write("card", text)
        assert says in tool.run("overview", "add", "--card", "card", "--to", "1.2", code=2)
    tool.write("card", "type: tiel\nentity: light.lamp\n")
    assert "don't know the card type 'tiel'" in tool.run("overview", "add", "--card", "card", "--to", "1.2")
    assert "Say which one: 1.1, 1.2 or 1.new" in tool.run("overview", "add", "--card", "card", "--to", "1", code=2)


def test_the_automatic_overview_only_with_the_option(tool):
    tool.house.core = {}
    tool.house.boards.pop(0)
    assert "is automatic" in tool.run("overview", "show")
    assert "automatic page" in tool.run("overview", "remove", "1", code=2)
    assert "--stop-automatic-updates" in tool.run("overview", "take-control")
    tool.do("overview", "take-control", "--stop-automatic-updates")
    assert tool.house.core == {"default_panel": "our-overview"}
    section = tool.house.pages["our-overview"]["views"][0]["sections"][0]
    assert section["cards"] == [{"type": "heading", "heading": "Kitchen"}, {"type": "tile", "entity": "light.lamp"}]
    assert "lock.door" not in json.dumps(tool.house.pages["our-overview"])
    tool.do("overview", "undo")
    assert tool.house.core == {} and [b["url_path"] for b in tool.house.boards] == ["map", "file-page"]


def test_other_kinds_of_pages(tool):
    assert "in a file" in tool.run("overview", "remove", "1", "--dashboard", "file-page", code=2)
    tool.do("overview", "take-control", "--stop-automatic-updates", "--dashboard", "map")
    assert "views" in tool.house.pages["map"]
    tool.do("overview", "undo")
    assert tool.house.pages["map"] == {"strategy": {"type": "map"}}


# ---- integrations


def test_a_needed_password_is_left_to_people(tool):
    out = tool.do("integrations", "add", "box")
    assert "Missing: password" in out and "themselves in Home Assistant" in out
    assert tool.house.flows == {} and tool.house.sent == []


def test_set_up_and_switched_off_again(tool):
    flow = flow_of(tool.do("integrations", "add", "easybox"))
    assert "still needed: host" in tool.run("integrations", "answer", flow, code=2)
    assert "works" in tool.do("integrations", "answer", flow, "host=10.0.0.7")
    assert tool.house.sent == [{"host": "10.0.0.7"}]
    tool.do("integrations", "undo")
    assert [e["disabled_by"] for e in tool.house.entries] == [None, "user"]


def test_home_assistants_reason_when_it_ends_it(tool):
    flow = flow_of(tool.do("integrations", "add", "easybox"))
    assert "already_configured" in tool.do("integrations", "answer", flow, "host=10.0.0.5", code=2)


def test_a_password_stays_unseen_in_options_and_undo(tool):
    out = tool.do("integrations", "options", "Box")
    flow = flow_of(out)
    out += tool.run("integrations", "answer", flow, "host=10.0.0.6", "room=")
    out += tool.do("integrations", "answer", flow, "host=10.0.0.6", "room=")
    assert tool.house.options["01AAAAAABOX001"] == {"host": "10.0.0.6", "password": PASSWORD}
    out += tool.do("integrations", "undo")
    assert tool.house.options["01AAAAAABOX001"] == {"host": "10.0.0.5", "password": PASSWORD, "room": "Attic"}
    assert "compared with the copy from before" in out
    assert PASSWORD not in out + tool.log
    for record in tool.keep.glob("setups/*"):
        assert record.stat().st_mode & 0o077 == 0
        assert PASSWORD not in (record / "record.json").read_text()


def test_secrets_are_not_taken_and_not_repeated(tool):
    flow = flow_of(tool.do("integrations", "options", "Box"))
    out = tool.run("integrations", "answer", flow, "password=hunter2", code=2)
    out += tool.run("integrations", "answer", flow, "host=http://me:hunter2@10.0.0.6", code=2)
    out += tool.run("integrations", "abort", flow, "--asked", "Kim, Jan 3: the password is hunter2", code=2)
    assert "never in here" in out and "hunter2" not in out + tool.log


@pytest.mark.parametrize(("name", "secret"), [
    ("password", True), ("apiKey", True), ("api_key", True), ("access_token", True), ("pin", True), ("Verification code", True),
    ("psk", True), ("host", False), ("country_code", False), ("keyboard", False), ("pinned", False), ("author", False)])
def test_which_names_are_secrets(tool, name, secret):
    assert tool.ui.is_secret({"name": name, "type": "string"}, "") is secret


def test_a_password_field_by_its_kind(tool):
    assert tool.ui.is_secret({"name": "x", "selector": {"text": {"type": "password"}}}, "")
    assert not tool.ui.is_secret({"name": "use_password", "type": "boolean"}, "")


def test_no_way_to_remove(tool):
    assert "integrations list" in tool.run("integrations", "remove", "Box", code=1)
    assert "works again" in tool.do("integrations", "reload", "Box")


# ---- repairs and the rest


def test_repairs(tool):
    assert "Box is old" in tool.run("repairs", "list")
    assert "no repair for" in tool.run("repairs", "fix", "box/worn", code=2)
    flow = flow_of(tool.do("repairs", "fix", "box/old"))
    assert "can't be taken back" in tool.run("repairs", "answer", flow)
    assert "gone from the list" in tool.do("repairs", "answer", flow)
    assert "is old" not in tool.run("repairs", "list")


def test_every_call_is_written_down_without_values(tool):
    tool.run("overview", "show")
    flow = flow_of(tool.do("integrations", "options", "Box"))
    tool.do("integrations", "answer", flow, "host=10.9.8.7")
    lines = tool.log.splitlines()
    assert len(lines) == 5
    assert "overview show | asked: nobody named | ok" in lines[0]
    assert "host=…" in lines[4] and "Kim, Jan 3" in lines[4] and "10.9.8.7" not in tool.log


def test_not_while_it_starts_and_not_without_a_login(tool):
    tool.house.state = "STARTING"
    assert "still starting" in tool.run("overview", "undo", code=3)
    (tool.keep / "token").write_text("another")
    assert "doesn't accept my login" in tool.run("overview", "show", code=3)
    (tool.keep / "token").unlink()
    assert "no login of my own" in tool.run("overview", "show", code=3)


def test_the_login_is_not_for_the_assistant(tool, monkeypatch):
    monkeypatch.setenv("SUDO_USER", "helper")
    with pytest.raises(SystemExit):
        tool.main.installer_only()
    monkeypatch.setenv("SUDO_USER", "owner")
    tool.main.installer_only()
    tool.main.SETTINGS = {}
    with pytest.raises(SystemExit):
        tool.main.installer_only()


def test_the_scripts_are_well_formed():
    for script in ("install.sh", "uninstall.sh", "test/real-ha.sh"):
        subprocess.run(["bash", "-n", str(TOOL / script)], check=True)
