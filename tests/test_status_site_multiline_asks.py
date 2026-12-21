"""Multi-line + linked asks (Jason 2026-12-21: "the todo is hard to follow").

An ask's first line is the bullet; further lines nest under it. A
``link`` field renders as a tappable link. Single-line asks must render
byte-identically to the old ``- [ ] <text>`` shape.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timezone

from status_site import cli
from status_site import todos as _todos
from status_site.sources import common as _common
from status_site.sources import done_today as _done
from status_site.sources import waiting_on_you as _woy

STEPS_ASK = (
    "**Turn off email-code login**: 1 minute in the Cloudflare dashboard.\n"
    "1. Open Zero Trust → Access → Applications\n"
    "2. Edit alice-console → Login methods\n"
    "3. Untick One-time PIN, keep Google → Save\n"
    "- I can't see login methods with my key\n"
    "Default you approved this morning."
)


def _rec(text, **kw):
    base = {"id": "a1", "text": text, "created": "2026-12-21T13:00:00+00:00", "resolved": False}
    base.update(kw)
    return base


# ── markdown shape ──────────────────────────────────────────────────


def test_single_line_render_is_byte_identical():
    recs = [_rec("**Do X**: because (a) → b"), _rec("  plain one  ", id="a2", created="2026-12-21T14:00:00+00:00")]
    old = "\n".join(f"- [ ] {r['text'].strip()}" for r in recs)
    assert _woy.render_structured(recs) == old


def test_single_line_done_today_byte_identical():
    assert _done._render_ask_line({"text": " **Done** thing "}) == "- [x] **Done** thing"
    assert _done._render_ask_line({"text": ""}) == "- [x] (unnamed ask)"


def test_multiline_nests_steps_bullets_and_paragraph():
    out = _woy.render_structured([_rec(STEPS_ASK)])
    assert out.splitlines() == [
        "- [ ] **Turn off email-code login**: 1 minute in the Cloudflare dashboard.",
        "  1. Open Zero Trust → Access → Applications",
        "  2. Edit alice-console → Login methods",
        "  3. Untick One-time PIN, keep Google → Save",
        "  - I can't see login methods with my key",
        "",
        "  Default you approved this morning.",
    ]


def test_prose_directly_under_headline_uses_hard_break_not_blank():
    out = _woy.render_structured([_rec("**T**: ctx\nmore context\nand more")])
    assert out == "- [ ] **T**: ctx\\\n  more context\\\n  and more"
    assert "\n\n" not in out  # a blank line would make the whole list loose


def test_indented_input_is_dedented_and_blank_lines_dropped():
    out = _woy.render_structured([_rec("**T**: ctx\n\n    1. a\n       more a\n    2. b\n")])
    assert out == "- [ ] **T**: ctx\n  1. a\n     more a\n  2. b"


def test_link_field_appended_to_headline():
    out = _woy.render_structured([_rec("**Open it**: now", link={"label": "Open →", "url": "https://x.test/a?b=c"})])
    assert out == "- [ ] **Open it**: now [Open →](https://x.test/a?b=c)"


def test_non_http_link_ignored():
    assert _common.ask_link({"link": {"url": "javascript:alert(1)"}}) is None
    assert _woy.render_structured([_rec("a", link={"url": "javascript:x"})]) == "- [ ] a"


def test_done_today_multiline_nests_under_checked_item():
    out = _done.render([], [_rec(STEPS_ASK, resolved=True)], now=datetime(2026, 12, 21, tzinfo=timezone.utc))
    assert "- [x] **Turn off email-code login**: 1 minute in the Cloudflare dashboard.\n  1. Open Zero Trust" in out
    assert "\n  - I can't see login methods with my key\n" in out


def test_markdown_block_for_sse_rows():
    md = _common.ask_markdown_block(STEPS_ASK, {"label": "Go", "url": "https://x.test"})
    assert md.splitlines()[0] == "**Turn off email-code login**: 1 minute in the Cloudflare dashboard. [Go](https://x.test)"
    assert md.splitlines()[1] == "1. Open Zero Trust → Access → Applications"
    assert _common.ask_markdown_block("one line") == "one line"


# ── title / gist / card consumers ───────────────────────────────────


def test_split_title_gist_still_one_line():
    title, gist = _woy._split_title_gist(STEPS_ASK)
    assert title.startswith("**Turn off email-code login**")
    assert "\n" not in gist
    assert gist.startswith("Open Zero Trust")  # list markers dropped


def test_card_rows_keep_structure_and_extract_links():
    rec = _rec(
        "**Turn off login**: [open Access apps](https://dash.test/apps), then Save\n1. a\n2. b",
        link={"label": "Docs", "url": "https://docs.test"},
    )
    [card] = _woy.build_card_rows([rec], now=datetime(2026, 12, 21, 14, tzinfo=timezone.utc))
    assert card["title"] == "Turn off login: open Access apps, then Save"
    assert card["detailsExcerpt"] == "1. a\n2. b"
    assert card["links"] == [
        {"label": "open Access apps", "url": "https://dash.test/apps"},
        {"label": "Docs", "url": "https://docs.test"},
    ]


def test_card_html_renders_link_anchor():
    html_out = _woy.render_cards([_rec("**Go**: x", link={"url": "https://x.test/?a=1&b=2"})])
    assert 'href="https://x.test/?a=1&amp;b=2"' in html_out
    assert ">Open →</a>" in html_out


def test_todos_build_todo_multiline_and_links():
    todo = _todos.build_todo(_rec(STEPS_ASK, link={"url": "https://x.test"}))
    assert todo["title"] == "Turn off email-code login: 1 minute in the Cloudflare dashboard."
    assert todo["detailsExcerpt"].splitlines()[0] == "1. Open Zero Trust → Access → Applications"
    assert todo["links"] == [{"label": "Open →", "url": "https://x.test"}]
    assert _todos.title_and_excerpt(STEPS_ASK)[0].startswith("**Turn off")


# ── waiting-ask CLI ─────────────────────────────────────────────────


def _records(tmp_path):
    return [json.loads(ln) for ln in (tmp_path / "asks.jsonl").read_text().splitlines()]


def test_cli_keeps_real_newlines(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("STATUS_DIR", str(tmp_path))
    assert cli.main_waiting_ask(["**T**: ctx\n1. a\n2. b"]) == 0
    raw = (tmp_path / "asks.jsonl").read_text()
    assert raw.count("\n") == 1  # one JSONL line; newlines JSON-escaped
    [rec] = _records(tmp_path)
    assert rec["text"] == "**T**: ctx\n1. a\n2. b"


def test_cli_step_and_link_flags(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("STATUS_DIR", str(tmp_path))
    rc = cli.main_waiting_ask([
        "**T**: ctx", "--step", "first", "--step", "second  thing",
        "--link", "Open dash=https://x.test/a?b=c",
    ])
    assert rc == 0
    [rec] = _records(tmp_path)
    assert rec["text"] == "**T**: ctx\n1. first\n2. second thing"
    assert rec["link"] == {"label": "Open dash", "url": "https://x.test/a?b=c"}
    assert _woy.render_structured([rec]) == (
        "- [ ] **T**: ctx [Open dash](https://x.test/a?b=c)\n  1. first\n  2. second thing"
    )


def test_cli_bare_link_with_query_equals(tmp_path, monkeypatch):
    monkeypatch.setenv("STATUS_DIR", str(tmp_path))
    assert cli.main_waiting_ask(["x", "--link", "https://x.test/?k=v"]) == 0
    assert _records(tmp_path)[0]["link"] == {"label": "Open →", "url": "https://x.test/?k=v"}


def test_cli_rejects_bad_link(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("STATUS_DIR", str(tmp_path))
    assert cli.main_waiting_ask(["x", "--link", "label=ftp://nope"]) == 2
    assert not (tmp_path / "asks.jsonl").exists()


def test_cli_list_prints_multiline_indented(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("STATUS_DIR", str(tmp_path))
    cli.main_waiting_ask(["**T**: ctx", "--step", "a"])
    capsys.readouterr()
    cli.main_waiting_ask(["--list"])
    out = capsys.readouterr().out.splitlines()
    assert out[0].endswith(": **T**: ctx")
    assert out[1] == "    1. a"


def test_resolved_today_still_filters(tmp_path):
    rec = _rec(STEPS_ASK, resolved=True, resolved_at="2026-12-21T09:00:00-05:00")
    assert _done.resolved_today([rec], date(2026, 12, 21)) == [rec]


# ── ask snooze ──────────────────────────────────────────────────────


def test_snoozed_ask_hidden_until_due():
    now = datetime(2026, 12, 21, 14, tzinfo=timezone.utc)
    recs = [_rec("later", snooze_until="2026-12-22T09:00:00-05:00"), _rec("due", id="a2", snooze_until="2026-12-21T08:00:00-05:00")]
    assert [r["id"] for r in _woy.unresolved_asks(recs, now=now)] == ["a2"]


def test_snooze_endpoint_sets_snooze_until(tmp_path):
    from status_site.server import Config, handle_todo_snooze, ReplyError
    import pytest

    status = tmp_path / "status"
    status.mkdir()
    (status / "asks.jsonl").write_text(json.dumps(_rec("x")) + "\n")
    cfg = Config(status_dir=status, surface_dir=tmp_path, upload_dir=tmp_path, key="k")
    out = handle_todo_snooze(cfg, "a1", {"key": "k"})
    assert out["ok"] and out["snooze_until"]
    [rec] = _common.read_asks(status / "asks.jsonl")
    assert rec["snooze_until"] == out["snooze_until"] and not rec.get("resolved")
    assert _woy.unresolved_asks([rec]) == []
    with pytest.raises(ReplyError):
        handle_todo_snooze(cfg, "a1", {"key": "wrong"})
    with pytest.raises(ReplyError):
        handle_todo_snooze(cfg, "nope", {"key": "k"})
