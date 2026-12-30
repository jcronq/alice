"""pytest plugin of bin/test: a test that took very long last time begins first.

One of two minutes that begins last keeps everybody waiting for two minutes. Each of
pytest-xdist's processes gets an equal piece of the list to begin with (worksteal);
the long ones are put where the pieces begin.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

LONG_S = 25.0
KNOWN = Path(os.environ["ALICE_TEST_KNOWN"])    # {test: seconds} of earlier runs; nobody changes it during a run
TOOK = Path(os.environ["ALICE_TEST_TOOK"])      # this run's
PROCESSES = int(os.environ.get("PYTEST_XDIST_WORKER_COUNT", "1"))
_took: dict[str, float] = {}


def order(names: list[str], known: dict[str, float], processes: int) -> list[int]:
    """The places of ``names`` in the order to run them."""
    long = sorted((i for i, n in enumerate(names) if n in known), key=lambda i: -known[names[i]])[:processes]
    rest = [i for i in range(len(names)) if i not in set(long)]
    out, left = [], len(names)
    for p in range(processes):              # as WorkStealingScheduling.check_schedule cuts it
        size = left // (processes - p)
        for _ in range(size):
            out.append(long.pop(0) if long and len(out) == len(names) - left else rest.pop(0) if rest else long.pop(0))
        left -= size
    return out


def pytest_collection_modifyitems(items):
    known = json.loads(KNOWN.read_text())
    items[:] = [items[i] for i in order([x.nodeid for x in items], known, PROCESSES)]


def pytest_runtest_logreport(report):
    if report.when == "call" and report.duration >= LONG_S:
        _took[report.nodeid] = round(report.duration, 1)


def pytest_sessionfinish(session):
    if not hasattr(session.config, "workerinput"):          # not one of its processes
        TOOK.write_text(json.dumps(_took))
