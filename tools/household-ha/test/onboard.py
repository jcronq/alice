"""Make the first user of a throwaway Home Assistant and a token for it, in /root/token (never shown)."""
import json
import os
import sys
import time
import types
import urllib.parse
import urllib.request

URL, CLIENT = "http://127.0.0.1:8123", "http://127.0.0.1:8123/"


def post(path, body, token=None, form=False):
    data = urllib.parse.urlencode(body).encode() if form else json.dumps(body).encode()
    r = urllib.request.Request(URL + path, data=data)
    r.add_header("Content-Type", "application/x-www-form-urlencoded" if form else "application/json")
    if token:
        r.add_header("Authorization", f"Bearer {token}")
    return json.loads(urllib.request.urlopen(r, timeout=60).read() or b"null")


code = post("/api/onboarding/users", {"client_id": CLIENT, "name": "Alice", "username": "alice",
                                      "password": "made-up-for-the-test", "language": "en"})["auth_code"]
token = post("/auth/token", {"client_id": CLIENT, "grant_type": "authorization_code", "code": code}, form=True)["access_token"]
for step in ("core_config", "analytics"):
    post(f"/api/onboarding/{step}", {}, token)
post("/api/onboarding/integration", {"client_id": CLIENT, "redirect_uri": CLIENT}, token)
sys.path.insert(0, "/root/i")
import household_ha_ui as ui  # noqa: E402 - its WebSocket client, for a token that lasts

ui.h = types.SimpleNamespace(URL=URL + "/manifest.json", die=lambda text, code: sys.exit(text))
ha = ui.HomeAssistant(token)
while ha.ask("get_config")["state"] != "RUNNING":
    time.sleep(1)
token = ha.ask("auth/long_lived_access_token", client_name="household-ha", lifespan=30)
with open(os.open("/root/token", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
    f.write(token)
flow = post("/api/config/config_entries/flow", {"handler": "made_up"}, token)      # as a person would, with a password
post(f"/api/config/config_entries/flow/{flow['flow_id']}",
     {"host": "10.0.0.5", "access": "made-up-password-1", "pin_for_app": "made-up-pin-2", "room": "Attic"}, token)
print("the first user is made")
