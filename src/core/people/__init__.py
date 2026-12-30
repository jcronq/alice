"""One record for each person: their ways in, their ring, their roles, and who the owner is.

``<mind>/config/people/people.yaml`` holds it, with one setting: ``mode: off``, ``compare`` or ``on``. No file is
``off``. See ``docs/components/people.md``.

The console loads this folder by its path (``apps/alice-console/backend/people.py``), so nothing here may import
from the rest of the repo, and it has to run on Python 3.10.
"""

from .live import BLOCKED, NEEDS_A_YES, NOT_GIVEN, STRANGER, People, Who, at, file_in, is_home_admin
from .record import COMPARE, LIKELY, OFF, ON, SURE, WAYS, Broken

__all__ = ["BLOCKED", "Broken", "COMPARE", "LIKELY", "NEEDS_A_YES", "NOT_GIVEN", "OFF", "ON", "People", "STRANGER", "SURE",
           "WAYS", "Who", "at", "file_in", "is_home_admin"]
