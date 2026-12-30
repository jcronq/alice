"""Audio files in a conversation: sounds, recordings, music, books.

One player for every line (a page, an app, a Signal call), because it belongs to the
conversation (:class:`..calls.session.Call`) and not to a device:

* :mod:`.library`: which files there are. Nothing else can be played;
* :mod:`.tape`: a file as sound, from any place in it;
* :mod:`.places`: how far somebody has come, and what was read out up to there;
* :mod:`.words`: "go on", "pause", "go back a minute";
* :mod:`.player`: what holds it together.

Off by default: ``speaking.calls.audio`` in Alice's settings. See docs/components/conversation_audio.md.
"""
