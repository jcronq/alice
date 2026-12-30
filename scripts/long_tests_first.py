"""pytest plugin of bin/test: the tests that took long last time begin first.

One of two minutes that begins last keeps everybody waiting for two minutes. The
long ones take turns with others, since a process is always given two tests.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

LONG_S = 3.0
KNOWN = Path(os.environ["ALICE_TEST_KNOWN"])    # {test: seconds} of earlier runs; nobody changes it during a run
TOOK = Path(os.environ["ALICE_TEST_TOOK"])      # this run's
_took: dict[str, float] = {}


def order(names: list[str], known: dict[str, float]) -> list[int]:
    """The places of ``names`` in the order to run them."""
    long = sorted((i for i, n in enumerate(names) if n in known), key=lambda i: -known[names[i]])
    first = set(long)
    rest = [i for i in range(len(names)) if i not in first]
    out = []
    for n, i in enumerate(long):
        out += [i, *rest[n:n + 1]]
    return out + rest[len(long):]


def pytest_collection_modifyitems(items):
    known = json.loads(KNOWN.read_text())
    items[:] = [items[i] for i in order([x.nodeid for x in items], known)]


def pytest_runtest_logreport(report):
    if report.when == "call" and report.duration >= LONG_S:
        _took[report.nodeid] = round(report.duration, 1)


def pytest_sessionfinish(session):
    if not hasattr(session.config, "workerinput"):          # not one of its processes
        TOOK.write_text(json.dumps(_took))
