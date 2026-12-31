"""The label on a finished worker's marker says what is known about it."""
import pytest

from alice_speaking.worker_markers import outcome_from_report


@pytest.mark.parametrize(
    "report, is_error, label",
    [
        ({"commit_sha": "abc1234"}, False, "committed"),
        ({"commit_sha": "abc1234", "pr_url": "https://example.com/pull/1"}, False, "pr_opened"),
        ({"commit_sha": "abc1234", "kind": "research"}, False, "research"),
        ({"commit_sha": "  "}, False, "no_change"),
        ({}, False, "no_change"),
        (None, False, "report_missing"),
        (None, True, "error"),
        ({"commit_sha": "abc1234"}, True, "error"),
    ],
)
def test_outcome_label(report, is_error, label):
    assert outcome_from_report(report, is_error=is_error) == label
