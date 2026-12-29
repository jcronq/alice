"""A text conversation for local apps, as quick as a phone call.

A program on this machine, run by the same user, opens a unix socket and holds a live
conversation in writing between one person and Alice. A quick model answers within about a
second; the normal session in Alice's daemon stands behind it, knows everything, and adds
or corrects. It is the two of a phone call (:mod:`..calls.pair`) without the sound:

    app ── door.py ── talk.py ── link.py ── Alice's daemon (alice_speaking/text_talk.py)
         text.sock      │        talk.sock
                   the quick model (prompt.py)

Whoever opens the socket vouches that it is that person, alone. So it is private like their
own direct chat, always, and what was said is written down nowhere here: not in a log, not
in the console's chat, not on the status page. It is in memory until the conversation is over.

Off unless Alice's settings name a socket and somebody who may (``speaking.text_talk``).
The protocol and the settings: docs/components/text_talk.md.
"""
