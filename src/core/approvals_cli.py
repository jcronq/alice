"""``alice-approval``: ask the owner for a yes from a job or a script (docs/components/approvals.md).

  alice-approval ask "Order the filter?" --does "I order one filter for 12 dollars." [--text WORDS] [--file PATH]…
                     [--why LINE] [--for PERSON] [--minutes 240] [--urgent] [--buttons]
  alice-approval state ID        open, approved, declined, expired, withdrawn or used
  alice-approval withdraw ID     no longer needed
  alice-approval list            what is open

The title and --does are what he reads: one plain sentence each, and --does says everything that happens after a yes. The answer
comes to Alice by itself. --buttons: he may say yes on the notification, without having opened it; only without anything private.
"""

from __future__ import annotations

import argparse
import sys
from typing import Optional

from core import approvals


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="alice-approval", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="what", required=True)
    ask = sub.add_parser("ask")
    ask.add_argument("title")
    ask.add_argument("--does", required=True)
    ask.add_argument("--text", default="")
    ask.add_argument("--file", action="append", default=[])
    ask.add_argument("--why", default="")
    ask.add_argument("--for", dest="for_", default="")
    ask.add_argument("--minutes", type=float, default=240)
    ask.add_argument("--urgent", action="store_true")
    ask.add_argument("--buttons", action="store_true")
    for name in ("state", "withdraw"):
        sub.add_parser(name).add_argument("id")
    sub.add_parser("list")
    a = ap.parse_args(argv)
    box = approvals.at()
    try:
        if a.what == "ask":
            r = box.ask(kind="ask", title=a.title, does=a.does, text=a.text, files=a.file, why=a.why, for_=a.for_, minutes=a.minutes,
                        urgent=a.urgent, look_first=not a.buttons)
            print(f"{r.id}  asked. The answer comes by itself; no answer is a no.")
        elif a.what == "list":
            for r in box.open_ones():
                print(f"{r.id}  {r.title}")
        elif not (state := box.state(a.id)):
            raise approvals.Bad("there is no such request")
        elif a.what == "state":
            print(state)
        else:
            box.withdraw(a.id)
            print("withdrawn")
    except (approvals.Bad, OSError) as exc:
        print(f"alice-approval: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
