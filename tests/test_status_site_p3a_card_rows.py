"""Tests for the Phase 3a ``your_todo_cards`` payload.

Exercises the two ``build_card_rows`` helpers that feed the Overview
``your_todo_cards`` field — ``waiting_on_you.build_card_rows`` for
ASK items and ``woy_tasks.build_card_rows`` for kind=woy SM tasks —
plus the server-side union emitted on the Waiting-on-you tier.

The React ``TodoCard`` component on the Overview reads these dicts
unchanged; the test suite locks the field shape so a future refactor
can't silently drop a field the frontend depends on (``id``,
``title``, ``detailsExcerpt``, ``kind``, ``chipSet``, ``slug``,
``when``, ``messages``).
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from alice_forge.task_store import TaskStore
from status_site.sources import waiting_on_you as _woy
from status_site.sources import woy_tasks as _wt


_NOW_DT = datetime(2026, 12, 4, 15, 0, tzinfo=timezone.utc)
_NOW_EPOCH = _NOW_DT.timestamp()


# ── waiting_on_you.build_card_rows ──────────────────────────────────


def test_ask_card_rows_carry_ask_kind_and_title_split():
    records = [
        {
            "id": "ask-1",
            "text": "Decide SM v2 cutover date\n\nKatie wants to know by Friday.",
            "created": "2026-12-04T14:50:00+00:00",
            "resolved": False,
        },
    ]
    cards = _woy.build_card_rows(records, now=_NOW_DT)
    assert len(cards) == 1
    c = cards[0]
    assert c["id"] == "ask-1"
    assert c["title"] == "Decide SM v2 cutover date"
    assert c["detailsExcerpt"] == "Katie wants to know by Friday."
    assert c["kind"] == "ask"
    assert c["status"] == "waiting_on_you"
    # ``when`` is a compact "Nm" / "Nh" / "Nd" age string.
    assert c["when"] == "10m"
    # messages intentionally empty on first render — thread loads on
    # SSE tick after click-expand.
    assert c["messages"] == []


def test_ask_card_rows_skip_resolved_and_empty():
    records = [
        {"id": "r1", "text": "", "created": "2026-12-04T14:00:00+00:00"},
        {"id": "r2", "text": "already done", "created": "2026-12-04T14:00:00+00:00", "resolved": True},
        {"id": "r3", "text": "live one", "created": "2026-12-04T14:00:00+00:00", "resolved": False},
    ]
    cards = _woy.build_card_rows(records, now=_NOW_DT)
    assert [c["id"] for c in cards] == ["r3"]


def test_ask_card_rows_empty_input():
    assert _woy.build_card_rows([]) == []


# ── woy_tasks.build_card_rows ───────────────────────────────────────


@pytest.fixture
def store(tmp_path) -> TaskStore:
    return TaskStore(tmp_path / "tasks")


def _seed_woy(store: TaskStore, **extra):
    kwargs = {
        "title": "Call Randy Sosa at NAM",
        "kind": "woy",
        "verb": "Call",
        "target": "Randy Sosa at NAM",
        "context": "Withdraw case 674699.",
    }
    kwargs.update(extra)
    return store.create(**kwargs)


def test_woy_card_rows_shape(store):
    _seed_woy(store)
    scan_rows = _wt.scan_woy_tasks(store.root, now=_NOW_EPOCH)
    cards = _wt.build_card_rows(scan_rows, now=_NOW_EPOCH)
    assert len(cards) == 1
    c = cards[0]
    assert c["id"] == "task-0001"
    assert c["title"] == "Call Randy Sosa at NAM"
    assert c["detailsExcerpt"] == "Withdraw case 674699."
    assert c["kind"] == "woy"
    assert c["chipSet"] == _wt.DEFAULT_CHIP_SET  # "todo" by default
    assert c["slug"]  # populated from "{verb} {target}"
    assert c["status"] == "waiting_on_you"
    assert c["messages"] == []


def test_woy_card_rows_honor_chip_set_approval(store):
    _seed_woy(store, chip_set="approval")
    scan_rows = _wt.scan_woy_tasks(store.root, now=_NOW_EPOCH)
    cards = _wt.build_card_rows(scan_rows, now=_NOW_EPOCH)
    assert cards[0]["chipSet"] == "approval"


def test_woy_card_rows_skip_titleless(store):
    # A row without a usable title (empty verb+target AND empty title)
    # shouldn't make it onto the card list — the frontend's TodoCard
    # expects a title to hang the header off.
    scan_rows = [
        {"task_id": "task-9999", "title": "", "context": "no title",
         "chip_set": "todo", "created_epoch": _NOW_EPOCH - 60},
    ]
    assert _wt.build_card_rows(scan_rows, now=_NOW_EPOCH) == []


def test_woy_card_rows_skip_blank_task_id(store):
    scan_rows = [
        {"task_id": "", "title": "Call someone", "context": "",
         "chip_set": "todo", "created_epoch": _NOW_EPOCH - 60},
    ]
    assert _wt.build_card_rows(scan_rows, now=_NOW_EPOCH) == []
