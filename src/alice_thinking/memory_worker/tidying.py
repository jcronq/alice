"""``memory_worker.tidying`` in ``alice.config.json``: how much the memory worker does besides filing.

* ``light``, if nothing is said: what keeping and finding notes needs. File, put old dailies away,
  split long notes, link loose ones. No model.
* ``full``: also merge notes with nearly the same title, and ask the local model what two distant notes
  have in common. Installs from before 0.43.1 have this written down (migration 0003), because that is what they did.
"""

from __future__ import annotations

from typing import Any


def is_full(memory_worker: Any) -> bool:
    return isinstance(memory_worker, dict) and memory_worker.get("tidying") == "full"
