"""The one record for each person (``src/core/people``) beside this console's own list of accounts.

``principals.yaml`` still says which accounts there are and where their keys lie. While the people file is ``on``,
the record says who of them may come in, and who the owner is; on ``compare`` differences are only logged.

Loaded by its path, like ``core/secret_net.py``: the rest of ``src`` isn't on this program's path.
"""
from __future__ import annotations

import importlib.util
import logging
import sys
from dataclasses import replace
from pathlib import Path
from types import ModuleType
from typing import Any

from .principals import OUT

log = logging.getLogger("alice-console.people")

FOLDER = Path(__file__).resolve().parents[3] / "src/core/people"
_NAME = "alice_console_people"


def core() -> ModuleType | None:
    """``core.people``, or ``None`` on a host that hasn't got it: everything then goes by the console's own list."""
    if _NAME in sys.modules:
        return sys.modules[_NAME]
    if not (FOLDER / "__init__.py").is_file():
        return None
    spec = importlib.util.spec_from_file_location(_NAME, FOLDER / "__init__.py", submodule_search_locations=[str(FOLDER)])
    mod = importlib.util.module_from_spec(spec)
    sys.modules[_NAME] = mod
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        del sys.modules[_NAME]
        raise
    return mod


def accounts(ps: dict[str, Any], mind: Path) -> dict[str, Any]:
    """The accounts with the role that counts now. Somebody who was removed is :data:`OUT` with the next request."""
    c = core()
    if c is None or (people := c.at(mind)).mode == c.OFF:
        return ps

    def by_record(p: Any) -> str:
        who = people.person_of("console", p.id)
        return OUT if not who.known or who.blocked or who.as_agent else "owner" if who.is_owner else "household"

    # As with a broken principals.yaml: with a broken record only the first account gets in, to mend it.
    roles = {p.id: people.settle(f"the account {p.id}", p.role, lambda p=p: by_record(p), "owner" if p.primary else OUT)
             for p in ps.values()}
    return {k: p if roles[p.id] == p.role else replace(p, role=roles[p.id]) for k, p in ps.items()}
