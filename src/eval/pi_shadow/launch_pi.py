"""Started in place of ``pi`` (``ALICE_PI_BIN``): confines itself, then becomes pi.

``SHADOW_PI_LIMITS`` names a JSON file with ``command`` and the lists for
:func:`confine.confine`. The bridge's port is only known per run, so it comes
from the bridge's own variable. Any error ends in "not started".
:mod:`.claude` starts Claude Code with it as well.
"""

import json
import os
import pathlib
import sys
import urllib.parse

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from confine import confine  # noqa: E402


def main() -> None:
    limits = json.loads(pathlib.Path(os.environ.pop("SHADOW_PI_LIMITS")).read_text())
    bridge = urllib.parse.urlsplit(os.environ["ALICE_TOOL_BRIDGE_URL"]).port
    confine(
        write=limits["write"],
        read=limits["read"],
        execute=limits["execute"],
        ports=[*limits["ports"], bridge],
    )
    command = limits["command"]
    os.execv(command[0], [*command, *sys.argv[1:]])


if __name__ == "__main__":
    main()
