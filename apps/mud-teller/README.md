# mud-teller

Writes one sentence of story for a blow in Modern MUD (`docs/FIGHT_STORY.md` there) with Claude Haiku (`claude-haiku-5-5`), on the
Claude subscription. The game can be reached from the internet, so it has no login for a model. It has a key to this service, and
this service can do one thing only.

| | |
|---|---|
| Runs on | aimax1, `systemctl --user status mud-teller` (port 8796), `mud-teller-voice` (8797, the narrator for these lines) |
| Code | `~/apps/mud-teller`, copied by `scripts/deploy.sh` |
| Settings | `~/.config/mud-teller/teller.env` (0600), below |
| State | `~/.local/state/mud-teller/today.json`: today's counters |

**Endpoints.** `POST /line` takes the facts of a blow (`Moment` in `main.py`; anything else is refused with 422) and answers
`{"line", "ms", "tokens_in", "tokens_out", "angle"}`. `POST /ready` (a fight may be near) opens the connection to the API if it has not been used
for a minute: a plain look at its address, without the login, no call to the model and nothing counted. `GET /status`: limits, today's counters, whether there is a login, and how much of the
allowance is used (as Anthropic said with the last answer). All three want the
header `X-Teller-Key` and an address in `MUD_TELLER_ALLOW`. `GET /healthz` is open and says nothing.

**The login** is read from its file for each call: `CLAUDE_CODE_OAUTH_TOKEN` in `~/.config/alice/alice.env`, then
`~/.claude/.credentials.json` if it is still valid. It is never copied, logged or returned. The subscription only takes a
direct call that begins with Claude Code's own first line, as the console's read-aloud does (PR #1022). That is not a published
interface: if it stops working the game goes on with its written lines, and an API key would be the way out.

**Limits.** Over one it answers 429, on any trouble 503. The game then uses a written line and the player notices nothing. After a
429 from Anthropic it stops asking for as long as the answer says (a minute if it doesn't).

| Setting | | |
|---|---|---|
| `MUD_TELLER_KEY` | the game's secret | required: without it everybody is refused |
| `MUD_TELLER_ALLOW` | addresses that may ask | `127.0.0.1` |
| `MUD_TELLER_HOST` | address to listen on (used by the units) | |
| `MUD_TELLER_PER_FIGHT` | calls for one fight | 40 |
| `MUD_TELLER_PER_DAY` | calls in a day, all players together; 0 turns it off | 600 |
| `MUD_TELLER_TIMEOUT_S` | then the call is given up | 4 |

**The line.** `SYSTEM` is the prompt. For each blow the code picks what it is built around (`ANGLES`), how the force of it shows (`HARD`) and which words
are used up (`used_up`), and sends only the facts that this needs. For that it keeps the angles and measures of the last 500 fights in memory.
A game older than this service is understood: it sends no `last` (is the fight over with this blow?) and no `sound`.

**Going back.** `scripts/deploy.sh` keeps the version it replaces as `main.py.before`. Nobody should be in a fight: `today.calls` in `/status` stands still. Don't go back
alone while the game sends the newer facts.

No facts and no lines are kept here. The game has a private log of them. Tests: `pytest -q tests/test_mud_teller.py` (a stand-in for
the model, no call leaves the machine).
