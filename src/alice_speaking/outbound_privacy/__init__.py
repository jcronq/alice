"""A second pair of eyes on what Alice sends to other people.

Alice has one session for everybody, so what she was told in private is in her
context when she writes in a group. Every message that others will read is looked
at here before it leaves :class:`~alice_speaking.pipeline.outbox.OutboxRouter`:
first by plain rules (:mod:`.rules`), then by a small model that knows nothing but
the message, its readers and what was said in that chat (:mod:`.judge`).
:mod:`.guard` decides what happens then, :mod:`.notices` tells the owner.

See ``docs/components/outbound_privacy.md``.
"""

from .guard import OutboundHeld, OutboundRefused, OutboundStopped, PrivacyGuard

__all__ = ["OutboundHeld", "OutboundRefused", "OutboundStopped", "PrivacyGuard"]
