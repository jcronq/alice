"""Signal voice calls: talk to Alice on the phone.

The console already holds a conversation by voice in the browser. A call is the
same conversation with a different microphone:

    caller ── Signal ── signal-call-tunnel ── Unix socket ── audio.py
                 │                                               │
             signal-cli ── call events ── signal_cli.py     session.py ── turns.py (the browser's turn machine)
                                              │                  ├─ voice.py / stream_stt.py: speech to text
                                          bridge.py              ├─ status site chat: Alice's normal turn
                                    who may call, one at         └─ speakable.py / voice.py: her voice
                                    a time, cleaning up

Everything they share with the ``alice`` container is one directory
(``ALICE_CONSOLE_CALLS_DIR``): signal-cli's socket, each call's audio socket,
``policy.json`` (written by Alice's daemon: who may call) and ``bridge.sock``
(where the daemon asks for a call). Off unless that policy says otherwise.

Nothing is recorded: the audio is never kept, and what was said ends up in the
person's console chat like any other voice message. Set-up, limits and licence:
docs/components/signal_calls.md.
"""
