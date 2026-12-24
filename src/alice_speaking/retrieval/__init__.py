"""Vault retrieval helpers for Speaking Alice.

- :mod:`.cue_query` decides what a turn looks up, and whether it may.
- :mod:`.cue_runner` searches ``cortex-index.db`` and builds the small
  reference packet that goes in front of the prompt. Any failure gives an
  empty packet; it must never break a turn.
- :mod:`.excerpt` picks the passage shown for each note.
"""

from .cue_query import CueQuery
from .cue_runner import CueContext, build_cue_context, build_cue_packet


__all__ = ["CueContext", "CueQuery", "build_cue_context", "build_cue_packet"]
