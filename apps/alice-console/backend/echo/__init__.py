"""Alice in an old smart speaker: an Echo that runs echo-dot-assist instead of Alexa.

The Echo keeps its microphones, its echo canceller and the wake word; its daemon
(hassmic) is a Wyoming satellite. That means the Echo listens on a port and Alice
connects to it, so this opens no port of its own, and nothing else is needed in between,
Home Assistant least of all:

    Echo ── Wyoming, TCP ── link.py ── visit.py ── the conversation of a phone call (calls/)
                               │           ├─ who.py: whose voice, and what it may do
                               │           ├─ alone with the quick model: guest.py
                            house.py       └─ the status site's chat: Alice's normal turn
                    which Echos, which of
                    them answers, the settings

From the wake word (or the button) to a few seconds of silence is one :class:`.visit.Visit`.
Somebody whose voice she knows gets a normal turn, marked as one that others can hear
(``voice_mode: room``). A voice she doesn't know gets a chat with a model that has no
tools and no notes, and nothing of it is written down.

Off unless the console is started with ``ALICE_CONSOLE_ECHO_CONFIG`` and that file says
``enabled: true``. Settings, set-up and what isn't safe: docs/components/echo_speakers.md.
"""
