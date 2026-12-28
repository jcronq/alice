"""A second Alice in the shadow: pi on the local model answers the owner's
messages too, and nobody hears it. For data on what pi needs to become as good a
harness as the one Speaking runs on.

After a turn Speaking had with the owner, the same message goes to pi, with
Speaking's session as it was just before. What pi says and wants to do is
written down next to what Speaking did; the next turn starts from Speaking's
session again.

==============  ==========================================================
``events``      which turns count
``history``     Speaking's session at a turn, as a pi session
``policy``      what becomes of a tool call: read, replayed, made up, refused
``confine``     the kernel's lock on top of that
``harness``     PiKernel with the policy in place of Alice's tools
``turn``        one shadow turn, in a process of its own
``condense``    the same when Speaking condenses her session
``starts``      a condensed session as the beginning of a turn
``summaries``   summaries in numbers
``runner``      follows the daemon, queue, when to stop
``compare``     the numbers
==============  ==========================================================

By hand: ``bin/alice-shadow``. The records are private; no command prints them.
"""
