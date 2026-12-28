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
``shell``       a shell that can look and nothing else
``shell_box``   where its commands run, a program of its own
``seccomp``     the system calls they have
``withheld``    what may never be opened
``loops``       ends a turn that goes round in circles
``confine``     the kernel's lock on top of that
``harness``     PiKernel with the policy in place of Alice's tools
``turn``        one shadow turn, in a process of its own
``condense``    the same when Speaking condenses her session
``starts``      a condensed session as the beginning of a turn
``summaries``   summaries in numbers
``runner``      follows the daemon, queue, when to stop
``compare``     the numbers
``claude``      the third arm: Claude Code as Speaking runs it, with pi's model
``gateway``     the model for it, by the way pi has
``batch``       that arm for all turns pi has had
``arms``        the three answers in numbers, and side by side
==============  ==========================================================

By hand: ``bin/alice-shadow``. The records are private; no command prints them.
"""
