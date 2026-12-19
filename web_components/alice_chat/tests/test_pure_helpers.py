"""Pure-helper tests for the shared ``<alice-chat>`` component.

The helpers live in ``src/chat-helpers.js`` and are import-safe for both
the browser and node. We run them under node in a subprocess, same
pattern as ``tests/test_status_site_chat_ux_js.py``.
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

// Enter-send semantics (plus IME + shift).
out.enter = ux.shouldSubmitOnKey({key: "Enter", shiftKey: false, isComposing: false, keyCode: 13});
out.shiftEnter = ux.shouldSubmitOnKey({key: "Enter", shiftKey: true});
out.ime = ux.shouldSubmitOnKey({key: "Enter", isComposing: true});
out.imeKeyCode = ux.shouldSubmitOnKey({key: "Enter", keyCode: 229});
out.letter = ux.shouldSubmitOnKey({key: "a"});

// Paste filter.
const png = {name: "image.png", type: "image/png"};
const items = [
  {kind: "string", type: "text/plain", getAsFile: () => null},
  {kind: "file", type: "image/png", getAsFile: () => png},
  {kind: "file", type: "application/zip", getAsFile: () => ({name: "x.zip"})},
];
out.pasted = ux.imageFilesFromClipboard({items}).map(f => f.name);
out.pastedNull = ux.imageFilesFromClipboard(null).length;

// Attachment naming.
const when = new Date("2026-03-04T05:06:07.890Z");
out.nameGeneric = ux.attachmentName(png, 0, when);
out.nameJpeg = ux.attachmentName({name: "", type: "image/jpeg"}, 0, when);
out.nameKept = ux.attachmentName({name: "report.pdf", type: "application/pdf"});

// Attachment validation.
out.tooMany = ux.validateAttachment({name: "a.png", size: 1}, ux.MAX_FILES);
out.tooBig = ux.validateAttachment({name: "a.png", size: ux.MAX_PER_FILE + 1}, 0);
out.ok = ux.validateAttachment({name: "a.png", size: 10}, 0);

// Stickiness + load-older.
const el = (top, h, c) => ({scrollTop: top, scrollHeight: h, clientHeight: c});
out.atBottom = ux.isNearBottom(el(500, 1000, 500));
out.scrolledUp = ux.isNearBottom(el(100, 1000, 500));
out.nearTop = ux.isNearTop({scrollTop: 150});
out.notNearTop = ux.isNearTop({scrollTop: 400});

// Dedup key.
out.rowKeyMsg = ux.chatRowKey({from: "jason", at: "t1", text: "x"});
out.rowKeyGroup = ux.chatRowKey({variant: "working-group", turn_id: "T"});
out.rowKeyCid = ux.chatRowKey({from: "jason", at: 5, text: "x", client_id: "C1"});
out.cidDistinct = ux.newClientId() !== ux.newClientId();
const pend = [{from: "jason", text: "a", client_id: "P1"}, {from: "jason", text: "b ", client_id: "P2"}];
out.matchCid = ux.matchPendingEcho(pend, {from: "jason", text: "zzz", client_id: "P2"});
out.matchCidMiss = ux.matchPendingEcho(pend, {from: "jason", text: "a", client_id: "OTHER"});
out.matchText = ux.matchPendingEcho(pend, {from: "jason", text: "b", at: "2026-12-16T21:48:03Z"});
out.matchAlice = ux.matchPendingEcho(pend, {from: "alice", text: "a"});
out.matchSelf = ux.matchPendingEcho(pend, {from: "jason", text: "a", _pending: true});
// Text fallback guards: an already-rendered or much-older identical row
// must not claim a fresh echo; skewed-but-recent rows still do.
const pendT = [{from: "jason", text: "hi", at: 1797000000, client_id: "T1"}];
const old = {from: "jason", text: "hi", at: "2026-12-01T12:00:00Z"};
out.matchRendered = ux.matchPendingEcho(pendT, {from: "jason", text: "hi", at: 1797000003},
  {isRendered: k => k === ux.chatRowKey({from: "jason", text: "hi", at: 1797000003})});
out.matchOld = ux.matchPendingEcho(pendT, old);
out.matchSkew = ux.matchPendingEcho(pendT, {from: "jason", text: "hi", at: 1797000000 - 30});
out.matchFresh = ux.matchPendingEcho(pendT, {from: "jason", text: "hi", at: 1797000002},
  {isRendered: () => false});

// Earliest-at cursor.
out.earliest = ux.earliestAt([
  {variant: "working-group", at: "2026-11-06T00:00:00+00:00"},
  {from: "a", at: "2026-11-06T02:00:00+00:00"},
  {from: "b", at: "2026-11-06T01:00:00+00:00"},
]);
out.earliestNone = ux.earliestAt([{variant: "working-group"}]);

// base64 (stubbed FileReader so it runs in pure node).
globalThis.FileReader = class {
  readAsDataURL(f) { this.result = "data:image/png;base64,UE5H"; setTimeout(() => this.onload(), 0); }
};
out.b64 = await ux.readAsBase64({});

// chatTextToHtml — escape, bold, links, code spans.
out.htmlBold = ux.chatTextToHtml("**hi** <x>");
out.htmlCode = ux.chatTextToHtml("`x` y");
out.htmlLink = ux.chatTextToHtml("see https://example.com now");

// Strip leading quote block.
out.quoteBasic = ux.stripLeadingQuoteBlock("> prev\n> more\n\nnew reply");
out.quoteNone = ux.stripLeadingQuoteBlock("hello");

// Message actions (rewind / edit / delete).
out.lpStill = ux.longPressMoved({x: 10, y: 10}, {x: 14, y: 13});
out.lpMoved = ux.longPressMoved({x: 10, y: 10}, {x: 10, y: 40});
out.actServer = ux.rowIsActionable({from: "alice", at: "2026-12-17T01:00:00-0500"});
out.actPending = ux.rowIsActionable({from: "jason", at: "x", _pending: true});
out.actLocal = ux.rowIsActionable({from: "alice", at: "x", _local: true});
out.actNumericAt = ux.rowIsActionable({from: "alice", at: 123});
out.actGroup = ux.rowIsActionable({variant: "working-group", at: "x"});
const pv = (dropped, plan) => ({display_rows_dropped: dropped, plan});
out.descRewindJason = ux.describeMutation("rewind", {from: "jason"},
  pv(4, {resend: true, target_turn: "t", other_channel_turns_dropped: 2}));
out.descRewindAlice = ux.describeMutation("rewind", {from: "alice"}, pv(1, {target_turn: "t"}));
out.descRewindAliceEnd = ux.describeMutation("rewind", {from: "alice"}, pv(0, {target_turn: "t"}));
out.descEditAlice = ux.describeMutation("edit", {from: "alice"}, pv(0, {target_turn: "t"}));
out.descEditJasonAtt = ux.describeMutation("edit", {from: "jason", attachments: [{}]},
  pv(1, {resend: true, target_turn: "t"}));
out.descDeleteUnseen = ux.describeMutation("delete", {from: "jason"}, pv(1, {target_turn: null}));

// Working bar (no turn timeout; elapsed time + metadata-only label).
out.el9 = ux.fmtElapsed(9.7);
out.el252 = ux.fmtElapsed(252);
out.elHour = ux.fmtElapsed(3780);
out.elNeg = ux.fmtElapsed(-5);
out.lblThink = ux.workingLabel({activity: "thinking", elapsed: 252});
out.lblStep = ux.workingLabel({activity: "thinking", step: "Read", elapsed: 3});
out.lblLost = ux.workingLabel({lost: true, step: "Read", elapsed: 61});
out.lblPlain = ux.workingLabel({});

console.log(JSON.stringify(out));
"""


@pytest.fixture(scope="module")
def result(tmp_path_factory):
    mod = json.dumps((SRC / "chat-helpers.js").as_uri())
    script = tmp_path_factory.mktemp("node") / "t.mjs"
    script.write_text(SCRIPT % {"mod": mod})
    proc = subprocess.run(
        ["node", str(script)], capture_output=True, text=True, timeout=30
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_enter_send_semantics(result):
    assert result["enter"] is True
    assert result["shiftEnter"] is False
    assert result["ime"] is False
    assert result["imeKeyCode"] is False
    assert result["letter"] is False


def test_paste_filters_to_image_files(result):
    assert result["pasted"] == ["image.png"]
    assert result["pastedNull"] == 0


def test_attachment_name(result):
    assert result["nameGeneric"] == "pasted-20260304T050607.png"
    assert result["nameJpeg"] == "pasted-20260304T050607.jpg"
    assert result["nameKept"] == "report.pdf"


def test_attachment_validation(result):
    assert "At most" in result["tooMany"]
    assert "over" in result["tooBig"]
    assert result["ok"] == ""
    assert result["b64"] == "UE5H"


def test_stickiness_and_load_older(result):
    assert result["atBottom"] is True
    assert result["scrolledUp"] is False
    assert result["nearTop"] is True
    assert result["notNearTop"] is False


def test_dedup_and_earliest(result):
    assert result["rowKeyMsg"] == "jason|t1|x"
    assert result["rowKeyGroup"] == "wg:T"
    assert result["rowKeyCid"] == "cid:C1"
    assert result["cidDistinct"] is True
    assert result["matchCid"] == 1
    assert result["matchCidMiss"] == -1
    assert result["matchText"] == 1
    assert result["matchAlice"] == -1
    assert result["matchSelf"] == -1
    assert result["matchRendered"] == -1
    assert result["matchOld"] == -1
    assert result["matchSkew"] == 0
    assert result["matchFresh"] == 0
    assert result["earliest"] == "2026-11-06T01:00:00+00:00"
    assert result["earliestNone"] is None


def test_markdown_safe(result):
    # html escape + bold markdown + code + link
    assert "<strong>hi</strong>" in result["htmlBold"]
    assert "&lt;x&gt;" in result["htmlBold"]
    assert "<code>x</code>" in result["htmlCode"]
    assert '<a href="https://example.com"' in result["htmlLink"]


def test_strip_leading_quote(result):
    assert result["quoteBasic"]["rest"] == "new reply"
    assert result["quoteBasic"]["quoted"].startswith("> prev")
    assert result["quoteNone"]["rest"] == "hello"
    assert result["quoteNone"]["quoted"] is None


def test_bundle_assets_present():
    for name in ("alice-chat.js", "chat-helpers.js", "marked.min.js", "manifest.json"):
        assert (SRC / name).exists(), f"missing bundle asset: {name}"


def test_component_declares_shadow_dom():
    body = (SRC / "alice-chat.js").read_text()
    # Phase 1 hard-requirement: Shadow DOM for CSS isolation.
    assert "attachShadow({mode: \"open\"})" in body
    # Pure-helper import — ensures we don't duplicate logic in the element.
    assert "./chat-helpers.js" in body


def test_message_action_helpers(result):
    assert result["lpStill"] is False and result["lpMoved"] is True
    assert result["actServer"] is True
    assert not any(result[k] for k in ("actPending", "actLocal", "actNumericAt", "actGroup"))


def test_describe_mutation(result):
    assert result["descRewindJason"].startswith("Drops 3 later messages, cuts Alice's memory")
    assert "Also forgets 2 turns from other channels" in result["descRewindJason"]
    assert result["descRewindAlice"] == "Drops 1 later message from the chat and from Alice's memory."
    assert result["descRewindAliceEnd"].startswith("Nothing after this message")
    assert result["descEditAlice"] == "Rewrites this message in the chat and in Alice's memory."
    assert result["descEditJasonAtt"].startswith("Sends your edited message")
    assert result["descEditJasonAtt"].endswith("Attachments aren't re-sent.")
    assert result["descDeleteUnseen"].endswith("(Alice never saw this message.)")


def test_working_bar_elapsed_and_labels(result):
    assert [result["el9"], result["el252"], result["elHour"], result["elNeg"]] == [
        "9s", "4m 12s", "1h 3m", "0s",
    ]
    assert result["lblThink"] == "Alice is thinking… · 4m 12s"
    assert result["lblStep"] == "Alice is working… (Read) · 3s"
    assert result["lblLost"] == "Connection to Alice lost — reconnecting… · 1m 1s"
    assert result["lblPlain"] == "Alice is working…"
