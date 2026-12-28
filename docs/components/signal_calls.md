# Signal voice calls

Call Alice on Signal and talk with her, or have her call you. Off by default.

A call is the web console's conversation mode with a phone instead of a browser:
the same speech recognition, the same turn taking (`turn-machine.js`, run in
Node), the same voice, and her answer comes from a normal turn. What is said
appears in the caller's own chat in the console, like any voice message there.

```
caller ─ Signal ─ signal-cli ──(call events)──────┐
                      │ starts, one per call      │  apps/alice-console/backend/calls
              signal-call-tunnel ──(sound)──────── bridge ─ session ─ status-site chat ─ Alice
                                                   │
             Alice's daemon ─(who may call, "call Sam")
```

The parts meet in one directory, `~/.local/state/alice/calls` on the host and
`/state/calls` in the container: `signal-cli.sock`, a `call-<id>.sock` for each
call's sound, `policy.json` (written by the daemon) and `bridge.sock` (where the
daemon asks for a call). Only the owner of the files can open them.

## Who may call

Only people listed in `speaking.calls.allow`, by their id in
`config/principals.yaml`. A caller is recognised by the number or account id
Signal reports, compared with the address book; nothing they say or call
themselves counts. Anyone else is turned away with "busy" and one line in the
console's log. So is a second caller while she is on the phone. If somebody
hides their number, put their Signal account id in the address book too.

## When she calls

`call_person` rings once per request, for up to a minute. She is told to use it
only when somebody on the list asked for a call or in an emergency. The code
refuses it in group chats, for people who aren't on the list, during quiet hours
(23:00 to 08:00 Eastern unless `quiet_hours` says otherwise; `urgent` overrides
that) and, within ten minutes of an unanswered call, for any call she starts by
herself. If nobody answers she is told, and can write instead.

## Privacy

- Nothing is recorded. The sound is never written to disk: the recogniser gets
  each sentence through a file in memory, deleted straight after. Calls are kept
  out of the console's clip log and don't train voice recognition.
- A phone can be on speaker and nobody checks whose voice it is. So during a call
  she behaves as in a shared voice session: no private notes, no note search, the
  public soul page, and no "yes" from a garbled sentence for anything important.
- Calls always go through Signal's relay servers, so callers don't learn the
  house's IP address. It adds a little delay.

## Switching it on

You need Signal, the status page and the web console with voice (see
[optional features](../user/optional-features.md)), Node on the console's host,
and Docker with about 6 GB of memory free for a few minutes.

1. Build the program that carries the sound: `bin/alice-call-tunnel`
2. In `~/.config/alice/alice.env`: `SIGNAL_CALLS=1`
3. In `config/alice.config.json` in her mind, under `speaking`:
   `"calls": {"enabled": true, "allow": ["<id>", "<id>"]}`
4. Recreate her container, and only hers, from the directory of the code:

   ```bash
   ALICE_ROOT=$PWD bash -c '. bin/_alice-env.sh; cd sandbox; docker compose up -d --no-build --no-deps alice'
   ```

   A plain restart is not enough: signal-cli needs another start option. She first
   finishes what she is doing.
5. Restart the status page and the console, if they are older than this feature.

The console's log then says `calls: on, for …` and `calls: listening for calls`.

To switch it off, set `enabled` to `false`. It counts from her next turn; a call
that is going on is ended. To remove it, also take out `SIGNAL_CALLS`, repeat
step 4, and run `bin/alice-call-tunnel --remove`.

## Things to know

- She waits 2.5 seconds after your last word before she takes her turn, as in the
  console. Then come her thinking and about a second to start speaking.
- She does one thing at a time. If she is busy with something long when you
  speak, you hear "One moment" once, and then have to wait.
- signal-cli calls its call support experimental. It needs 0.14.5 or newer. If
  Alice is a *linked* device rather than having her own number, use 0.14.9 or
  newer: older ones give the wrong device number and the call fails.
- Signal changes its calling now and then. The program from step 1 is pinned to a
  version; if calls stop connecting after an app update, that is the first suspect.
- If the console crashes during a call, the line stays silent until it is back up;
  it then ends the call.

## Licence

signal-call-tunnel and Signal's RingRTC, which it is built from, are
**AGPL-3.0-only**. Alice is MIT. So Alice neither contains nor ships them: the
repository has a build recipe and two patches (`sandbox/call-tunnel/`, themselves
AGPL), and each owner builds the program on their own machine. It runs as a
separate process that signal-cli starts and that talks over sockets, so Alice's
own code stays MIT. Don't put the finished program in an image or a download
without offering its complete source too. If other people use your copy and you
have changed it further, they are entitled to your changes.

## Tests

`tests/test_alice_console_calls.py` (whole calls against stand-ins for Signal, in
real time), `tests/test_signal_calls.py` (the daemon's rules, starting
signal-cli) and `sandbox/call-tunnel/pair_test.py` (two real tunnels calling each
other on one machine).
