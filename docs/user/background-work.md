# Work in the background

What takes longer, Alice hands to a worker and goes on talking with you. You
can say how thorough it should be. There are four levels:

| Level | What you get | Tests | Looked over | Where it lands |
|---|---|---|---|---|
| **Spike** | an answer: does the idea work? | one quick check | no | a branch of its own |
| **Prototype** | a draft you can use | the main path | once, for blocking problems | a branch or a draft pull request |
| **Solid** | finished work, ready to merge | written first, one full run | once, by a fresh agent | a pull request |
| **Autonomous** | built from start to end without further questions | full run and real use | several times | merged, where that is allowed |

Just say it: "build that as a Prototype". On the status page you can pick the
level on an item; it goes along with your next message about that item.

- If nobody names a level, building is done as a Prototype. Looking something
  up needs none.
- A worker never raises its level by itself. If the task turns out larger, it
  says so and recommends one.
- At every level: it works in a copy, not on what is running; nothing is
  deleted, published or sent without a yes; and the report says what was
  checked and what wasn't.

For the worker, the level is a line in its brief: `Effort: Solid`.

The dispatcher for GitHub issues has older words for the same levels: `low`,
`medium`, `high` and `max`. Both kinds work there, as a label (`effort:high`)
or in a comment by somebody it trusts (`[SM] effort=high`). Without one it is
`medium`. This lane merges by itself, so there `medium` is work ready to merge,
built to spec and tested, and not a draft.

The exact rules are in [`src/core/effort.py`](../../src/core/effort.py).
