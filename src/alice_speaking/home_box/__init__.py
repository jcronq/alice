"""Turns of a home admin who isn't the owner: with a shell, in a closed room. ``speaking.home_admin_box``: off, compare, on.

:mod:`.whose` whose turn it is · :mod:`.box` the two boxes · :mod:`.box_shell` the shell that locks itself in · :mod:`.files` the file tools ·
:mod:`.rights` a permission for each tool · :mod:`.hatch`, :mod:`.steps` what reaches further · :mod:`.notes` the notes they may see ·
:mod:`.web` the way to the web · :mod:`.later` reminders and what a restart cut off · :mod:`.harness` Claude Code and Pi · :mod:`.gate` all of it for the
daemon. See ``docs/components/home_admin_box.md``.
"""

from .gate import HomeBox, TheirTurnEvent, TheirTurns, said
from .whose import (COMPARE, FREE, NOBODY_KNOWN, OFF, ON, WORDS_ONLY, Whose, for_chat, for_event, for_flush, for_job, for_message, for_person, for_surface, kwargs, mode_of,
                    to_json, together)

__all__ = ["COMPARE", "FREE", "HomeBox", "NOBODY_KNOWN", "OFF", "ON", "TheirTurnEvent", "TheirTurns", "WORDS_ONLY", "Whose", "for_chat", "for_event", "for_flush",
           "for_job", "for_message", "for_person", "for_surface", "kwargs", "mode_of", "said", "to_json", "together"]
