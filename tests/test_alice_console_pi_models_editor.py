"""alice-console — Providers editor (pi-models.json) serialisation.

Regression for 2026-12-18: Apply rewrote every model with
``"input": ["text"]`` and ``cacheRead/cacheWrite: 0`` (silently dropping
image input and cache prices), dropped unknown keys inside ``cost``,
reordered provider keys and wrote ``"apiKey": ""`` for key-less
providers (pi's schema rejects it). Apply now overlays the edited fields
onto the on-disk entry, so an untouched file round-trips byte-for-byte.

Also runs the pure frontend helpers (frontend/pi_models_form.js) under
node — number parsing/formatting and the edit-state ⇄ payload mapping.
"""

from __future__ import annotations

import copy
import importlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

_CONSOLE_DIR = Path(__file__).resolve().parents[1] / "apps" / "alice-console"
sys.path.insert(0, str(_CONSOLE_DIR))
try:
    main = importlib.import_module("backend.main")
except ImportError as e:
    pytest.skip(f"alice-console deps missing: {e}", allow_module_level=True)

# Synthetic registry — no real keys. Exercises: unknown top-level key,
# provider key order with extras, unknown model keys (compat/headers),
# an unknown key inside cost, image input, cache costs, absent optional
# fields (pi defaults), a key-less provider.
DOC = {
    "$comment": "synthetic test registry",
    "providers": {
        "llm-proxy": {
            "api": "openai-completions",
            "baseUrl": "http://alice-llm-proxy:4100/v1",
            "apiKey": "sk-test-not-real",
            "compat": {"supportsDeveloperRole": False},
            "models": [
                {
                    "id": "swift-qwen4-35b-a3b-q5",
                    "name": "Qwen4 35B A3B (swift)",
                    "reasoning": True,
                    "input": ["text", "image"],
                    "contextWindow": 262144,
                    "maxTokens": 32768,
                    "cost": {"input": 0, "output": 0, "cacheRead": 0.3,
                             "cacheWrite": 1.25, "currency": "USD"},
                    "compat": {"thinkingFormat": "qwen-chat-template"},
                    "x-alice-note": "keep me",
                },
                {"id": "qwen-local"},  # every optional field absent
            ],
        },
        "ollama-box": {
            "baseUrl": "http://10.0.0.9:11434/v1",
            "api": "openai-completions",
            "models": [{"id": "llama3", "contextWindow": 8192, "maxTokens": 2048,
                        "headers": {"X-Test": "1"}}],
        },
    },
}


@pytest.fixture
def pi_json(tmp_path, monkeypatch):
    p = tmp_path / "pi-models.json"
    p.write_text(json.dumps(DOC, indent=2) + "\n")
    monkeypatch.setattr(main, "PI_MODELS_JSON", p)
    return p


def _structured() -> dict:
    s = main._structured_pi_models()
    assert "error" not in s, s
    return s


def _apply(providers) -> dict:
    # Through JSON like the browser does.
    return main._apply_pi_models(json.loads(json.dumps({"providers": providers})))


def test_structured_exposes_all_fields_and_no_secret(pi_json) -> None:
    s = _structured()
    assert "sk-test-not-real" not in json.dumps(s["providers"])
    proxy = s["providers"][0]
    assert proxy["apiKey_set"] is True
    assert proxy["_key_order"] == ["api", "baseUrl", "apiKey", "compat", "models"]
    m = proxy["models"][0]
    assert m["input"] == ["text", "image"]
    assert m["reasoning"] is True
    assert (m["cache_read_cost"], m["cache_write_cost"]) == (0.3, 1.25)
    assert m["_extras"] == {"compat": {"thinkingFormat": "qwen-chat-template"},
                            "x-alice-note": "keep me"}
    # Absent fields show pi's defaults.
    bare = proxy["models"][1]
    assert (bare["contextWindow"], bare["maxTokens"], bare["input"]) == (128000, 16384, ["text"])


def test_unchanged_round_trip_is_byte_identical(pi_json) -> None:
    before = pi_json.read_text()
    r = _apply(_structured()["providers"])
    assert r["ok"], r
    assert pi_json.read_text() == before
    assert r["diff"] == ""


def test_edit_one_field_changes_only_that_field(pi_json) -> None:
    provs = _structured()["providers"]
    provs[0]["models"][0]["maxTokens"] = "16,384"  # formatted text is accepted
    assert _apply(provs)["ok"]
    want = copy.deepcopy(DOC)
    want["providers"]["llm-proxy"]["models"][0]["maxTokens"] = 16384
    assert json.loads(pi_json.read_text()) == want


def test_new_fields_editable(pi_json) -> None:
    provs = _structured()["providers"]
    m = provs[0]["models"][0]
    m["reasoning"] = False
    m["input"] = ["text"]
    m["cache_read_cost"] = 0.1
    m["cache_write_cost"] = 0
    bare = provs[0]["models"][1]
    bare["input"] = ["text", "image"]
    bare["reasoning"] = True
    assert _apply(provs)["ok"]
    got = json.loads(pi_json.read_text())["providers"]["llm-proxy"]["models"]
    assert got[0]["reasoning"] is False and got[0]["input"] == ["text"]
    assert got[0]["cost"] == {"input": 0, "output": 0, "cacheRead": 0.1,
                              "cacheWrite": 0, "currency": "USD"}
    assert got[0]["x-alice-note"] == "keep me"
    # Bare model gains only what changed; the rest stay pi defaults (absent).
    assert got[1] == {"id": "qwen-local", "reasoning": True, "input": ["text", "image"]}


def test_new_model_written_explicitly(pi_json) -> None:
    provs = _structured()["providers"]
    provs[1]["models"].append({
        "id": " new-model ", "name": "", "reasoning": False, "input": ["text"],
        "contextWindow": 65536, "maxTokens": 8192, "input_cost": 0,
        "output_cost": 0, "cache_read_cost": 0, "cache_write_cost": 0, "_extras": {},
    })
    assert _apply(provs)["ok"]
    got = json.loads(pi_json.read_text())["providers"]["ollama-box"]
    assert "apiKey" not in got  # no empty apiKey written
    assert got["models"][-1] == {
        "id": "new-model", "name": "new-model", "reasoning": False, "input": ["text"],
        "contextWindow": 65536, "maxTokens": 8192,
        "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
    }


def test_rename_keeps_unknown_keys(pi_json) -> None:
    provs = _structured()["providers"]
    provs[0]["models"][0]["id"] = "renamed"
    assert _apply(provs)["ok"]
    m = json.loads(pi_json.read_text())["providers"]["llm-proxy"]["models"][0]
    assert m["id"] == "renamed" and m["compat"] and m["cost"]["currency"] == "USD"


@pytest.mark.parametrize("field,value", [
    ("contextWindow", 0), ("contextWindow", "12k"), ("maxTokens", -5),
    ("maxTokens", None), ("input_cost", "abc"), ("input", ["audio"]),
])
def test_invalid_values_block_the_write(pi_json, field, value) -> None:
    before = pi_json.read_text()
    provs = _structured()["providers"]
    provs[0]["models"][0][field] = value
    r = _apply(provs)
    assert not r["ok"] and r["stage"] == "validate", r
    assert pi_json.read_text() == before


def test_api_key_preserved_and_never_echoed(pi_json) -> None:
    r = _apply(_structured()["providers"])
    assert "sk-test-not-real" not in json.dumps({k: v for k, v in r.items() if k != "diff"})
    assert json.loads(pi_json.read_text())["providers"]["llm-proxy"]["apiKey"] == "sk-test-not-real"


def test_legacy_payload_without_raw_keeps_extras(pi_json) -> None:
    provs = _structured()["providers"]
    for p in provs:
        p.pop("_key_order")
        for m in p["models"]:
            m.pop("_raw")
    assert _apply(provs)["ok"]
    m = json.loads(pi_json.read_text())["providers"]["llm-proxy"]["models"][0]
    assert m["compat"] == {"thinkingFormat": "qwen-chat-template"}
    assert m["input"] == ["text", "image"]
    assert m["cost"]["cacheWrite"] == 1.25


# ─── frontend helpers under node ───────────────────────────────────────

NODE = shutil.which("node")
FORM_JS = _CONSOLE_DIR / "frontend" / "pi_models_form.js"

NODE_TEST = r"""
const assert = require("assert");
const F = require(process.argv[1]);
const s = JSON.parse(process.argv[2]);
// formatting / parsing
assert.strictEqual(F.formatInt(262144), "262,144");
assert.strictEqual(F.formatInt(1000000), "1,000,000");
assert.strictEqual(F.formatInt(512), "512");
assert.strictEqual(F.parseIntInput("262,144"), 262144);
assert.strictEqual(F.parseIntInput(" 262 144 "), 262144);
assert.strictEqual(F.parseIntInput("262144"), 262144);
assert.strictEqual(F.parseIntInput(""), null);
assert.ok(Number.isNaN(F.parseIntInput("12k")));
assert.ok(Number.isNaN(F.parseIntInput("1.5")));
assert.strictEqual(F.parseCostInput("0.15"), 0.15);
assert.strictEqual(F.parseCostInput(""), 0);
assert.ok(Number.isNaN(F.parseCostInput("-1")));
assert.deepStrictEqual(F.setInputKind(["text"], "image", true), ["text", "image"]);
assert.deepStrictEqual(F.setInputKind(["text", "image"], "image", false), ["text"]);
// every field has help
for (const k of ["id", "name", "contextWindow", "maxTokens", "reasoning", "input", "cost"])
  assert.ok(F.HELP[k] && F.HELP[k].length > 20, k);
// edit-state → payload keeps every key (incl. _raw / _extras)
const out = [];
for (const p of s.providers) {
  const models = p.models.map(F.toEditState).map(F.toPayload);
  for (const [i, m] of models.entries()) {
    assert.deepStrictEqual(F.validateModel(F.toEditState(p.models[i])), []);
    for (const k of Object.keys(p.models[i])) assert.ok(k in m, `lost ${k}`);
    assert.deepStrictEqual(m._raw, p.models[i]._raw);
  }
  out.push({ ...p, models });
}
assert.ok(F.validateModel({ ...F.newModel(), id: "" }).length);
assert.ok(F.validateModel({ ...F.newModel(), id: "x", contextWindow: NaN }).length);
assert.deepStrictEqual(F.validateModel({ ...F.newModel(), id: "x" }), []);
process.stdout.write(JSON.stringify({ providers: out }));
"""


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_frontend_helpers_and_full_round_trip(pi_json) -> None:
    before = pi_json.read_text()
    s = _structured()
    r = subprocess.run([NODE, "-e", NODE_TEST, str(FORM_JS), json.dumps(s)],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    payload = json.loads(r.stdout)
    res = main._apply_pi_models(payload)
    assert res["ok"], res
    assert pi_json.read_text() == before


def test_page_loads_helpers_before_app_js() -> None:
    html = (_CONSOLE_DIR / "frontend" / "index.html").read_text()
    assert html.index("/pi_models_form.js") < html.index('src="/app.js"')
    deploy = (_CONSOLE_DIR / "scripts" / "deploy.sh").read_text()
    assert "[/pi_models_form.js]=apps/alice-console/frontend/pi_models_form.js" in deploy


# ─── routing: structured apply must not hit the raw-file route ─────────

def test_structured_apply_routes_win_over_raw_file_route() -> None:
    """``/api/config/{name}/apply`` used to be declared first and swallowed
    ``/api/config/pi-models/apply`` (KeyError → 500 on every Apply)."""
    from starlette.routing import Match

    def first_match(path: str):
        scope = {"type": "http", "path": path, "method": "POST"}
        for r in main.app.router.routes:
            if getattr(r, "path", None) and r.matches(scope)[0] == Match.FULL:
                return r.endpoint.__name__
        return None

    assert first_match("/api/config/pi-models/apply") == "structured_pi_models_apply"
    assert first_match("/api/config/principals/apply") == "structured_principals_apply"
    assert first_match("/api/config/pi-models.json/apply") == "config_apply"


# ─── browser pass (local temp instance, synthetic config) ──────────────

def test_editor_in_browser(tmp_path) -> None:
    pytest.importorskip("playwright.async_api")
    pytest.importorskip("ruamel.yaml")
    pytest.importorskip("uvicorn")
    script = _CONSOLE_DIR / "scripts" / "verify_pi_models_editor.py"
    r = subprocess.run([sys.executable, str(script), "--out", str(tmp_path)],
                       capture_output=True, text=True, timeout=600)
    out = r.stdout + r.stderr
    if "Executable doesn't exist" in out or "playwright install" in out:
        pytest.skip("chromium not installed for playwright")
    assert r.returncode == 0, out[-4000:]
    for vp in ("iphone", "ipad-portrait", "ipad-landscape", "desktop"):
        assert (tmp_path / f"{vp}.png").exists()
