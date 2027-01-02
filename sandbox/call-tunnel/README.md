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
noise suppression on generated speech; 20 ms of sound in
a packet instead of 60; no relay passwords in the log; and calls
always go through Signal's relays, because signal-cli starts connecting before
anybody has looked at who is calling, and a direct connection would show a
stranger our IP address. People for whom `policy.json` next to the audio sockets
says `direct` or `direct_first` are the exception (`src/path.rs`); for them nothing
is sent before the call has been accepted. (`SIGNAL_CALL_TUNNEL_DIRECT=1` allows
direct connections for everybody, for tests.) It also says which way a call goes,
and that the list of relays is empty, as the reason of a state `Path`: signal-cli
passes a state it doesn't know on to whoever follows the call.

In the same way it passes on, every ten seconds, how long the sound is under way:
`stats:rtt=91,buffer=63,jitter=8,lost=1.2` (`src/stats.rs`; ms, ms, ms, %). Of its own,
without any network, one such program and a phone's take 140 ms there and back (180 with
60 ms in a packet). Most of the rest on a real line is the `buffer` on both sides, which
WebRTC makes larger when a line stalls: 250 ms if nothing gets through for a quarter
of a second now and then.

`ringrtc.patch` is #5's hook for a sound source of one's own, rewritten for 2.76.

`pair_test.py <signal-call-tunnel> <empty directory>` lets two of them call each
other on this machine, without Signal, and checks that a tone gets through. It
needs numpy.

`path_test.py` does the same for every kind of caller, with a relay server of its
own, and checks which addresses leave and which way the sound goes.
