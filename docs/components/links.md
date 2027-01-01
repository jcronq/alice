# Connections with another household's Alice

Code: `src/alice_speaking/links/`, `src/alice_speaking/transports/link.py`, the page in `apps/alice-console` (`backend/links_page.py`,
`frontend/links.js`) · Tests: `tests/test_links.py` (the line), `tests/test_links_daemon.py` (two whole daemons),
`tests/test_alice_console_links*.py` · For owners: [`docs/user/another-alice.md`](../user/another-alice.md)

Two Alices of different owners send each other messages, and nothing else. **Off by default**; the owner switches it on in the app. Not to be
confused with A2A peers (`a2a-peers.yaml`), which are agents of the same owner and trusted with more.

## The line

One TLS 1.3 connection with a certificate on both sides, pinned: only the partners' own certificates count, no authority, no names. Whoever
made the invitation listens; whoever entered the code dials and has no listener. One JSON record a line, listed at the top of `lines.py`; an unknown
one ends the line. There is no HTTP, no path, no file and no forwarding, so there is nothing else to reach.

- **Port:** `ALICE_LINK_PORT`, else the A2A port (7878) while A2A is off: the container publishes it anyway. Where A2A is on, set `ALICE_LINK_PORT` and
  publish it in `docker-compose.override.yml`. Something listens only while there is an open invitation or a partner who dials in.
- **Invitation:** `alice1-` and base64 of: 16 bytes of the SHA-256 of the inviter's certificate, 16 random bytes, port, host, check. Both sides make the same
  throwaway client certificate from the random bytes; the listener trusts it for 15 minutes or one use, whichever is first. In memory only.
- **Number:** scrypt over both certificates, 12 digits. Both owners have to confirm; until then every message is refused.
- **State:** `/state/link/link.json`, mode 600, in a folder the app's container doesn't have. Not in the mind, its git or its backup.

## What a partner's message can do

Its turn is always held, whatever `speaking.other_people.lock` says (`OtherPerson.partner`), to the short list in `links/rules.py`: `send_message` to
themselves or to the owner, without files. Being in `private_principals` changes nothing. An owner whom Signal doesn't reach gets it in the app's chat.

- 12,000 characters a message, 30 an hour, 8 waiting. After 6 answers to answers she stops.
- What goes out is read by the privacy check first (`speaking.privacy_check.partners`, `on` unless set otherwise).
- `ALICE_A2A_CONTENT_FILTER_MODEL`, if set, reads what comes in.
- A turn that a restart cuts off isn't brought back: it would come as a note, in whose turn nothing is refused. The partner gets no answer.
- Hermes has no tool gate, so there it can't be switched on.

## What it doesn't cover

- One session for everybody: what the owner said is in her context while she answers a partner. The prompt and the privacy check stand before it.
- `links/rules.py` keeps her tools off the switch and the key, but whoever can run commands as Alice can find another way.
- A copy of the whole disk that runs beside the original is the same Alice twice; the two push each other off the line.
- Two homes without a port that can be reached from outside can't connect.
