"""Who asks, and what they may do: :mod:`core.people`, the one record of everybody.

Until that is there and switched on, a stand-in answers. It knows only the owner, by the address book, and only when
they wrote on Signal or in the signed-in console. Everybody and everything else gets a no.
"""

from __future__ import annotations

import logging
import pathlib
from dataclasses import dataclass
from typing import Any, Iterable, Optional

from core.config import personae
from core.note_fields import checked_ring, rings

log = logging.getLogger(__name__)

STRANGER, NOT_GIVEN, NEEDS_A_YES = "stranger", "not given", "needs a yes"
#: Where it is sure who somebody is.
_SURE = ("signal", "console")

#: Why somebody gets a no, for the one who has to tell them.
WHY = {
    STRANGER: "it isn't known who is asking",
    "blocked": "they don't have access any more",
    NOT_GIVEN: "they haven't been given that",
    NEEDS_A_YES: "for this it has to be certain that it is them: they should ask on Signal or in the app",
}


def home_admins() -> str:
    """The ring of whoever runs the house. It is getting this name; until then it is ``parents``."""
    return checked_ring("home admins") or checked_ring("parents") or rings()[0].name


@dataclass(frozen=True)
class StandInWho:
    id: str
    way: str
    is_owner: bool


class StandIn:
    def __init__(self, mind: pathlib.Path) -> None:
        self._mind = mind

    def _owner(self) -> Optional[str]:
        from alice_speaking.domain import principals
        from alice_speaking.signal_group import owner_principal_id

        try:
            book = principals.load(yaml_path=self._mind / "config" / "principals.yaml")
            return owner_principal_id(book, personae.load(self._mind).user.name)
        except Exception:  # noqa: BLE001 — then nobody is the owner
            log.exception("subject agents: can't tell who the owner is")
            return None

    def again(self, person_id: str, way: str, agent: str = "") -> StandInWho:
        return StandInWho(person_id, way, bool(person_id) and not agent and person_id == self._owner())

    def why_not(self, who: Any, permission: str, within: Optional[Iterable[str]] = None) -> str:
        if not who.is_owner:
            return STRANGER if not who.id else NOT_GIVEN
        if within is not None and permission not in within:
            return NOT_GIVEN
        return "" if who.way in _SURE else NEEDS_A_YES


class Records:
    """The record if it counts, else the stand-in. Asked anew each time: it can be switched meanwhile."""

    def __init__(self, mind: pathlib.Path) -> None:
        self._stand_in = StandIn(mind)
        self._real: Any = None
        try:
            from core import people  # not merged yet
        except ImportError:
            return
        self._real = people.at(mind)

    def _now(self) -> Any:
        return self._real if self._real is not None and self._real.mode == "on" else self._stand_in

    def again(self, person_id: str, way: str) -> Any:
        return self._now().again(person_id, way)

    def refusal(self, person_id: str, way: str, permission: str, within: Iterable[str]) -> str:
        """"" if this person may, else why not in plain words."""
        now = self._now()
        why = now.why_not(now.again(person_id, way), permission, within)
        return WHY.get(why, why)

    def ring(self, person_id: str, way: str) -> str:
        """The person's ring, "" if there is none to be had."""
        who = self._now().again(person_id, way)
        return checked_ring(getattr(who, "ring", "")) or (home_admins() if who.is_owner else "")

    def is_owner(self, person_id: str, way: str) -> bool:
        return bool(self._now().again(person_id, way).is_owner)
