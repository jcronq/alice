"""The part of household-ha that talks to the running Home Assistant: pages,
integrations, repairs. Python 3.10, standard library and yaml only.

Everything goes through Home Assistant's own API, never into .storage; that
folder is only read, for backups and to check an undo. Three rules hold everywhere:

* A change is shown first and gets a code. Only ``--apply CODE`` does it, and the
  code fits only that change to what was there when it was shown.
* Text leaves only through ``say`` and ``stop``, which take secrets out.
* Every call is logged, with the names of what was filled in, not the values.
"""
import base64
import copy
import difflib
import getpass
import hashlib
import json
import os
import re
import shutil
import socket
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import yaml

USAGE = """\
household-ha overview, integrations, repairs: what is otherwise clicked together in Home Assistant.

Only for what somebody in this house asked for. Every change is first shown and changes nothing;
the same command with --apply CODE does it (the code is printed). Then it also needs
  --asked "<who, when: their words>"
and, when it touches locks, the alarm, the garage or cameras' recording,
  --security-ok       only if they asked for exactly that
Every call is logged. Passwords, keys and codes never go in here: people type them in Home Assistant.

  overview show [2.1.3]                    the page with an address for each part; or one part as YAML
  overview add --card NAME --to 2.1 [--at 1]     a card (staging/ha-config/NAME.yaml) into view 2, section 1
  overview add --view NAME [--at 1]        a view; "--to 2.new" puts a card into a new section
  overview change 2.1.3 --card NAME        replace a card
  overview change 2 --view NAME            change a view's title, icon ...; its cards stay
  overview move 2.1.3 --to 2.2 [--at 1]    move a card; "move 2 --at 1" moves a view
  overview remove 2.1.3                    take out a card, section or view
  overview take-control --stop-automatic-updates [--title T]     own page instead of the automatic one
  overview undo                            take back the last change (again: the one before)
  All take --dashboard PATH for another page than the one that opens first.

  integrations list                        what is set up, what works, what was found and waits
  integrations add DOMAIN                  start setting one up ("integrations continue FLOW" for one that was found)
  integrations options ENTRY               start changing its options
  integrations reconfigure ENTRY           start changing its address and the like
  integrations form FLOW                   the present questions again
  integrations answer FLOW name=value ...  fill them in; "name=" empties one; --choose X in a menu
  integrations abort FLOW                  stop without finishing
  integrations reload ENTRY                start one again
  integrations undo                        take back the last change (a new one is switched off, not removed)

  repairs list | repairs show ID           what is wrong and what it means
  repairs fix ID                           start its repair; then form, answer and abort as above
"""

FLOWS = {"config": "/api/config/config_entries/flow",
         "options": "/api/config/config_entries/options/flow",
         "repair": "/api/repairs/issues/fix"}
ADD_PAGE = "Settings > Devices & services > Add integration"

# Cards Home Assistant's own pages know (frontend, create-card-element.ts). Others only get a warning.
CARDS = set("""alarm-panel alert area button calendar clock conditional date distribution entities entity
entity-button entity-filter gauge glance grid heading history-graph home-summary horizontal-stack humidifier
iframe light logbook map markdown media-control picture picture-elements picture-entity picture-glance
plant-status repairs sensor shopping-list shortcut statistic statistics-graph thermostat tile timer-list
todo-list toggle-group updates vertical-stack weather-forecast discovered-devices""".split())

SECRET_NAME = re.compile(
    r"(?<![a-z])(pass(word|wort|phrase|code|wd|key)?|pwd|pin|psk|secret|token|bearer|credentials?|otp|totp|mfa|2fa|"
    r"code|cookie|session|auth|key|api ?key)s?(?![a-z])")
NOT_SECRET = re.compile(r"(?<![a-z])(country|language|zip|postal|post|area|region|currency) codes?(?![a-z])")
SECRET_IN_VALUE = re.compile(r"://[^/\s@]+@|[?&](token|key|api_?key|sig|signature|password|auth|code|secret)=", re.I)
SECRET_IN_WORDS = re.compile(r"\b(pass(word|code|wort)|pin|code|key|token|secret)\b\s*(is|ist|:|=)\s*\S", re.I)
SECURITY_WORD = re.compile(
    r"(?<![a-z])(locks?|unlock|alarm|garage|gate|siren|record(ing|ings|s)?|motion detection|privacy( mode)?)(?![a-z])")
SECURITY_DOMAINS = set("""abode august alarmdecoder alarmo blink bosch_alarm elkm1 envisalink frigate gogogate2 homematicip_cloud
ialarm igloohome keymitt_ble linear_garage_door manual myq nuki nuki_ng onvif generic reolink ring schlage simplisafe
tedee totalconnect unifiprotect verisure yale yalexs_ble yale_smart_alarm switchbot_lock""".split())

h = None            # the main program: paths, die, log, staged
HIDDEN = set()      # secret values met on the way; never printed


# ---- what is said and written down ------------------------------------------

def clean(text):
    text = str(text)
    for value in sorted(HIDDEN, key=len, reverse=True):
        text = text.replace(value, "***")
    text = re.sub(r"://[^/\s@]+@", "://***@", text)
    text = re.sub(r"([?&](?:token|key|api_?key|sig|signature|password|auth|code|secret|state)=)[^&\s]+", r"\1***",
                  text, flags=re.I)
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", text)


def say(text=""):
    print(clean(text))


def stop(text, code=2):
    h.die(clean(text), code)


def hide(value):
    if isinstance(value, (list, dict)):
        for one in value.values() if isinstance(value, dict) else value:
            hide(one)
    elif len(str(value)) >= 3 and not isinstance(value, bool):
        HIDDEN.add(str(value))


def words_of(name):
    """camelCase, snake_case and labels to words, for the patterns above."""
    return re.sub(r"[\W_]+", " ", re.sub(r"([a-z])([A-Z])", r"\1 \2", str(name))).lower()


def names_secret(name):
    return bool(SECRET_NAME.search(NOT_SECRET.sub(" ", words_of(name))))


# ---- the connection ----------------------------------------------------------

class Refused(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class HomeAssistant:
    def __init__(self, token=None):
        self.url = h.URL.rsplit("/", 1)[0]
        self.token = token or read_token()
        HIDDEN.add(self.token)
        self.sock, self.buffer, self.count = None, b"", 0
        self.cache = {}

    # A small WebSocket client: only to this machine, text only, no compression.
    def connect(self):
        at = urllib.parse.urlsplit(self.url)
        try:
            self.sock = socket.create_connection((at.hostname, at.port or 80), timeout=60)
            key = base64.b64encode(os.urandom(16)).decode()
            self.sock.sendall((f"GET /api/websocket HTTP/1.1\r\nHost: {at.netloc}\r\nUpgrade: websocket\r\n"
                               f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                               "Sec-WebSocket-Version: 13\r\n\r\n").encode())
            while b"\r\n\r\n" not in self.buffer:
                self.more()
            head, self.buffer = self.buffer.split(b"\r\n\r\n", 1)
            if b" 101 " not in head.split(b"\r\n")[0] + b" ":
                stop("Home Assistant doesn't take the connection. Is it still starting?", 3)
            self.receive()
            self.send({"type": "auth", "access_token": self.token})
            if self.receive().get("type") != "auth_ok":
                stop("Home Assistant doesn't accept my login any more. Whoever set me up has to run "
                     "'household-ha login' again.", 3)
        except OSError as e:
            stop(f"Home Assistant doesn't answer ({e.__class__.__name__}). See 'household-ha status'.", 3)

    def more(self):
        data = self.sock.recv(65536)
        if not data:
            raise ConnectionError
        self.buffer += data

    def take(self, n):
        while len(self.buffer) < n:
            self.more()
        data, self.buffer = self.buffer[:n], self.buffer[n:]
        return data

    def frame(self, opcode, data):
        size = len(data)
        head = bytes([0x80 | opcode]) + (
            bytes([0x80 | size]) if size < 126 else
            bytes([0xFE]) + struct.pack(">H", size) if size < 65536 else bytes([0xFF]) + struct.pack(">Q", size))
        mask = os.urandom(4)
        long_mask = (mask * (size // 4 + 1))[:size]
        body = (int.from_bytes(data, "big") ^ int.from_bytes(long_mask, "big")).to_bytes(size, "big")
        self.sock.sendall(head + mask + body)

    def send(self, message):
        self.frame(1, json.dumps(message).encode())

    def receive(self):
        whole = b""
        while True:
            first, second = self.take(2)
            size = second & 0x7F
            if size == 126:
                size = struct.unpack(">H", self.take(2))[0]
            elif size == 127:
                size = struct.unpack(">Q", self.take(8))[0]
            data = self.take(size)
            opcode = first & 0x0F
            if opcode == 8:
                raise ConnectionError
            if opcode == 9:
                self.frame(10, data)
            elif opcode in (0, 1, 2):
                whole += data
                if first & 0x80:
                    return json.loads(whole)

    def ask(self, kind, **more):
        """One WebSocket command and its result."""
        if self.sock is None:
            self.connect()
        self.count += 1
        try:
            self.send({"id": self.count, "type": kind, **more})
            while True:
                answer = self.receive()
                if answer.get("id") == self.count and answer.get("type") == "result":
                    break
        except OSError as e:
            stop(f"the connection to Home Assistant broke off ({e.__class__.__name__}). Look before you repeat it.", 3)
        if not answer["success"]:
            raise Refused(answer["error"].get("code"), answer["error"].get("message") or "no reason given")
        return answer["result"]

    def once(self, kind, **more):
        key = json.dumps([kind, more], sort_keys=True)
        if key not in self.cache:
            self.cache[key] = self.ask(kind, **more)
        return self.cache[key]

    def rest(self, method, path, body=None):
        """Setup screens and repairs have no WebSocket commands, only these addresses."""
        request = urllib.request.Request(self.url + path, method=method,
                                         data=None if body is None else json.dumps(body).encode())
        request.add_header("Authorization", f"Bearer {self.token}")
        request.add_header("Content-Type", "application/json")
        try:
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=120) as r:
                return r.status, json.loads(r.read() or b"null")
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                return e.code, json.loads(raw)
            except ValueError:
                return e.code, {"message": raw.decode(errors="replace")[:300]}
        except OSError as e:
            stop(f"Home Assistant didn't answer ({e.__class__.__name__}). Look before you repeat it.", 3)

    def texts(self, category, domain):
        """Home Assistant's own words for its screens."""
        try:
            return self.once("frontend/get_translations", language="en", category=category,
                             integration=[domain])["resources"]
        except Refused:
            return {}

    def states(self):
        if "states" not in self.cache:
            self.cache["states"] = {s["entity_id"]: s for s in self.ask("get_states")}
        return self.cache["states"]

    def name(self, entity_id):
        return self.states().get(entity_id, {}).get("attributes", {}).get("friendly_name") or entity_id

    def ready(self):
        """Before a change: not while it starts, and not in recovery mode."""
        now = self.ask("get_config")
        if now.get("recovery_mode"):
            stop("Home Assistant is in recovery mode; nothing can be changed. Tell whoever looks after it.", 3)
        if now.get("state") != "RUNNING":
            stop("Home Assistant is still starting. Try again in a minute.", 3)


def token_file():
    return f"{h.KEEP}/token"


def read_token():
    try:
        with open(token_file()) as f:
            return f.read().strip()
    except OSError:
        stop("I have no login of my own in Home Assistant yet. Whoever set me up runs 'household-ha login'.", 3)


def login():
    """By whoever installs this: a token of a Home Assistant administrator, typed in and not shown."""
    print("Needed: a long-lived access token of an administrator in Home Assistant, best of a user made for this\n"
          "(Settings > People > Users; then sign in as that user: profile > Security > Long-lived access tokens).")
    token = getpass.getpass("Token (not shown while you paste it): ").strip()
    if not token:
        stop("nothing entered; nothing was changed")
    who = HomeAssistant(token).ask("auth/current_user")
    if not who.get("is_admin"):
        stop("that user is no administrator; Home Assistant allows none of this. Nothing was changed.")
    with open(os.open(f"{token_file()}.new", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write(token)
    os.replace(f"{token_file()}.new", token_file())
    say(f"OK: signed in as {who['name']}. The token is in a file only root can read.")


def logout():
    if os.path.exists(token_file()):
        os.unlink(token_file())
    say("The token is gone from this machine. Also delete it in Home Assistant: profile > Security.")


# ---- shown first, done only with the code ---------------------------------------

def fits(opts, state, lines, security=(), extra=()):
    """Show what would change. True only if this very change, to what is there now, may be done."""
    code = hashlib.sha256(json.dumps(state, sort_keys=True, default=str).encode()).hexdigest()[:8]
    missing = list(extra)
    if security and not opts.security_ok:
        missing.append("--security-ok, only if they asked for exactly this: it touches " + ", ".join(security))
    if not opts.asked:
        missing.append('--asked "<who, when: their words>"')
    if opts.apply == code and not missing:
        return True
    for line in lines:
        say(line)
    if opts.apply:
        opts.result = "refused"
        stop("Nothing was changed. " + ("Still needed: " + "; ".join(missing) if missing else
                                        "The code doesn't fit: something is different from when it was shown. "
                                        f"If the above is still right: --apply {code}"))
    opts.result = "shown"
    say(f"Nothing has been changed yet. To do it, the same again with --apply {code}")
    for one in missing:
        say(f"  and {one}")
    return False


def check_asked(asked):
    if len(asked) < 10:
        stop('--asked needs who asked, when, and their words: --asked "Kim, Jan 3: ..."')
    if SECRET_IN_WORDS.search(asked) or SECRET_IN_VALUE.search(asked):
        stop("--asked seems to contain a password or code. Leave that out. It has already been in a command line: "
             "tell its owner to change it.")
    people = h.SETTINGS.get("people") or []
    if people and not any(re.match(rf"\s*{re.escape(p)}\b", asked, re.I) for p in people):
        stop(f"--asked has to begin with who asked, one of: {', '.join(people)}")


def keep(folder, record, storage=()):
    """A record of a change, with what was there before it. Root only."""
    base = f"{h.KEEP}/{folder}"
    now = time.time_ns() // 1000       # one look at the clock: with two, the second can turn in between
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now // 1000000)) + f"-{now % 1000000:06d}"
    os.makedirs(f"{base}/{stamp}", mode=0o700)
    for name in storage:
        if os.path.isfile(f"{h.CONFIG}/{name}"):
            shutil.copy(f"{h.CONFIG}/{name}", f"{base}/{stamp}/{os.path.basename(name)}")
            os.chmod(f"{base}/{stamp}/{os.path.basename(name)}", 0o600)
    record["at"] = stamp
    write_record(folder, record)
    # Copies of Home Assistant's settings have its passwords in them, so there are fewer of those.
    for old in sorted(os.listdir(base))[:-10 if storage else -50]:
        shutil.rmtree(f"{base}/{old}")
    return record


def write_record(folder, record):
    path = f"{h.KEEP}/{folder}/{record['at']}/record.json"
    with open(os.open(f"{path}.new", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        json.dump(record, f)
    os.replace(f"{path}.new", path)


def records(folder):
    """Newest first, without those taken back."""
    base, found = f"{h.KEEP}/{folder}", []
    for stamp in sorted(os.listdir(base) if os.path.isdir(base) else [], reverse=True):
        try:
            with open(f"{base}/{stamp}/record.json") as f:
                record = json.load(f)
        except (OSError, ValueError):
            continue
        if record.get("done") and not record.get("undone"):
            found.append(record)
    return found


def when(record):
    return time.strftime("%b %d, %H:%M", time.strptime(record["at"][:15], "%Y%m%d-%H%M%S"))


# ---- locks, alarm, garage, recording ----------------------------------------------

def guarded(ha, entity_id, cameras=False):
    """Is this a lock, the alarm, a garage door or a switch for a camera's recording?"""
    domain = entity_id.split(".")[0]
    if domain in ("lock", "alarm_control_panel", "siren"):
        return True
    if domain == "camera":
        return cameras
    seen = ha.states().get(entity_id, {}).get("attributes", {})
    if domain == "cover" and seen.get("device_class") in ("garage", "gate"):
        return True
    return domain not in ("sensor", "binary_sensor", "event", "image") and \
        bool(SECURITY_WORD.search(words_of(f"{entity_id} {seen.get('friendly_name', '')}")))


def guarded_in(ha, node):
    """The same for everything a card or view mentions."""
    found = []

    def walk(one):
        if isinstance(one, dict):
            for key, value in one.items():
                walk(value)
                if key in ("action", "service", "perform_action") and isinstance(value, str) and re.match(
                        r"(lock|alarm_control_panel|siren|camera|homeassistant|shell_command)\.", value):
                    found.append(value)
        elif isinstance(one, list):
            for value in one:
                walk(value)
        elif isinstance(one, str):
            if re.fullmatch(r"[a-z_]+\.[a-z0-9_]+", one):
                if guarded(ha, one):
                    found.append(ha.name(one))
            elif SECURITY_WORD.search(words_of(one)) and len(one) < 80:
                found.append(f"'{one}'")
    walk(node)
    return sorted(set(found))


def guarded_behind(ha, domain, entry_id=None):
    """Of an integration: what it holds of that kind, or that it is made for it."""
    entities = [e["entity_id"] for e in ha.once("config/entity_registry/list")
                if (e.get("config_entry_id") == entry_id if entry_id else e.get("platform") == domain)]
    found = [ha.name(e) for e in entities if guarded(ha, e, cameras=True)]
    if not found and domain in SECURITY_DOMAINS:
        found = [f"{domain} (made for locks, alarms, garages or cameras)"]
    return found[:6]


# ---- pages ---------------------------------------------------------------------------

class Page:
    """One dashboard as it is now. kind: stored, empty, strategy, home or yaml."""

    def __init__(self, ha, path=None):
        self.ha = ha
        core = ha.ask("frontend/get_system_data", key="core")["value"] or {}
        self.default = core.get("default_panel") or "home"
        self.panels = ha.ask("get_panels")
        if self.default == "lovelace" and not (self.panels.get("lovelace") or {}).get("config"):
            self.default = "home"          # as Home Assistant's own pages decide it
        self.all = {d["url_path"]: d for d in ha.ask("lovelace/dashboards/list")}
        self.path = path or self.default
        self.config = None
        if self.path == "home":
            self.kind, self.title = "home", "Overview"
            return
        if self.path not in self.all:
            stop(f"there is no page '{self.path}' that I can change. There are: {', '.join(self.all) or 'none'}")
        self.title = self.all[self.path].get("title") or self.path
        self.config = self.read()
        self.kind = ("yaml" if self.all[self.path].get("mode") == "yaml" else "empty" if self.config is None else
                     "strategy" if "strategy" in self.config else "stored")

    def read(self):
        try:
            return self.ha.ask("lovelace/config", url_path=self.path, force=False)
        except Refused as e:
            if e.code == "config_not_found":
                return None
            raise

    def editable(self):
        """A copy to change, or a clear reason why not."""
        if self.kind in ("home", "strategy"):
            stop(f"'{self.title}' is an automatic page: Home Assistant puts it together by itself and keeps it up to "
                 "date, so there are no cards of its own to change. If they want a page of their own instead: "
                 "'overview take-control'. After that, new devices no longer appear on it by themselves.")
        if self.kind == "yaml":
            stop(f"'{self.title}' is written by its owner in a file. I can't change that one.")
        return copy.deepcopy(self.config) if self.config else {"views": []}


def number(text, what="a position"):
    if not re.fullmatch(r"[1-9]\d{0,2}", str(text)):
        stop(f"'{text}' is not {what}: a number from 1")
    return int(text)


def children(node, is_view):
    """The list of what is inside, and what that is."""
    if "strategy" in node:
        stop("that part is automatic: Home Assistant fills it by itself")
    if is_view and (node.get("type") == "sections" or "sections" in node):
        return node.setdefault("sections", []), "section"
    if not is_view and "cards" not in node:
        return None, None
    return node.setdefault("cards", []), "card"


def find(config, address):
    """(list it is in, index, itself, what it is) for '2', '2.1' or '2.1.3'."""
    inside, what = config.setdefault("views", []), "view"
    steps = address.split(".")
    for depth, step in enumerate(steps):
        at = number(step, "an address like 2.1.3") - 1
        if inside is None or at >= len(inside):
            stop(f"there is no {what or 'card'} {'.'.join(steps[:depth + 1])}; see 'overview show'")
        node = inside[at]
        if depth == len(steps) - 1:
            return inside, at, node, what
        inside, what = children(node, what == "view")
    raise AssertionError


def place_in(config, address):
    """The list a card can be put into."""
    new = address.endswith(".new")
    _, _, node, what = find(config, address[:-4] if new else address)
    inside, kind = children(node, what == "view")
    if new:
        if kind != "section":
            stop("only a view with sections can have a new section")
        inside.append({"type": "grid", "cards": []})
        return inside[-1]["cards"]
    if inside is None:
        stop(f"{address} is a card that can't hold others")
    if kind == "section":
        stop(f"view {address} has sections. Say which one: "
             + ", ".join(f"{address}.{i + 1}" for i in range(len(inside))) + f"{' or ' if inside else ''}{address}.new")
    return inside


def entities_in(node, found=None):
    found = [] if found is None else found
    if isinstance(node, dict):
        for key, value in node.items():
            if key in ("entity", "entity_id", "camera_image") and isinstance(value, str):
                found.append(value)
            elif key in ("entity", "entity_id", "entities") and isinstance(value, list):
                found += [v for v in value if isinstance(v, str)]
                entities_in([v for v in value if not isinstance(v, str)], found)
            else:
                entities_in(value, found)
    elif isinstance(node, list):
        for value in node:
            entities_in(value, found)
    return list(dict.fromkeys(found))


def in_words(ha, card):
    if not isinstance(card, dict):
        return str(card)
    title = card.get("title") or card.get("heading") or card.get("name")
    names = [ha.name(e) for e in entities_in(card)]
    text = f"{card.get('type', 'card')}" + (f" \"{title}\"" if isinstance(title, str) else "")
    return text + (f": {', '.join(names[:4])}{f' and {len(names) - 4} more' if len(names) > 4 else ''}" if names else "")


def view_words(view, at):
    name = view.get("title") or view.get("path") or f"number {at + 1}"
    return f"view \"{name}\""


def count_cards(node):
    if isinstance(node, list):
        return sum(map(count_cards, node))
    if not isinstance(node, dict):
        return 0
    return len(node.get("cards") or []) + sum(count_cards(s) for s in [*node.get("sections", []), *node.get("views", [])])


def show_page(ha, page, address):
    if address:
        thing = find(page.editable(), address)[2]
        say(yaml.safe_dump(thing, sort_keys=False, allow_unicode=True).rstrip())
        return
    say(f"The page that opens first: {page.default}, unless somebody has chosen another in their own profile "
        "(I can't see that).")
    others = [f"{p} (\"{d.get('title')}\"{', a file' if d.get('mode') == 'yaml' else ''})" for p, d in page.all.items()]
    say(f"Pages that can be changed: {', '.join(others) or 'none yet'}\n")
    if page.kind in ("home", "strategy"):
        say(f"'{page.title}' ({page.path}) is automatic: Home Assistant puts it together and keeps it up to date. "
            "It has no cards that could be changed. 'overview take-control' makes a page of their own instead.")
        return
    config = page.config or {"views": []}
    say(f"'{page.title}' ({page.path}){': nothing on it yet' if not config.get('views') else ''}")

    def walk(nodes, address, what):
        for i, node in enumerate(nodes):
            here = f"{address}.{i + 1}" if address else str(i + 1)
            pad = "  " * here.count(".")
            if not isinstance(node, dict):
                continue
            if what == "view":
                more = [w for w in (node.get("type"), "automatic" if "strategy" in node else "",
                                    f"{len(node['badges'])} badges" if node.get("badges") else "") if w]
                say(f"{here}  {view_words(node, i)}" + (f" ({', '.join(more)})" if more else ""))
            elif what == "section":
                say(f"{pad}{here}  section" + (f" \"{node['title']}\"" if node.get("title") else "")
                    + (" (automatic)" if "strategy" in node else ""))
            else:
                say(f"{pad}{here}  {in_words(ha, node)}")
            if "strategy" not in node:
                inside, kind = children(node, what == "view")
                walk(inside or [], here, kind)
    walk(config.get("views") or [], "", "view")


def differences(old, new, path=""):
    """What is different, a line each."""
    if isinstance(old, dict) and isinstance(new, dict):
        lines = []
        for key in dict.fromkeys([*old, *new]):
            lines += differences(old.get(key), new.get(key), f"{path}{'.' if path else ''}{key}")
        return lines
    if old == new:
        return []

    def brief(value):
        text = json.dumps(value, ensure_ascii=False)
        return text if len(text) < 160 else text[:157] + "..."
    if old is None:
        return [f"  {path}: new, {brief(new)}"]
    return [f"  {path}: {brief(old)} is taken out"] if new is None else [f"  {path}: {brief(old)} becomes {brief(new)}"]


def staged_mapping(name):
    if not h.NAME_RE.match(name):
        stop("need a file name: small letters, digits and _, without .yaml")
    try:
        doc = yaml.safe_load(h.staged(name))
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        stop(f"{name}.yaml is not valid YAML{f', line {mark.line + 1}' if mark else ''}")
    try:
        doc = json.loads(json.dumps(doc))       # exactly what Home Assistant will keep
    except (TypeError, ValueError, RecursionError):
        stop(f"{name}.yaml has something that can't be kept on a page (a bare date or time? put it in quotes)")
    if not isinstance(doc, dict) or not doc:
        stop(f"{name}.yaml has to be one mapping (type: ..., entity: ...), not a list")
    if SECRET_IN_VALUE.search(json.dumps(doc)):
        stop(f"{name}.yaml has an address with a password or key in it. Everybody who opens the page could read that.")
    return doc


def check_cards(ha, node, is_card):
    """Stop at what can only be a mistake; return what might be one."""
    if is_card and not isinstance(node.get("type"), str):
        stop("a card needs a 'type:'")
    unknown = [e for e in entities_in(node) if re.fullmatch(r"[a-z_]+\.[a-z0-9_]+", e) and e not in ha.states()]
    if unknown:
        near = difflib.get_close_matches(unknown[0], ha.states(), 3)
        stop(f"Home Assistant doesn't know {', '.join(unknown)}." + (f" Perhaps: {', '.join(near)}" if near else ""))
    notes = []

    def walk(one):
        if isinstance(one, list):
            for value in one:
                walk(value)
        elif isinstance(one, dict):
            kind = one.get("type")
            if one is node and not is_card:
                kind = None
            if isinstance(kind, str) and kind.startswith("custom:"):
                notes.append(f"Note: '{kind}' is not Home Assistant's own; it only shows if it has been installed.")
            elif one is node and kind is not None and kind not in CARDS:
                notes.append(f"Note: I don't know the card type '{kind}'. Misspelt, it shows as an error on the page.")
            for value in one.values():
                walk(value)
    walk(node)
    return sorted(set(notes))


def save_page(ha, page, new, what, asked):
    """Keep the old one, save, read it back. Goes back by itself if it isn't there."""
    record = keep("pages", {"dashboard": page.path, "before": page.config, "after": new, "what": what, "asked": asked})
    ha.ask("lovelace/config/save", url_path=page.path, config=new)
    if page.read() != new or page.path not in ha.ask("get_panels"):
        ha.ask("lovelace/config/save", url_path=page.path, config=page.config or {"views": []})
        stop("Home Assistant doesn't show the page as it was saved. I put the old one back.", 4)
    record["done"] = True
    write_record("pages", record)


def change_page(ha, opts, op):
    page = Page(ha, opts.dashboard)
    new = page.editable()
    security, notes = [], []
    if op == "add":
        if bool(opts.card) == bool(opts.view):
            stop("add needs either --card NAME or --view NAME")
        thing = staged_mapping(opts.card or opts.view)
        notes = check_cards(ha, thing, bool(opts.card))
        security = guarded_in(ha, thing)
        if opts.card:
            if not opts.to:
                stop("where to? --to 2.1 for view 2, section 1; see 'overview show'")
            target, where = place_in(new, opts.to), f"into {opts.to}"
            what = f"adds the card {in_words(ha, thing)}"
        else:
            if "strategy" not in thing and "cards" not in thing and "sections" not in thing:
                thing = {"type": "sections", "sections": [], **thing}
            target, where = new.setdefault("views", []), "to the page"
            what = f"adds the {view_words(thing, len(target))} with {count_cards(thing)} cards"
        at = min(number(opts.at) - 1, len(target)) if opts.at else len(target)
        target.insert(at, thing)
        what += f" {where}, at place {at + 1}"
        details = ["  " + line for line in yaml.safe_dump(thing, sort_keys=False, allow_unicode=True).splitlines()]
    else:
        inside, at, thing, kind = find(new, opts.words[0])
        name = {"view": view_words(thing, at), "section": f"section {opts.words[0]}"}.get(kind) or \
            f"card {opts.words[0]} ({in_words(ha, thing)})"
        details = []
        if op == "change":
            given = opts.view if kind == "view" else opts.card
            if kind == "section" or not given or (opts.card and opts.view):
                stop("change needs a view with --view NAME, or a card with --card NAME")
            put = staged_mapping(given)
            if kind == "view":
                if {"cards", "sections", "strategy", "badges"} & set(put):
                    stop("for a view only its settings (title, icon, path, ...). Its cards are changed one by one.")
                put = {k: v for k, v in {**thing, **put}.items() if v is not None}
            notes = check_cards(ha, put if kind == "card" else {k: v for k, v in put.items()
                                                               if k not in ("cards", "sections")}, kind == "card")
            security = guarded_in(ha, [thing, put]) if kind == "card" else []
            details = differences(thing, put)
            if not details:
                return say("It is already like that. Nothing was changed.")
            inside[at] = put
            what = f"changes {name}"
        elif op == "remove":
            if kind == "view" and len(inside) == 1:
                stop("that is the only view; the page would be empty")
            security = guarded_in(ha, thing)
            del inside[at]
            what = f"takes out {name}" + (f" with its {count_cards(thing)} cards" if count_cards(thing) else "")
        else:
            if kind == "section" or (kind == "view" and opts.to):
                stop("a card can be moved with --to, a view with --at")
            target = place_in(new, opts.to) if opts.to else inside
            if any(target is own for own in lists_in(thing)):
                stop("a card can't be moved into itself")
            if target is inside and not opts.at:
                stop("where to? --at 1 for the first place, --to 2.1 for another section")
            if not opts.to and not opts.at:
                stop("where to? --at 1 for the first place")
            del inside[at]
            to = min(number(opts.at) - 1, len(target)) if opts.at else len(target)
            target.insert(to, thing)
            what = f"moves {name} " + (f"to {opts.to}, " if opts.to else "") + f"to place {to + 1}"
            if new == page.config:
                return say("It is already there. Nothing was changed.")
    if fits(opts, [page.path, page.config, new], [f"On '{page.title}' this {what}.", *details, *notes], security):
        save_page(ha, page, new, what, opts.asked)
        say(f"OK, on '{page.title}': {what}. I read the page back, it is as it should be. Way back: overview undo")


def lists_in(node):
    if isinstance(node, dict):
        for value in node.values():
            yield from lists_in(value)
    elif isinstance(node, list):
        yield node
        for value in node:
            yield from lists_in(value)


SHOWN_KINDS = {"temperature", "humidity", "battery", "power", "energy", "carbon_dioxide", "door", "window", "moisture",
               "motion", "occupancy", "smoke", "opening", "presence", "garage_door"}


PAGE_ORDER = ["light", "climate", "switch", "cover", "fan", "lock", "alarm_control_panel", "media_player", "vacuum", "valve",
              "water_heater", "humidifier", "weather", "sensor", "binary_sensor"]
PER_ROOM = 20


def first_page(ha, security_ok):
    """A plain page to begin with: a section for each area. Returns (config, guarded ones left out, how many didn't fit)."""
    areas = {a["area_id"]: a["name"] for a in ha.ask("config/area_registry/list")}
    of_device = {d["id"]: d.get("area_id") for d in ha.ask("config/device_registry/list")}
    known = {e["entity_id"]: e for e in ha.once("config/entity_registry/list")}
    rooms, left_out = {}, []
    states = {k: v for k, v in ha.states().items() if k.split(".")[0] in PAGE_ORDER}
    for entity_id, state in sorted(states.items(), key=lambda s: (PAGE_ORDER.index(s[0].split(".")[0]), s[0])):
        domain, entry = entity_id.split(".")[0], known.get(entity_id, {})
        if entry.get("entity_category") or entry.get("hidden_by"):
            continue
        if domain in ("sensor", "binary_sensor") and state["attributes"].get("device_class") not in SHOWN_KINDS:
            continue
        if guarded(ha, entity_id) and not security_ok:
            left_out.append(ha.name(entity_id))
            continue
        area = entry.get("area_id") or of_device.get(entry.get("device_id"))
        rooms.setdefault(areas.get(area, ""), []).append({"type": "tile", "entity": entity_id})
    sections = [{"type": "grid", "cards": [{"type": "heading", "heading": room or "More"}, *cards[:PER_ROOM]]}
                for room, cards in sorted(rooms.items(), key=lambda r: (r[0] == "", r[0]))]
    return {"views": [{"title": "Home", "path": "home", "type": "sections", "sections": sections}]}, left_out, \
        sum(max(0, len(cards) - PER_ROOM) for cards in rooms.values())


def take_control(ha, opts):
    page = Page(ha, opts.dashboard)
    if page.kind not in ("home", "strategy"):
        stop(f"'{page.title}' is not automatic; its cards can be changed as it is")
    new, left_out, too_many = first_page(ha, opts.security_ok)
    title = opts.title or "Our overview"
    lines = [f"'{page.title}' is automatic now: Home Assistant puts it together and adds new devices by itself."]
    if page.kind == "home":
        path = "our-overview"
        if path in page.all:
            stop(f"there is a page of their own already: --dashboard {path}")
        lines.append(f"This makes a new page \"{title}\" that opens first for everybody who hasn't chosen another. "
                     "New devices no longer appear on it by themselves. The automatic one stays in the menu.")
    else:
        lines.append("This replaces it by a fixed page. New devices no longer appear on it by themselves.")
    lines.append(f"It begins with {count_cards(new)} cards, a section for each room, and doesn't look like the automatic "
                 "one: " + ", ".join(s["cards"][0]["heading"] for s in new["views"][0]["sections"]))
    if too_many:
        lines.append(f"{too_many} more devices don't fit (at most {PER_ROOM} in a room); they can be added one by one.")
    if left_out:
        lines.append(f"Left out, because they are locks, the alarm, the garage or recording: {', '.join(left_out)} "
                     "(--security-ok puts them on it, if asked for).")
    extra = [] if opts.stop_automatic_updates else ["--stop-automatic-updates, once they know what that means"]
    if not fits(opts, [page.path, page.config, new, title], lines, (), extra):
        return
    if page.kind == "strategy":
        save_page(ha, page, new, "replaces the automatic page by a fixed one", opts.asked)
        return say(f"OK: '{page.title}' is a page of their own now. Way back: overview undo")
    core = ha.ask("frontend/get_system_data", key="core")["value"] or {}
    record = keep("pages", {"dashboard": path, "created": True, "before": None, "after": new, "asked": opts.asked,
                            "default_before": core.get("default_panel"), "what": f"makes the page \"{title}\""})
    made = ha.ask("lovelace/dashboards/create", url_path=path, title=title, icon="mdi:home-heart",
                  show_in_sidebar=True, require_admin=False, mode="storage")
    try:
        ha.ask("lovelace/config/save", url_path=path, config=new)
        ha.ask("frontend/set_system_data", key="core", value={**core, "default_panel": path})
        now = Page(ha)
        fine = now.path == path and now.config == new
    except Refused:
        fine = False
    if not fine:
        ha.ask("frontend/set_system_data", key="core", value=core)
        ha.ask("lovelace/dashboards/delete", dashboard_id=made["id"])
        stop("Home Assistant didn't take the new page. Everything is as it was.", 4)
    record["done"] = True
    write_record("pages", record)
    say(f"OK: \"{title}\" opens first now, and its cards can be changed. A browser that is open needs a reload. "
        "Way back: overview undo")


def undo_page(ha, opts):
    found = [r for r in records("pages") if not opts.dashboard or r["dashboard"] == opts.dashboard]
    if not found:
        stop("there is no change of mine to take back")
    record = found[0]
    page = Page(ha, record["dashboard"])
    if page.config != record["after"]:
        stop(f"somebody has changed '{page.title}' since my change of {when(record)}. Going back would lose that. "
             "Take my part back with change, move or remove.")
    lines = [f"Takes back my change of {when(record)} on '{page.title}' (it {record['what']})."]
    if record.get("created"):
        lines.append("The page is deleted, and what opened first before opens first again.")
    if not fits(opts, ["undo", record["at"], page.config], lines):
        return
    if record.get("created"):
        core = ha.ask("frontend/get_system_data", key="core")["value"] or {}
        if core.get("default_panel") == page.path:
            core = {k: v for k, v in core.items() if k != "default_panel"}
            if record["default_before"]:
                core["default_panel"] = record["default_before"]
            ha.ask("frontend/set_system_data", key="core", value=core)
        ha.ask("lovelace/dashboards/delete", dashboard_id=page.all[page.path]["id"])
        fine = page.path not in ha.ask("get_panels")
    elif record["before"] is None:
        ha.ask("lovelace/config/delete", url_path=page.path)
        fine = page.read() is None
    else:
        ha.ask("lovelace/config/save", url_path=page.path, config=record["before"])
        fine = page.read() == record["before"]
    if not fine:
        stop("Home Assistant didn't go back as it should. Look with 'overview show'.", 4)
    record["undone"] = time.time()
    write_record("pages", record)
    say("OK, taken back. I checked: it is as it was before.")


def overview(ha, opts, op):
    if op == "show":
        return show_page(ha, Page(ha, opts.dashboard), opts.words[0] if opts.words else "")
    ha.ready()
    if op in ("add", "take-control", "undo") and opts.words or op in ("change", "move", "remove") and len(opts.words) != 1:
        stop(USAGE, 1)
    if op == "undo":
        return undo_page(ha, opts)
    if op == "take-control":
        return take_control(ha, opts)
    change_page(ha, opts, op)


# ---- forms ---------------------------------------------------------------------------

def kind_of(field):
    """('select', its settings) and so on, for both ways Home Assistant describes a field."""
    if isinstance(field.get("selector"), dict) and field["selector"]:
        kind = next(iter(field["selector"]))
        return kind, field["selector"][kind] or {}
    return field.get("type") or "string", field


def is_secret(field, label):
    kind, settings = kind_of(field)
    if kind == "text" and (settings.get("type") == "password"
                           or re.search("password|one-time", str(settings.get("autocomplete") or ""))):
        return True
    if kind in ("boolean", "select", "multi_select", "entity", "device", "area", "expandable", "constant", "duration"):
        return False
    return names_secret(field.get("name", "")) or names_secret(label)


def present(field):
    """(is there a value already, which). What the browser would fill in (frontend, compute-initial-ha-form-data.ts),
    except that nothing is made up for a needed text or number."""
    hint = field.get("description")
    if isinstance(hint, dict) and hint.get("suggested_value") is not None:
        return True, hint["suggested_value"]
    if field.get("default") is not None:
        return True, field["default"]
    kind, settings = kind_of(field)
    if field.get("required") and kind == "boolean":
        return True, False
    if field.get("required") and kind == "select" and choices(field) and not settings.get("multiple"):
        return True, choices(field)[0][0]
    return False, None


def choices(field):
    kind, settings = kind_of(field)
    options = settings.get("options")
    if kind not in ("select", "multi_select") or not options:
        return []
    if isinstance(options, dict):
        return [(k, v) for k, v in options.items()]
    return [(o["value"], o.get("label")) if isinstance(o, dict) else (o[0], o[-1]) if isinstance(o, list) else (o, None)
            for o in options]


def parse(field, text, name):
    kind, settings = kind_of(field)
    several = kind == "multi_select" or bool(settings.get("multiple"))
    try:
        if kind == "boolean":
            return {"yes": True, "true": True, "on": True, "no": False, "false": False, "off": False}[text.lower()]
        if kind in ("integer", "float", "number"):
            return int(text) if re.fullmatch(r"[+-]?\d+", text) else float(text)
    except (KeyError, ValueError):
        stop(f"{name}: '{text}' is not {'yes or no' if kind == 'boolean' else 'a number'}")
    if kind in ("select", "multi_select"):
        real = {str(v): v for v, _ in choices(field)}
        given = [t.strip() for t in text.split(",") if t.strip()] if several else [text]
        for one in given:
            if one not in real and not settings.get("custom_value"):
                stop(f"{name}: '{one}' is not among the choices: {', '.join(real)}")
        values = [real.get(one, one) for one in given]
        return values if several else values[0]
    if several:
        return [t.strip() for t in text.split(",") if t.strip()]
    if kind in ("string", "text", "entity", "device", "area", "time", "date", "datetime", "icon", "template"):
        return text
    try:
        return json.loads(text)
    except ValueError:
        return text


class Form:
    """One screen of a setup, with Home Assistant's own words."""

    def __init__(self, ha, flow, result):
        self.ha, self.flow, self.result = ha, flow, result
        domain = result.get("translation_domain") or flow["domain"]
        category = {"config": "config", "options": "options", "repair": "issues"}[flow["kind"]]
        self.texts = ha.texts(category, domain)
        self.base = f"component.{domain}.{category}." + (f"{flow['issue_key']}.fix_flow." if flow["kind"] == "repair" else "")
        self.options_base = f"component.{domain}.selector."
        self.step = result.get("step_id") or ""
        places = result.get("description_placeholders") or {}
        for key, value in places.items():
            if names_secret(key):
                hide(value)
        self.places = places

    def text(self, key, otherwise=""):
        found = self.texts.get(self.base + key) or otherwise
        return re.sub(r"\{(\w+)\}", lambda m: str(self.places.get(m[1], m[0])), found)

    def label(self, field, section=""):
        name = field["name"]
        base = f"step.{self.step}." + (f"sections.{section}." if section else "")
        return self.text(base + f"data.{name}", name), self.text(base + f"data_description.{name}")

    def fields(self):
        """(address, label, help, field) for all of them, those in sections as section.name."""
        for field in self.result.get("data_schema") or []:
            if kind_of(field)[0] == "expandable":
                filled = present(field)[1] or {}
                for inner in field.get("schema") or []:
                    if filled.get(inner["name"]) is not None:
                        inner = {**inner, "description": {"suggested_value": filled[inner["name"]]}}
                    yield (f"{field['name']}.{inner['name']}", *self.label(inner, field["name"]), inner)
            elif "name" in field:
                yield (field["name"], *self.label(field), field)

    def show(self):
        title = self.text(f"step.{self.step}.title") or self.flow["title"]
        say(f"{self.flow['title']}: {title}" if title != self.flow["title"] else title)
        if text := self.text(f"step.{self.step}.description"):
            say(text)
        for where, reason in (self.result.get("errors") or {}).items():
            say(f"Home Assistant says{'' if where == 'base' else f' about {where}'}: "
                + self.text(f"error.{reason}", str(reason)))
        fields = list(self.fields())
        for where, label, more, field in fields:
            kind, settings = kind_of(field)
            has, value = present(field)
            if is_secret(field, label):
                hide(value) if has else None
                say(f"  {where}: {label} (a secret{', is set, stays as it is' if has else ''}"
                    f"{'' if has else ', needed' if field.get('required') else ', may stay empty'})")
                continue
            say(f"  {where}: {label}{'' if field.get('required') else ' (may stay empty)'}"
                + (f"; now: {json.dumps(value, ensure_ascii=False) if not isinstance(value, str) else value}" if has else ""))
            if more:
                say(f"      {more}")
            if options := choices(field):
                words = self.ha.texts("selector", self.flow["domain"]) if settings.get("translation_key") else {}
                known = {v: words.get(f"{self.options_base}{settings.get('translation_key')}.options.{v}") or n
                         for v, n in options}
                say("      one of: " + ", ".join(f"{v}" + (f" ({n})" if n and str(n) != str(v) else "")
                                                 for v, n in list(known.items())[:40])
                    + (f" and {len(known) - 40} more" if len(known) > 40 else ""))
            elif kind not in ("string", "text"):
                say(f"      ({'yes or no' if kind == 'boolean' else kind})")
        return fields

    def missing_logins(self):
        return [label for _, label, _, field in self.fields()
                if is_secret(field, label) and field.get("required") and not present(field)[0]]

    def fill(self, answers, typed=False):
        """(what to send, lines about it, values as they were, what is still missing). ``answers``: address to text,
        or to values as they are if ``typed``; None empties a field."""
        fields = list(self.fields())
        unknown = set(answers) - {where for where, *_ in fields}
        if unknown:
            stop(f"this form has no {', '.join(sorted(unknown))}. It has: {', '.join(f[0] for f in fields) or 'no fields'}")
        data, lines, before, missing = {}, [], {}, []
        for section in self.result.get("data_schema") or []:
            if kind_of(section)[0] == "expandable":
                data[section["name"]] = {}
        for where, label, _, field in fields:
            has, value = present(field)
            into = data[where.split(".")[0]] if "." in where else data
            secret = is_secret(field, label)
            if secret:
                if where in answers:
                    stop(f"{where} is a password, key or code: never in here. Its owner types it in Home Assistant. "
                         "If a real one was in that command, it has to be changed.")
                hide(value) if has else None
                if has:
                    into[field["name"]] = value
                    lines.append(f"  {label}: stays as it is (not shown)")
                elif field.get("required"):
                    missing.append(label)
                else:
                    lines.append(f"  {label}: left empty; if one is needed, a person has to do this in Home Assistant")
                continue
            before[where] = value if has else None
            if where in answers:
                given = answers[where]
                if isinstance(given, str) and not typed:
                    if SECRET_IN_VALUE.search(given):
                        stop(f"the address for {where} has a password or key in it: never in here. "
                             "Its owner types it in Home Assistant, and has to change it if that one was real.")
                    given = parse(field, given, where) if given != "" else None
                if given is not None:
                    into[field["name"]] = given
                lines.append(f"  {label}: {'empty' if given is None else json.dumps(given, ensure_ascii=False)}"
                             + (f" (before: {json.dumps(value, ensure_ascii=False)})" if has and value != given else ""))
            elif has:
                into[field["name"]] = value
                lines.append(f"  {label}: {json.dumps(value, ensure_ascii=False)}, as it is")
            elif kind_of(field)[0] == "constant" and field.get("required"):
                into[field["name"]] = kind_of(field)[1].get("value")
            if field.get("required") and field["name"] not in into:
                missing.append(where)
        for section in self.result.get("data_schema") or []:
            if kind_of(section)[0] == "expandable" and not section.get("required") and not data[section["name"]]:
                del data[section["name"]]
        return data, lines, before, missing


# ---- setup screens, step by step --------------------------------------------------------

def flow_path(flow_id):
    return f"{h.KEEP}/flows/{flow_id}.json"


def save_flow(flow):
    os.makedirs(f"{h.KEEP}/flows", mode=0o700, exist_ok=True)
    with open(os.open(flow_path(flow["id"]), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        json.dump(flow, f)


def open_flows():
    folder, found = f"{h.KEEP}/flows", []
    for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
        with open(f"{folder}/{name}") as f:
            found.append(json.load(f))
    return found


def short(some_id):
    """The end of an id: the beginning is only the time, the same for all of a minute."""
    return some_id[-6:].lower()


def my_flow(text, group):
    found = [f for f in open_flows() if text.lower() in (short(f["id"]), f["id"].lower())
             and (f["kind"] == "repair") == (group == "repairs")]
    if len(found) != 1:
        stop(f"I have no setup '{text}' open. Open: "
             + (", ".join(f"{short(f['id'])} ({f['title']})" for f in open_flows()) or "none"))
    return found[0]


def end_flow(ha, flow, abort=True):
    if abort and not flow.get("found"):          # one that was found stays, so that people can finish it
        ha.rest("DELETE", f"{FLOWS[flow['kind']]}/{flow['id']}")
    if os.path.exists(flow_path(flow["id"])):
        os.unlink(flow_path(flow["id"]))


def went_wrong(ha, flow, status, result):
    if status == 404:
        end_flow(ha, flow, abort=False)
        stop("Home Assistant no longer knows this setup (restarted, or finished somewhere else). Start it again.")
    if status in (401, 403):
        stop("my user in Home Assistant may not do that; it has to be an administrator", 3)
    if isinstance(result, dict) and result.get("errors"):
        stop("Home Assistant doesn't take it, nothing was changed: " + "; ".join(
            f"{k}: {v if isinstance(v, str) else json.dumps(v)}" for k, v in result["errors"].items()))
    stop(f"Home Assistant refused ({status}): {(result or {}).get('message', 'no reason given')}")


def by_hand(flow, logins):
    where = {"config": f"{ADD_PAGE} > {flow['name']}", "options": f"Settings > Devices & services > {flow['name']}",
             "repair": "Settings > Repairs"}[flow["kind"]]
    link = f"/config/integrations/dashboard/add?domain={flow['domain']}"
    if flow.get("entry_id") or flow.get("found"):
        where, link = f"Settings > Devices & services > {flow['name']}", "/config/integrations/dashboard"
    if flow["kind"] == "repair":
        link = "/config/repairs"
    say(f"Missing: {', '.join(logins)}, for {flow['name']}. I can't take that and must not be told it.")
    say(f"Somebody of the house does this themselves in Home Assistant: {where} (address: ...{link}).")


def go_on(ha, flow, result, opts):
    """Say where the setup stands after a step, and finish it if it is done."""
    kind = result.get("type")
    group = "repairs" if flow["kind"] == "repair" else "integrations"
    flow["id"] = result.get("flow_id") or flow["id"]
    form = Form(ha, flow, result)
    if kind == "form":
        form.show()
        if logins := form.missing_logins():
            by_hand(flow, logins)
            end_flow(ha, flow)
            opts.result = "needs a login"
            return say("I have stopped here; nothing was changed.")
        save_flow(flow)
        opts.result = "Home Assistant doesn't take it yet" if result.get("errors") else "goes on"
        names = " ".join(f"{where}=..." for where, label, _, field in form.fields() if not is_secret(field, label))
        return say(f"Go on: household-ha {group} answer {short(flow['id'])} {names}".rstrip())
    if kind == "menu":
        save_flow(flow)
        say(f"{flow['title']}: {form.text(f'step.{form.step}.title', 'a choice')}")
        if text := form.text(f"step.{form.step}.description"):
            say(text)
        options = result.get("menu_options") or []
        for one in options:
            say(f"  {one}: " + (options[one] if isinstance(options, dict) else
                                form.text(f"step.{form.step}.menu_options.{one}", one)))
        return say(f"Go on: household-ha {group} answer {short(flow['id'])} --choose ...")
    if kind == "progress":
        save_flow(flow)
        say(f"{flow['title']}: " + form.text(f"progress.{result.get('progress_action')}", "Home Assistant is working on it."))
        return say(f"Look again in a moment: household-ha {group} form {short(flow['id'])}")
    if kind == "external":
        by_hand(flow, ["a sign-in on the maker's own page"])
        end_flow(ha, flow)
        opts.result = "needs a login"
        return say("I have stopped here; nothing was changed.")
    end_flow(ha, flow, abort=False)
    reason = str(result.get("reason") or "")
    if kind == "abort" and not reason.endswith(("_successful", "_success")):
        words = form.text(f"abort.{reason}", reason)
        opts.result = "stopped by Home Assistant"
        if reason == "missing_credentials":
            by_hand(flow, ["the app's own credentials with the maker"])
        return stop(f"Home Assistant ended it without a change: {words}")
    if kind not in ("create_entry", "abort"):
        stop(f"Home Assistant answered with something I don't know ({kind}). Look with '{group} list'.", 3)
    finished(ha, flow, result, opts)


def finished(ha, flow, result, opts):
    """Look whether it is really there, and keep what an undo needs."""
    record = flow["record"]
    if flow["kind"] == "repair":
        record["done"] = True
        write_record("setups", record)
        left = [i for i in ha.ask("repairs/list_issues")["issues"] if [i["domain"], i["issue_id"]] == flow["issue"]]
        if left:
            stop("the repair went through, but Home Assistant still lists the problem. Look again in a few minutes.", 4)
        return say(f"OK: repaired, and the problem is gone from the list. A copy of the settings from before is in "
                   f"{h.KEEP}/setups/{record['at']} (root only).")
    entry_id = flow.get("entry_id") or ((result.get("result") or {}).get("entry_id")
                                        if isinstance(result.get("result"), dict) else None)
    record.update(done=True, entry_id=entry_id, steps=flow["steps"])
    write_record("setups", record)
    entry = settled(ha, entry_id)
    if entry is None:
        stop("Home Assistant said yes, but I can't find the integration in its list. Look with 'integrations list'.", 4)
    say(f"{'OK' if entry['state'] == 'loaded' else 'Done, but'}: {entry['title']} ({entry['domain']}): {state_words(entry)}")
    ha.cache.clear()
    held = [ha.name(e["entity_id"]) for e in ha.ask("config/entity_registry/list")
            if e.get("config_entry_id") == entry_id and guarded(ha, e["entity_id"], cameras=True)]
    if held and not opts.security_ok:
        say(f"Tell them: it brought {', '.join(held[:6])} with it. I leave those alone unless asked.")
    if result.get("next_flow"):
        say("Home Assistant wants to set up something more after this; see 'integrations list'.")
    if flow["how"] != "sign-in":
        say("Way back: integrations undo")


def settled(ha, entry_id, seconds=40):
    entry = None
    for _ in range(seconds):
        entry = next((e for e in ha.ask("config_entries/get") if e["entry_id"] == entry_id), None)
        if entry and entry["state"] not in ("setup_in_progress", "not_loaded", "unload_in_progress") or \
                entry and entry.get("disabled_by"):
            break
        time.sleep(1)
    return entry


def state_words(entry):
    if entry.get("disabled_by"):
        return "switched off"
    words = {"loaded": "works", "setup_retry": "doesn't answer yet; Home Assistant keeps trying",
             "setup_error": "couldn't be started", "not_loaded": "not running", "migration_error": "its settings are too old",
             "failed_unload": "has to wait for a restart"}.get(entry["state"], entry["state"])
    return words + (f" ({entry['reason']})" if entry.get("reason") else "")


def entry_called(ha, text):
    entries = ha.ask("config_entries/get")
    found = [e for e in entries if text.lower() in (short(e["entry_id"]), e["entry_id"].lower())] or \
            [e for e in entries if text.lower() in (e["title"].lower(), e["domain"])]
    if len(found) != 1:
        stop(f"{'several are' if found else 'nothing is'} called '{text}'. Take the short id from 'integrations list'"
             + (": " + ", ".join(f"{e['title']} [{short(e['entry_id'])}]" for e in found) if found else ""))
    return found[0]


STORAGE = [".storage/core.config_entries"]
REPAIR_STORAGE = [*STORAGE, ".storage/core.entity_registry", ".storage/core.device_registry",
                  ".storage/repairs.issue_registry", "configuration.yaml", "automations.yaml"]


def begin(ha, flow, body, opts, storage=STORAGE):
    """Start a setup in Home Assistant, with a copy of the settings from before."""
    time.sleep(2)       # Home Assistant writes a change to its file a second later; the copy should have it
    flow.update(steps=[], asked=opts.asked, record=keep("setups", {
        "kind": flow["kind"], "how": flow["how"], "domain": flow["domain"], "title": flow["title"], "asked": opts.asked,
        "body": body}, storage))
    if flow.get("found"):
        status, result = ha.rest("GET", f"{FLOWS[flow['kind']]}/{flow['id']}")
    else:
        status, result = ha.rest("POST", FLOWS[flow["kind"]], body)
    flow.setdefault("id", "none")
    if status != 200:
        if status == 404 and not flow.get("found"):
            stop("Home Assistant can't set that up this way (there is no such screen)")
        went_wrong(ha, flow, status, result)
    go_on(ha, flow, result, opts)


def start_integration(ha, opts, op):
    target = opts.words[0]
    if op == "add":
        if target not in (known := ha.rest("GET", "/api/config/config_entries/flow_handlers")[1]):
            near = difflib.get_close_matches(target.lower(), known, 4)
            stop(f"Home Assistant has no setup screen for '{target}'." + (f" Perhaps: {', '.join(near)}" if near else ""))
        name = ha.texts("title", target).get(f"component.{target}.title") or target
        there = [e["title"] for e in ha.ask("config_entries/get") if e["domain"] == target]
        flow = {"kind": "config", "how": "add", "domain": target, "name": name, "title": f"Setting up {name}"}
        body = {"handler": target}
        lines = [f"Starts the setup of {name}. Home Assistant then asks its questions; nothing is set up before they are "
                 "answered. Only an integration without questions is there at once."]
        if there:
            lines.append(f"There already: {', '.join(there)}.")
        security = guarded_behind(ha, target)
    elif op == "continue":
        found = [f for f in ha.ask("config_entries/flow/progress") if target.lower() in (short(f["flow_id"]), f["flow_id"].lower())]
        if len(found) != 1:
            stop("nothing that was found has that id; see 'integrations list'")
        domain = found[0]["handler"]
        name = ha.texts("title", domain).get(f"component.{domain}.title") or domain
        flow = {"kind": "config", "how": "add", "domain": domain, "name": name, "title": f"Setting up {name}",
                "found": True, "id": found[0]["flow_id"]}
        if entry_id := found[0].get("context", {}).get("entry_id"):
            flow.update(entry_id=entry_id, how="sign-in")
        body, security = None, guarded_behind(ha, domain, flow.get("entry_id"))
        lines = [f"Opens the setup of {name}, which Home Assistant found by itself. Nothing is set up before its "
                 "questions are answered."]
    else:
        entry = entry_called(ha, target)
        if not entry.get("supports_options" if op == "options" else "supports_reconfigure"):
            stop(f"{entry['title']} has no screen for that" + (
                "; its address can be changed with 'reconfigure'" if op == "options" and entry.get("supports_reconfigure")
                else "; it has options, though" if op != "options" and entry.get("supports_options") else ""))
        flow = {"kind": "options" if op == "options" else "config", "how": op, "domain": entry["domain"],
                "name": entry["title"], "title": f"{'Options' if op == 'options' else 'Settings'} of {entry['title']}",
                "entry_id": entry["entry_id"]}
        body = {"handler": entry["entry_id"]} if op == "options" else {"handler": entry["domain"],
                                                                       "entry_id": entry["entry_id"]}
        lines = [f"Opens the {op if op == 'options' else 'settings'} of {entry['title']}. Nothing changes before the "
                 "questions are answered."]
        security = guarded_behind(ha, entry["domain"], entry["entry_id"])
    if fits(opts, [op, target, body], lines, security):
        begin(ha, flow, body, opts)


def answer(ha, opts, group):
    if not opts.words:
        stop(USAGE, 1)
    flow = my_flow(opts.words[0], group)
    status, result = ha.rest("GET", f"{FLOWS[flow['kind']]}/{flow['id']}")
    if status != 200:
        went_wrong(ha, flow, status, result)
    if result.get("type") not in ("form", "menu"):
        return go_on(ha, flow, result, opts)
    form = Form(ha, flow, result)
    step = {"step": result["step_id"]}
    if result["type"] == "menu":
        options = result.get("menu_options") or []
        if opts.choose not in options:
            stop(f"--choose one of: {', '.join(options)}")
        data = {"next_step_id": opts.choose}
        step["choose"] = opts.choose
        lines = [f"{flow['title']}: chooses '{opts.choose}'."]
    else:
        answers = {}
        for word in opts.words[1:]:
            name, equals, value = word.partition("=")
            if not equals:
                stop("answers are written name=value")
            answers[name] = value
        data, filled, before, missing = form.fill(answers)
        if missing:
            stop(f"still needed: {', '.join(missing)}")
        step["before"] = before
        lines = [f"{flow['title']}: {form.text(f'step.{form.step}.title', 'this form')} is sent"
                 + (" with:" if filled else ". It asks for nothing but a yes."), *filled]
        if text := form.text(f"step.{form.step}.description"):
            lines.insert(1, f"  Home Assistant says: {text}")
        if flow["kind"] == "repair":
            lines.append("A repair can't be taken back from here; a copy of the settings is kept.")
        elif not result.get("last_step"):
            lines.append("There may be more questions after this one.")
    if flow["kind"] == "repair":
        security = guarded_behind(ha, flow["domain"])
    else:
        security = guarded_behind(ha, flow["domain"], flow.get("entry_id")) + [
            label for where, label, _, _ in form.fields() if where in {w.partition("=")[0] for w in opts.words[1:]}
            and SECURITY_WORD.search(words_of(f"{where} {label}"))] + guarded_in(
                ha, [part.strip() for w in opts.words[1:] for part in w.partition("=")[2].split(",")])
    if not fits(opts, [flow["id"], result.get("step_id"), data], lines, security):
        return
    if flow["kind"] != "repair":
        fill_gaps(flow, step)
    status, result = ha.rest("POST", f"{FLOWS[flow['kind']]}/{flow['id']}", data)
    if status != 200:
        went_wrong(ha, flow, status, result)
    if not result.get("errors"):
        flow["steps"].append(step)
    go_on(ha, flow, result, opts)


def kept_entry(record):
    """An entry's options and data from the copy taken before the change."""
    return entry_in(f"{h.KEEP}/setups/{record['at']}/core.config_entries", record.get("entry_id"))


def entry_in(path, entry_id):
    try:
        with open(path) as f:
            entries = json.load(f)["data"]["entries"]
    except (OSError, ValueError, KeyError):
        return None
    entry = next((e for e in entries if e["entry_id"] == entry_id), None)
    return entry and {"options": entry.get("options") or {}, "data": entry.get("data") or {}}


def fill_gaps(flow, step):
    """Some forms don't show the present value of a field. The copy has it; without it an undo would guess."""
    if not flow.get("entry_id") or "before" not in step:
        return
    old = kept_entry({**flow["record"], "entry_id": flow["entry_id"]}) or {}
    for where, value in step["before"].items():
        name = where.split(".")[-1]
        for part in (old.get("options", {}), old.get("data", {})):
            if value is None and name in part and not names_secret(name):
                step["before"][where] = value = part[name]


def undo_setup(ha, opts):
    found = [r for r in records("setups") if r["kind"] != "repair" and r["how"] != "sign-in"]
    if not found:
        stop("there is no change of mine to take back")
    record = found[0]
    entry = next((e for e in ha.ask("config_entries/get") if e["entry_id"] == record.get("entry_id")), None)
    if entry is None:
        record["undone"] = time.time()
        write_record("setups", record)
        stop(f"what I did on {when(record)} ({record['title']}) isn't there any more; somebody has removed it")
    security = guarded_behind(ha, entry["domain"], entry["entry_id"])
    if record["how"] == "add":
        lines = [f"Switches off {entry['title']}, which I set up on {when(record)}. It isn't removed: that is for people, "
                 f"under Settings > Devices & services > {entry['title']} > Delete."]
        if not fits(opts, ["undo", record["at"]], lines, security):
            return
        ha.ask("config_entries/disable", entry_id=entry["entry_id"], disabled_by="user")
        entry = settled(ha, entry["entry_id"])
        if not entry or not entry.get("disabled_by"):
            stop("Home Assistant didn't switch it off. Look with 'integrations list'.", 4)
        say(f"OK: {entry['title']} is switched off.")
    else:
        lines = [f"Goes through the {record['how']} screens of {entry['title']} again, with what stood there before "
                 f"{when(record)}:"]
        for step in record["steps"]:
            lines += [f"  {k}: {'empty' if v is None else json.dumps(v, ensure_ascii=False)}"
                      for k, v in step.get("before", {}).items()]
        if not fits(opts, ["undo", record["at"]], lines, security):
            return
        replay(ha, record, entry)
    record["undone"] = time.time()
    write_record("setups", record)


def replay(ha, record, entry):
    flow = {"kind": record["kind"], "domain": record["domain"], "title": record["title"], "id": "none"}
    status, result = ha.rest("POST", FLOWS[flow["kind"]], record["body"] or {"handler": entry["domain"],
                                                                            "entry_id": entry["entry_id"]})
    for step in record["steps"]:
        if status != 200:
            went_wrong(ha, flow, status, result)
        flow["id"] = result.get("flow_id") or flow["id"]
        if result.get("step_id") != step["step"] or result.get("type") not in ("form", "menu"):
            end_flow(ha, flow)
            stop("the screens are different this time. I stopped; nothing was changed. "
                 "Change it with 'integrations options' or 'reconfigure'.")
        if "choose" in step:
            data = {"next_step_id": step["choose"]}
        else:
            form = Form(ha, flow, result)
            names = {where for where, *_ in form.fields()}
            data, _, _, missing = form.fill({k: v for k, v in step["before"].items() if k in names}, typed=True)
            if missing:
                end_flow(ha, flow)
                stop(f"this needs {', '.join(missing)}, which I don't have. I stopped; nothing was changed. "
                     "Its owner has to do it in Home Assistant.")
        status, result = ha.rest("POST", f"{FLOWS[flow['kind']]}/{flow['id']}", data)
    if status != 200:
        went_wrong(ha, flow, status, result)
    if result.get("type") in ("form", "menu", "progress", "external"):
        end_flow(ha, flow)
        stop("Home Assistant doesn't take the old values. I stopped; nothing was changed.", 4)
    old, now = kept_entry(record), None
    for _ in range(12):                     # Home Assistant writes the file a moment later
        now = entry_in(f"{h.CONFIG}/{STORAGE[0]}", entry["entry_id"])
        if now == old:
            break
        time.sleep(1)
    state = state_words(settled(ha, entry["entry_id"]))
    if old is None or now is None:
        return say(f"Sent the old values; {entry['title']}: {state}. I couldn't compare it with the copy from before.")
    keys = {k for part in ("options", "data") for k in {*old[part], *now[part]} if old[part].get(k) != now[part].get(k)}
    if other := sorted(k for k in keys if k in old["options"] or k in old["data"]):
        return say(f"Sent the old values; {entry['title']}: {state}. Still different from before: {', '.join(other)}. "
                   "Look at those in Home Assistant.")
    if keys:
        return say(f"OK: {entry['title']} has its old settings again. It {state}. Not kept before, and now kept with what "
                   f"the screen showed then: {', '.join(sorted(keys))}.")
    say(f"OK: {entry['title']} has its old settings again, compared with the copy from before. It {state}.")


def list_integrations(ha):
    entries = ha.ask("config_entries/get")
    for e in sorted(entries, key=lambda e: (e["domain"], e["title"])):
        can = [w for w, key in (("options", "supports_options"), ("reconfigure", "supports_reconfigure")) if e.get(key)]
        say(f"[{short(e['entry_id'])}] {e['title'] or e['domain']} ({e['domain']}): {state_words(e)}"
            + (f"; can: {', '.join(can)}" if can else ""))
    mine = {f["id"] for f in open_flows()}
    waiting = [f for f in ha.ask("config_entries/flow/progress") if f["flow_id"] not in mine]
    if waiting:
        say("\nWaiting, found by Home Assistant itself:")
    for f in waiting:
        context = f.get("context", {})
        name = (context.get("title_placeholders") or {}).get("name") or ""
        words = "needs its login again; that is for people" if context.get("source") == "reauth" else "can be set up"
        say(f"  {short(f['flow_id'])} {f['handler']}{f' ({name})' if name else ''}: {words}")
    if mine:
        say("\nStarted by me and not finished:")
    for f in open_flows():
        say(f"  {short(f['id'])} {f['title']}")


def reload_entry(ha, opts):
    entry = entry_called(ha, opts.words[0])
    if entry.get("disabled_by"):
        stop(f"{entry['title']} is switched off")
    lines = [f"Starts {entry['title']} again. Its devices are gone for some seconds. No settings change. "
             f"Now: {state_words(entry)}."]
    if not fits(opts, ["reload", entry["entry_id"], entry["state"]], lines,
                guarded_behind(ha, entry["domain"], entry["entry_id"])):
        return
    status, result = ha.rest("POST", f"/api/config/config_entries/entry/{entry['entry_id']}/reload")
    if status != 200:
        stop(f"Home Assistant can't start it again this way: {(result or {}).get('message', status)}")
    after = settled(ha, entry["entry_id"])
    if result.get("require_restart"):
        stop(f"{entry['title']} needs a restart of Home Assistant to come back ('household-ha restart').", 4)
    if after is None or after["state"] != "loaded":
        stop(f"{entry['title']}: {state_words(after) if after else 'is gone'}", 4)
    say(f"OK: {entry['title']} works again.")


def integrations(ha, opts, op):
    if op == "list":
        return list_integrations(ha)
    ha.ready()
    if op == "undo":
        return undo_setup(ha, opts)
    if not opts.words:
        stop(USAGE, 1)
    if op in ("add", "continue", "options", "reconfigure"):
        return start_integration(ha, opts, op)
    if op == "reload":
        return reload_entry(ha, opts)
    flow_step(ha, opts, op, "integrations")


def flow_step(ha, opts, op, group):
    if op == "answer":
        return answer(ha, opts, group)
    flow = my_flow(opts.words[0], group)
    if op == "abort":
        end_flow(ha, flow)
        return say(f"Stopped: {flow['title']}. Nothing was changed"
                   + ("; it still waits in Home Assistant for somebody to set it up." if flow.get("found") else "."))
    status, result = ha.rest("GET", f"{FLOWS[flow['kind']]}/{flow['id']}")
    if status != 200:
        went_wrong(ha, flow, status, result)
    go_on(ha, flow, result, opts)


# ---- repairs -----------------------------------------------------------------------------

def issue_words(ha, issue):
    texts = ha.texts("issues", issue["domain"])
    key = issue.get("translation_key") or issue["issue_id"]
    base = f"component.{issue['domain']}.issues.{key}."
    places = issue.get("translation_placeholders") or {}
    for name, value in places.items():
        if names_secret(name):
            hide(value)

    def text(what):
        found = texts.get(base + what) or ""
        return re.sub(r"\{(\w+)\}", lambda m: str(places.get(m[1], m[0])), found)
    fix = texts.get(f"{base}fix_flow.step.confirm.description") or texts.get(f"{base}fix_flow.step.init.description") or ""
    return text("title") or f"{issue['domain']}: {issue['issue_id']}", text("description") or \
        re.sub(r"\{(\w+)\}", lambda m: str(places.get(m[1], m[0])), fix), key


def show_issue(ha, issue, whole):
    title, meaning, _ = issue_words(ha, issue)
    how_bad = {"critical": "urgent", "error": "something doesn't work", "warning": "will become a problem"}
    say(f"{issue['domain']}/{issue['issue_id']}: {title} ({how_bad.get(issue['severity'], issue['severity'])}"
        f"{', ignored by somebody' if issue.get('ignored') else ''})")
    if meaning:
        say(f"  {meaning if whole or len(meaning) < 300 else meaning[:297] + '...'}")
    if issue.get("breaks_in_ha_version"):
        say(f"  Stops working with Home Assistant {issue['breaks_in_ha_version']}.")
    say("  Home Assistant has a repair for it: 'repairs fix'" if issue.get("is_fixable") else
        "  There is no repair to start. Somebody has to see to what it says.")
    if whole and issue.get("learn_more_url"):
        say(f"  More: {issue['learn_more_url']}")


def repairs(ha, opts, op):
    if op in ("form", "answer", "abort"):
        ha.ready()
        if not opts.words:
            stop(USAGE, 1)
        return flow_step(ha, opts, op, "repairs")
    if op == "undo":
        stop("a repair can't be taken back through Home Assistant. A copy of the settings from before each one is in "
             f"{h.KEEP}/setups (root only); putting it back means stopping Home Assistant, so tell whoever looks after it.")
    issues = ha.ask("repairs/list_issues")["issues"]
    if op == "list":
        order = ["critical", "error", "warning"]
        for issue in sorted(issues, key=lambda i: (order.index(i["severity"]) if i["severity"] in order else 9, i["domain"])):
            show_issue(ha, issue, False)
        return None if issues else say("Home Assistant has nothing to repair.")
    if len(opts.words) != 1:
        stop(USAGE, 1)
    issue = next((i for i in issues if f"{i['domain']}/{i['issue_id']}" == opts.words[0]), None)
    if issue is None:
        stop(f"there is no problem '{opts.words[0]}' in the list; see 'repairs list'")
    if op == "show":
        return show_issue(ha, issue, True)
    ha.ready()
    title, meaning, key = issue_words(ha, issue)
    if not issue.get("is_fixable"):
        stop(f"Home Assistant has no repair for \"{title}\". Somebody has to see to it: {meaning}")
    lines = [f"Starts Home Assistant's repair for: {title}", *([f"  {meaning}"] if meaning else []),
             "Most ask something first; a few do it at once. It can't be taken back from here; a copy of the settings is kept."]
    if fits(opts, ["fix", issue["domain"], issue["issue_id"], issue["created"]], lines,
            guarded_behind(ha, issue["domain"])):
        flow = {"kind": "repair", "how": "fix", "domain": issue["domain"], "name": issue["domain"], "title": title,
                "issue": [issue["domain"], issue["issue_id"]], "issue_key": key}
        begin(ha, flow, {"handler": issue["domain"], "issue_id": issue["issue_id"]}, opts, REPAIR_STORAGE)


# ---- the command line ------------------------------------------------------------------------

class Options:
    WITH_VALUE = ("asked", "apply", "dashboard", "card", "view", "to", "at", "title", "choose")
    ALONE = ("security-ok", "stop-automatic-updates")

    def __init__(self, args):
        self.words, self.given, self.result = [], [], "ok"
        for name in (*self.WITH_VALUE, *self.ALONE):
            setattr(self, name.replace("-", "_"), None)
        args = list(args)
        while args:
            word = args.pop(0)
            name = word[2:]
            if not word.startswith("--"):
                self.words.append(word)
                continue
            if name in self.ALONE:
                value = True
            elif name in self.WITH_VALUE and args:
                value = args.pop(0)
            else:
                stop(f"I don't know '{word}', or it needs something after it\n\n{USAGE}", 1)
            setattr(self, name.replace("-", "_"), value)
            if name not in ("asked", "apply"):
                self.given.append(word if value is True else f"{word} {value}")


OPS = {"overview": (overview, ("show", "add", "change", "move", "remove", "take-control", "undo")),
       "integrations": (integrations, ("list", "add", "continue", "options", "reconfigure", "form", "answer", "abort",
                                       "reload", "undo")),
       "repairs": (repairs, ("list", "show", "fix", "form", "answer", "abort", "undo"))}


def note(group, op, opts, result):
    """Who asked, what, when. Of answers only the names, never the values."""
    words = [w.partition("=")[0] + "=…" if "=" in w else w for w in opts.words]
    line = " ".join([group, op, *words, *opts.given, *(["--apply"] if opts.apply else [])])
    asked = json.dumps(opts.asked, ensure_ascii=False) if opts.asked else "nobody named"
    h.log(re.sub(r"\s+", " ", clean(f"{line} | asked: {asked} | {result}"))[:600])


def main(helper, args):
    global h
    h = helper
    group, op = args[0], args[1] if len(args) > 1 else ""
    run, known = OPS[group]
    if op not in known:
        stop(USAGE, 1)
    opts = Options(args[2:])
    for value in h.secret_values():
        hide(value)
    if opts.asked and (SECRET_IN_WORDS.search(opts.asked) or SECRET_IN_VALUE.search(opts.asked)):
        asked, opts.asked = opts.asked, None
        note(group, op, opts, "refused: a secret in --asked")
        check_asked(asked)
    try:
        if opts.asked is not None:
            check_asked(opts.asked)
        run(HomeAssistant(), opts, op)
    except Refused as e:
        note(group, op, opts, f"Home Assistant refused ({e.code})")
        stop(f"Home Assistant refused: {e}", 3)
    except SystemExit as e:
        note(group, op, opts, opts.result if opts.result != "ok" else f"not done ({e.code})")
        raise
    except BaseException as e:
        note(group, op, opts, f"broke off ({e.__class__.__name__})")
        # No traceback: it could show what was in a form.
        stop(f"something unexpected happened ({e.__class__.__name__}, line "
             f"{e.__traceback__ and last_line(e.__traceback__)}). Look before you repeat it.", 3)
    note(group, op, opts, opts.result)


def last_line(trace):
    while trace.tb_next:
        trace = trace.tb_next
    return f"{os.path.basename(trace.tb_frame.f_code.co_filename)}:{trace.tb_lineno}"


if __name__ == "__main__":
    sys.exit("this is a part of household-ha")
