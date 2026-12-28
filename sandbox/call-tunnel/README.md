# signal-call-tunnel, as Alice uses it

`tunnel.patch` applies to
[visigoth/signal-call-tunnel](https://github.com/visigoth/signal-call-tunnel) at
the commit named in the `Dockerfile`, `ringrtc.patch` to Signal's
[RingRTC](https://github.com/signalapp/ringrtc) v2.76.0. **Everything in this
directory is AGPL-3.0-only**, like the two projects it changes; the rest of the
repository is MIT.

Upstream has been still since March 2026, with the fixes we need waiting as pull
requests. `tunnel.patch` brings together:

| What | From |
|---|---|
| RingRTC 2.76.0; the one upstream uses fails with current Signal apps | josephfung, [#9](https://github.com/visigoth/signal-call-tunnel/pull/9) |
| The caller's device number is passed on with its network addresses | AsamK, [#2](https://github.com/visigoth/signal-call-tunnel/pull/2); robertnisipeanu, [#6](https://github.com/visigoth/signal-call-tunnel/pull/6) |
| A clean end on SIGTERM | neagix, [#3](https://github.com/visigoth/signal-call-tunnel/pull/3) |
| Sound over a Unix socket instead of PulseAudio devices | michaelburch, [#5](https://github.com/visigoth/signal-call-tunnel/pull/5) |

and our own changes: only the socket, no sound devices at all; a socket that
only its owner can open; up to 500 ms of speech buffered; no echo cancelling or
noise suppression on generated speech; no relay passwords in the log; and calls
always go through Signal's relays, because signal-cli starts connecting before
anybody has looked at who is calling, and a direct connection would show a
stranger our IP address. (`SIGNAL_CALL_TUNNEL_DIRECT=1` allows direct
connections, for tests.)

`ringrtc.patch` is #5's hook for a sound source of one's own, rewritten for 2.76.

`pair_test.py <signal-call-tunnel> <empty directory>` lets two of them call each
other on this machine, without Signal, and checks that a tone gets through. It
needs numpy.
