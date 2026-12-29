"""``draftSpeech`` in ``src/chat-helpers.js``: a streamed reply → prose
chunks now, non-prose blocks (lists, tables, checklists, code) whole once
they end, in order. Run under node."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")

# Feed ``text`` one character at a time like a live draft, then the final
# reply, collecting every item in the order it would be queued.
SCRIPT = r"""
import * as ux from %(mod)s;
const cases = %(cases)s;
const out = {};
for (const [name, text] of Object.entries(cases)) {
  let next = 0; const items = []; const ticks = [];
  for (let k = 1; k <= text.length; k++) {
    const r = ux.draftSpeech(text.slice(0, k), next);
    if (r.items.length) ticks.push(k);
    items.push(...r.items); next = r.next;
  }
  const r = ux.draftSpeech(text, next, {final: true, first: next === 0});
  items.push(...r.items);
  out[name] = {items, ticks, next: r.next, len: text.length};
}
out.block = [ux.isBlockLine("- a"), ux.isBlockLine("1. a"), ux.isBlockLine("| a |"),
             ux.isBlockLine("✅ done"), ux.isBlockLine("[x] done"), ux.isBlockLine("Plain words."),
             ux.isBlockLine("Done 🎉 and 🚀"), ux.isBlockLine("Done 🎉.")];
out.oneShot = ux.draftSpeech("Intro line here.\n- a\n- b", 0);
console.log(JSON.stringify(out));
"""

CASES = {
    "checklist": "Here's where things stand tonight.\n✅ Deploy to Bazzite\n⏳ aimax1 deploy\n\n"
                 "I'll ping you when it's done. One more thing.",
    "table": "Temperatures right now:\n| Room | Temp |\n|---|---|\n| Office | 21°C |\n| Gym | 18°C |\nThat's all.",
    "bullets_final": "The plan is simple, Jason:\n- Pull the branch\n- Run the tests",
    "code": "Run this one:\n```bash\ndocker ps\n```\nThen tell me what it says.",
    "prose": "The lights are off. I turned on the porch light too, since it's getting dark.",
    "address": "Her address is sam@example.org. The page is www.example.com. That's it.",
    "dots": "…",
}


def _run() -> dict:
    mod = json.dumps((SRC / "chat-helpers.js").as_uri())
    r = subprocess.run(["node", "--input-type=module", "-e",
                        SCRIPT % {"mod": mod, "cases": json.dumps(CASES)}],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


@pytest.fixture(scope="module")
def out():
    return _run()


def test_checklist_block_held_and_ordered(out):
    c = out["checklist"]
    assert c["items"] == [
        {"text": "Here's where things stand tonight."},
        {"block": "✅ Deploy to Bazzite\n⏳ aimax1 deploy", "context": "Here's where things stand tonight."},
        {"text": "I'll ping you when it's done."},
        {"text": "One more thing."},
    ]
    assert c["next"] == c["len"]
    text = CASES["checklist"]
    # Intro sentence spoken before the checklist streams in; the block only
    # once the blank line after it arrives.
    assert c["ticks"][0] <= text.index("\n✅") + 1
    assert c["ticks"][1] == text.index("\n\n") + 2


def test_table_block(out):
    assert out["table"]["items"] == [
        {"text": "Temperatures right now:"},
        {"block": "| Room | Temp |\n|---|---|\n| Office | 21°C |\n| Gym | 18°C |", "context": "Temperatures right now:"},
        {"text": "That's all."},
    ]


def test_block_at_end_waits_for_final(out):
    b = out["bullets_final"]
    assert b["items"] == [
        {"text": "The plan is simple, Jason:"},
        {"block": "- Pull the branch\n- Run the tests", "context": "The plan is simple, Jason:"},
    ]
    assert b["ticks"] == [CASES["bullets_final"].index("\n-") + 1]   # only the intro streamed live
    assert out["oneShot"]["items"] == [{"text": "Intro line here."}]  # open list: held


def test_code_block_is_one_block(out):
    assert out["code"]["items"] == [
        {"text": "Run this one:"},
        {"block": "```bash\ndocker ps\n```", "context": "Run this one:"},
        {"text": "Then tell me what it says."},
    ]


def test_plain_prose_streams_sentences(out):
    p = out["prose"]
    assert p["items"] == [{"text": "The lights are off."},
                          {"text": "I turned on the porch light too, since it's getting dark."}]
    assert p["ticks"][0] < len(CASES["prose"])   # first sentence before the reply ends


def test_is_block_line(out):
    assert out["block"] == [True, True, True, True, True, False, True, False]


def test_an_address_stays_in_one_piece_and_dots_are_silent():
    out = _run()
    assert [i["text"] for i in out["address"]["items"]] == [
        "Her address is sam@example.org.", "The page is www.example.com.", "That's it."]
    assert out["dots"]["items"] == []
