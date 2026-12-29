"""Talking with Alice from the console: the page, an app, anything with a microphone.

The conversation itself is the one of a Signal call (:mod:`..calls`), with everything that
belongs to it. Here is only what differs: the sound comes over a web socket (:mod:`.sound`,
:mod:`.door`), nobody rings or picks up, and a line that drops may come back (:mod:`.talk`).

Off by default. For whom: ``"conversation": {"for": ["<console person>"]}`` in ``voice.json``.
What a client has to do: docs/components/conversation.md.
"""
