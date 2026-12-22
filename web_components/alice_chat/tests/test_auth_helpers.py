"""Signed-out detection helpers (chat-helpers.js authStateOf & co), run in node.

Cloudflare Access's lapsed-session 302 reaches a ``redirect: "manual"``
probe as an ``opaqueredirect``; an origin lapse is a 401/403. See
test_auth_lapse_playwright.py for the browser flow (Jason 2026-12-21).
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")

SCRIPT = r"""
import * as h from %(mod)s;
const out = {
  cf: h.authStateOf({type: "opaqueredirect", status: 0, ok: false}),
  s401: h.authStateOf({type: "basic", status: 401, ok: false}),
  s403: h.authStateOf({type: "basic", status: 403, ok: false}),
  ok: h.authStateOf({type: "basic", status: 200, ok: true}),
  s502: h.authStateOf({type: "basic", status: 502, ok: false}),
  none: h.authStateOf(null),
  followedLogin: h.authStateOf({type: "basic", status: 200, ok: true, redirected: true,
    url: "https://console.jcronq.com/login"}),
  followedOther: h.authStateOf({type: "basic", status: 200, ok: true, redirected: true,
    url: "https://console.jcronq.com/loginx"}),
  mayNet: h.mayBeAuthFailure(new TypeError("Load failed")),
  may401: h.mayBeAuthFailure({status: 401}),
  may413: h.mayBeAuthFailure({status: 413}),
  may502: h.mayBeAuthFailure({status: 502}),
  key: h.unsentKey("console"),
  keyDefault: h.unsentKey(""),
};
console.log(JSON.stringify(out));
"""


def test_auth_helpers():
    mod = json.dumps((SRC / "chat-helpers.js").as_uri())
    r = subprocess.run(["node", "--input-type=module", "-e", SCRIPT % {"mod": mod}],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["cf"] == "signed-out"
    assert out["s401"] == "signed-out" and out["s403"] == "signed-out"
    assert out["ok"] == "ok" and out["s502"] == "error" and out["none"] == "offline"
    assert out["followedLogin"] == "signed-out" and out["followedOther"] == "ok"
    assert out["mayNet"] and out["may401"]
    assert not out["may413"] and not out["may502"]
    assert out["key"] == "alice-chat:unsent:console"
    assert out["keyDefault"] == "alice-chat:unsent:default"
