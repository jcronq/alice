"""When quiet hours apply (pipeline/quiet_hours.py). Elsewhere the tests only say that they do."""

from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

import pytest

from alice_speaking.pipeline.quiet_hours import is_quiet_hours


def _quiet(start: str, end: str, now: str, tz: str = "America/New_York") -> bool:
    """At ``now`` on the clock over there; the daemon's own clock may run on UTC."""
    at = dt.datetime.fromisoformat(f"2026-01-15T{now}").replace(tzinfo=ZoneInfo(tz)).astimezone(dt.timezone.utc)
    return is_quiet_hours({"quiet_hours": {"start": start, "end": end, "timezone": tz}}, at)


@pytest.mark.parametrize("now, quiet", [
    ("21:59", False), ("22:00", True), ("23:30", True), ("00:00", True), ("06:59", True), ("07:00", False), ("12:00", False)])
def test_past_midnight(now, quiet):
    assert _quiet("22:00", "07:00", now) is quiet
    assert _quiet("22:00", "07:00", now, "Asia/Tokyo") is quiet


@pytest.mark.parametrize("now, quiet", [
    ("00:00", False), ("12:59", False), ("13:00", True), ("14:59", True), ("15:00", False), ("23:30", False)])
def test_within_a_day(now, quiet):
    assert _quiet("13:00", "15:00", now) is quiet


@pytest.mark.parametrize("cfg", [{}, {"quiet_hours": None}, {"quiet_hours": {"timezone": "Mars/Base"}},
                                 {"quiet_hours": {"start": "ten"}}])
def test_without_a_setting_that_makes_sense_there_are_none(cfg):
    assert is_quiet_hours(cfg, dt.datetime(2026, 1, 15, 5, 0, tzinfo=dt.timezone.utc)) is False
