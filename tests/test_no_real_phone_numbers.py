"""The public tree carries only fictional phone numbers."""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "check_phone_numbers", ROOT / "scripts" / "check_phone_numbers.py"
)
check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check)

# Assembled at runtime so this file doesn't trip the check itself.
A, X, L = "212", "867", "5309"


def test_tracked_files_have_no_real_phone_numbers(capsys):
    try:
        subprocess.run(["git", "-C", str(ROOT), "rev-parse"], check=True, capture_output=True)
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("not a git checkout")
    code = check.main([])
    assert code == 0, capsys.readouterr().err


@pytest.mark.parametrize(
    "text",
    [
        f"+1{A}{X}{L}", f"1{A}{X}{L}", f"{A}{X}{L}", f"{A}-{X}-{L}",
        f"({A}) {X}-{L}", f"{A}.{X}.{L}", f"+1 {A} {X} {L}", "+4420" + "79460000",
        f"{A}-555-1234",
    ],
)
def test_flags_real_looking_numbers_without_echoing_them(text):
    hits = check.find_numbers(f'x = "{text}"')
    assert len(hits) == 1
    assert L not in hits[0][1] and X not in hits[0][1]


@pytest.mark.parametrize(
    "text",
    [
        "+15555550100", "555-555-0199", "(555) 555-0142", "212-555-0123",
        "+19999999999", "1797310357937", "800-799-7233", "2147483647", "10.20.30.177:8080",
    ],
)
def test_allows_fictional_numbers_and_other_digits(text):
    assert check.find_numbers(text) == []
