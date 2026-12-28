"""Go on in one harness with a session of another (``bin/session-import``).

Makes a new session there and prints its id and what was left out, never any of
the conversation. The given session is not changed.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import sys
from typing import Optional

from . import WRITERS, ImportResult, SessionImportError, import_path, import_session


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="session-import", description=__doc__)
    parser.add_argument("to", choices=sorted(WRITERS), help="the harness to go on in")
    parser.add_argument(
        "session",
        help="a session id, or the path of a session file (for a Hermes database: <path>#<id>)",
    )
    parser.add_argument(
        "--cwd",
        help="the directory the session belongs to; an id is only looked up there "
        "(default: the current one, or for a file the one it records)",
    )
    parser.add_argument(
        "--model", default="", help="for pi, provider/model: decides how much history fits"
    )
    args = parser.parse_args(argv)
    path, _, session_id = args.session.partition("#")
    result: Optional[ImportResult]
    try:
        if os.path.isfile(path):
            result = import_path(path, to=args.to, session_id=session_id, cwd=args.cwd, model=args.model)
        else:
            result = import_session(args.session, to=args.to, cwd=args.cwd, model=args.model)
    except SessionImportError as exc:
        print(f"[session-import] {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 — its text could quote the session
        print(f"[session-import] failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    if result is None:
        print("[session-import] no harness has this session for this directory (see --cwd)", file=sys.stderr)
        return 1
    print(json.dumps(dataclasses.asdict(result), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
