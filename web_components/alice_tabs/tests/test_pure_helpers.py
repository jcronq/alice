"""Pure-helper tests for the shared ``<alice-tabs>`` component.

The helpers live in ``src/tabs-helpers.js`` and are import-safe for
both the browser and node. We run them under node in a subprocess,
same pattern as ``web_components/alice_chat/tests/test_pure_helpers.py``.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None, reason="node not installed"
)

SCRIPT = r"""
import * as ux from %(mod)s;
const out = {};

// --- tab key / label / candidate filter ---
const mk = (attrs) => {
  const el = {
    nodeType: 1,
    dataset: {},
    _attrs: {},
    getAttribute(k) { return this._attrs[k] ?? null; },
    setAttribute(k, v) { this._attrs[k] = String(v); },
  };
  for (const [k, v] of Object.entries(attrs || {})) {
    if (k === "hidden") { el.hidden = !!v; continue; }
    if (k.startsWith("data-")) {
      // Map data-tab-label → dataset.tabLabel etc.
      const dsKey = k.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
      el.dataset[dsKey] = v;
    } else {
      el._attrs[k] = v;
    }
  }
  return el;
};

out.keyFromData = ux.tabKey(mk({"data-tab": "Chat"}), 0);
out.keyFromIndex = ux.tabKey(mk({}), 3);
out.keyEmpty = ux.tabKey(mk({"data-tab": ""}), 7);

out.labelDefault = ux.tabLabel(mk({"data-tab": "Chat"}), "Chat");
out.labelOverride = ux.tabLabel(
  mk({"data-tab": "Chat", "data-tab-label": "Chat with Alice"}),
  "Chat"
);

out.candidateOk = ux.isTabCandidate(mk({"data-tab": "a"}));
out.candidateHidden = ux.isTabCandidate(mk({"data-tab": "a", hidden: true}));
out.candidateAriaHidden = ux.isTabCandidate(mk({"data-tab": "a", "aria-hidden": "true"}));
out.candidateDisabled = ux.isTabCandidate(mk({"data-tab": "a", "data-tab-disabled": "true"}));
out.candidateTextNode = ux.isTabCandidate({nodeType: 3});

const kids = [
  mk({"data-tab": "Chat"}),
  mk({"data-tab": "Config"}),
  mk({"data-tab": "Secret", hidden: true}),
  mk({"data-tab": "Services"}),
];
const tabs = ux.collectTabs(kids);
out.collectKeys = tabs.map(t => t.key);
out.collectLen = tabs.length;

// --- active resolution ---
out.activeExists = ux.resolveActiveKey("Config", tabs);
out.activeMissingFallback = ux.resolveActiveKey("Nope", tabs);
out.activeNull = ux.resolveActiveKey(null, tabs);
out.activeEmptyList = ux.resolveActiveKey("Chat", []);

// --- indexOfKey ---
out.idxHit = ux.indexOfKey(tabs, "Services");
out.idxMiss = ux.indexOfKey(tabs, "Nope");

// --- orientation ---
out.oH = ux.normaliseOrientation("horizontal");
out.oV = ux.normaliseOrientation("vertical");
out.oJunk = ux.normaliseOrientation("sideways");
out.oNull = ux.normaliseOrientation(null);

// --- attribute truthy (HTML boolean idiom) ---
out.attrEmpty = ux.attrTruthy("");
out.attrTrue = ux.attrTruthy("true");
out.attrOne = ux.attrTruthy("1");
out.attrYes = ux.attrTruthy("yes");
out.attrFalse = ux.attrTruthy("false");
out.attrZero = ux.attrTruthy("0");
out.attrNull = ux.attrTruthy(null);
out.attrRandom = ux.attrTruthy("maybe");

// --- keyboard nav ---
const horiz = "horizontal";
const vert = "vertical";
out.nkRightH = ux.navKeyIntent({key: "ArrowRight"}, horiz, 0, 3);
out.nkLeftH = ux.navKeyIntent({key: "ArrowLeft"}, horiz, 0, 3);
out.nkUpV = ux.navKeyIntent({key: "ArrowUp"}, vert, 1, 3);
out.nkDownV = ux.navKeyIntent({key: "ArrowDown"}, vert, 1, 3);
out.nkHome = ux.navKeyIntent({key: "Home"}, horiz, 2, 3);
out.nkEnd = ux.navKeyIntent({key: "End"}, horiz, 0, 3);
out.nkEnter = ux.navKeyIntent({key: "Enter"}, horiz, 0, 3);
out.nkSpace = ux.navKeyIntent({key: " "}, horiz, 0, 3);
out.nkDelete = ux.navKeyIntent({key: "Delete"}, horiz, 0, 3);
out.nkOther = ux.navKeyIntent({key: "x"}, horiz, 0, 3);
out.nkEmpty = ux.navKeyIntent({key: "ArrowRight"}, horiz, 0, 0);
// Vertical bar must NOT respond to horizontal arrows.
out.nkRightInV = ux.navKeyIntent({key: "ArrowRight"}, vert, 0, 3);

// --- reorder ---
out.reorderBasic = ux.reorder(["a", "b", "c", "d"], "a", 2);
out.reorderBack = ux.reorder(["a", "b", "c"], "c", 0);
out.reorderClampHigh = ux.reorder(["a", "b", "c"], "a", 99);
out.reorderClampLow = ux.reorder(["a", "b", "c"], "c", -5);
out.reorderNoMove = ux.reorder(["a", "b", "c"], "b", 1);
out.reorderUnknown = ux.reorder(["a", "b", "c"], "zz", 0);
out.orderChangedTrue = ux.orderChanged(["a","b","c"], ["b","a","c"]);
out.orderChangedFalse = ux.orderChanged(["a","b","c"], ["a","b","c"]);
out.orderChangedLen = ux.orderChanged(["a","b"], ["a","b","c"]);

console.log(JSON.stringify(out));
"""


@pytest.fixture(scope="module")
def result(tmp_path_factory):
    mod = json.dumps((SRC / "tabs-helpers.js").as_uri())
    script = tmp_path_factory.mktemp("node") / "t.mjs"
    script.write_text(SCRIPT % {"mod": mod})
    proc = subprocess.run(
        ["node", str(script)], capture_output=True, text=True, timeout=30
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    return json.loads(proc.stdout)


def test_tab_key_label(result):
    assert result["keyFromData"] == "Chat"
    assert result["keyFromIndex"] == "3"
    assert result["keyEmpty"] == "7"
    assert result["labelDefault"] == "Chat"
    assert result["labelOverride"] == "Chat with Alice"


def test_candidate_filter(result):
    assert result["candidateOk"] is True
    assert result["candidateHidden"] is False
    assert result["candidateAriaHidden"] is False
    assert result["candidateDisabled"] is False
    assert result["candidateTextNode"] is False


def test_collect_skips_hidden(result):
    assert result["collectKeys"] == ["Chat", "Config", "Services"]
    assert result["collectLen"] == 3


def test_active_resolution(result):
    assert result["activeExists"] == "Config"
    assert result["activeMissingFallback"] == "Chat"  # falls back to first
    assert result["activeNull"] == "Chat"
    assert result["activeEmptyList"] is None


def test_index_of_key(result):
    assert result["idxHit"] == 2
    assert result["idxMiss"] == -1


def test_orientation(result):
    assert result["oH"] == "horizontal"
    assert result["oV"] == "vertical"
    assert result["oJunk"] == "horizontal"
    assert result["oNull"] == "horizontal"


def test_attr_truthy(result):
    assert result["attrEmpty"] is True     # bare attribute present
    assert result["attrTrue"] is True
    assert result["attrOne"] is True
    assert result["attrYes"] is True
    assert result["attrFalse"] is False
    assert result["attrZero"] is False
    assert result["attrNull"] is False
    assert result["attrRandom"] is False   # strict: only known truthy strings


def test_keyboard_nav(result):
    assert result["nkRightH"] == {"type": "move", "index": 1}
    assert result["nkLeftH"] == {"type": "move", "index": 2}  # wrap backward
    assert result["nkUpV"] == {"type": "move", "index": 0}
    assert result["nkDownV"] == {"type": "move", "index": 2}
    assert result["nkHome"] == {"type": "move", "index": 0}
    assert result["nkEnd"] == {"type": "move", "index": 2}
    assert result["nkEnter"] == {"type": "activate"}
    assert result["nkSpace"] == {"type": "activate"}
    assert result["nkDelete"] == {"type": "close"}
    assert result["nkOther"] == {"type": "ignore"}
    assert result["nkEmpty"] == {"type": "ignore"}
    # Orientation discipline: vertical bar ignores horizontal arrows.
    assert result["nkRightInV"] == {"type": "ignore"}


def test_reorder(result):
    assert result["reorderBasic"] == ["b", "c", "a", "d"]
    assert result["reorderBack"] == ["c", "a", "b"]
    assert result["reorderClampHigh"] == ["b", "c", "a"]
    assert result["reorderClampLow"] == ["c", "a", "b"]
    assert result["reorderNoMove"] == ["a", "b", "c"]
    assert result["reorderUnknown"] == ["a", "b", "c"]
    assert result["orderChangedTrue"] is True
    assert result["orderChangedFalse"] is False
    assert result["orderChangedLen"] is True


def test_bundle_assets_present():
    for name in ("alice-tabs.js", "tabs-helpers.js", "manifest.json"):
        assert (SRC / name).exists(), f"missing bundle asset: {name}"


def test_component_declares_shadow_dom():
    body = (SRC / "alice-tabs.js").read_text()
    # Phase 1 hard-requirement: Shadow DOM for CSS isolation.
    assert "attachShadow({ mode: \"open\" })" in body
    # Pure-helper import — ensures we don't duplicate logic in the element.
    assert "./tabs-helpers.js" in body
    # ARIA tabs pattern wired up.
    assert "role=\"tablist\"" in body or 'role="tablist"' in body
    assert "role\", \"tab\"" in body or 'role", "tab"' in body
