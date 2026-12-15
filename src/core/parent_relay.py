"""Sub-Alice-side client for the parent-relay endpoint.

A sandboxed Alice (experimental on Bazzite, grand-alice on the Pi,
anything without Signal / A2A reach) still needs a "write-up to
parent" channel — otherwise an escalation surfaces nowhere Jason can
see it. This module is that channel.

Usage from Python::

    from core.parent_relay import send

    send(
        kind="observation",
        title="Qwen local backend returned 503 for 30 min",
        body="See speaking.log — I retried 8 times. Worth a glance.",
    )

CLI::

    python -m core.parent_relay --kind message \\
        --title "sub-Alice relay smoke test" \\
        --body "hello from experimental"

Config (env):

- ``ALICE_PARENT_RELAY_URL`` — full URL to the parent's endpoint
  (``http://10.20.30.177:7777/api/sub-agent/relay`` in the default
  home-LAN topology). Unset ⇒ no-op (the sub-Alice is either not
  configured or deliberately offline from the parent).
- ``ALICE_PARENT_RELAY_TOKEN`` — the bearer token the parent's
  ``sub_agents.yaml`` resolves for this instance. Unset ⇒ no-op.
- ``ALICE_INSTANCE_ID`` — the parent's label for this sub-Alice
  (e.g. ``experimental-bazzite``). Falls back to ``gethostname()``.

Invariants: :func:`send` never raises into the caller. Transport
failures are logged at WARNING and return ``False``; that way the
observation-emitter doesn't take down the sub-Alice loop if the
parent is unreachable. 5s timeout by default.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import socket
import sys
import urllib.error
import urllib.request
from typing import Optional


log = logging.getLogger(__name__)


# Allowed kinds. Kept in sync with the server-side ``ALLOWED_KINDS``
# in ``viewer.sub_agent_relay`` but re-declared here so the client
# has no viewer-package import dependency (sub-Alice deployments may
# ship a minimal image without the viewer).
_ALLOWED_KINDS = frozenset({"message", "observation", "request"})

DEFAULT_TIMEOUT_S = 5.0


def _instance_id(env: Optional[dict[str, str]] = None) -> str:
    """Resolve the instance id from env, falling back to hostname."""
    environ = env if env is not None else os.environ
    raw = (environ.get("ALICE_INSTANCE_ID") or "").strip()
    if raw:
        return raw
    try:
        return socket.gethostname() or "sub-alice"
    except OSError:
        return "sub-alice"


def send(
    kind: str,
    title: str,
    body: str,
    *,
    env: Optional[dict[str, str]] = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> bool:
    """POST ``{instance_id, kind, title, body}`` to the parent relay.

    Returns ``True`` on 202 Accepted, ``False`` otherwise (including
    "feature disabled because env unset"). Never raises — WARNING-
    level log is the only side effect on failure.

    The ``env`` parameter is for tests; production callers let it
    default to ``os.environ``.
    """
    environ = env if env is not None else os.environ
    url = (environ.get("ALICE_PARENT_RELAY_URL") or "").strip()
    token = (environ.get("ALICE_PARENT_RELAY_TOKEN") or "").strip()
    if not url or not token:
        # Default-off: unset env ⇒ silent no-op. Callers get False so
        # they can distinguish "didn't send" from "sent successfully"
        # when it matters, but there's no WARN noise on the host that
        # has deliberately opted out.
        return False

    if kind not in _ALLOWED_KINDS:
        log.warning(
            "parent_relay.send: refusing to post, kind=%r not in %s",
            kind,
            sorted(_ALLOWED_KINDS),
        )
        return False
    if not title.strip():
        log.warning("parent_relay.send: refusing to post, empty title")
        return False

    instance_id = _instance_id(environ)
    payload = {
        "instance_id": instance_id,
        "kind": kind,
        "title": title,
        "body": body or "",
    }
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
            "User-Agent": f"alice-parent-relay/{instance_id}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            status = resp.status
            # Drain the body so the TCP connection can be reused /
            # closed cleanly even though we don't inspect it.
            resp.read(2048)
    except urllib.error.HTTPError as exc:
        log.warning(
            "parent_relay.send: HTTP %s from %s: %s",
            exc.code,
            url,
            exc.reason,
        )
        return False
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        log.warning("parent_relay.send: transport error to %s: %s", url, exc)
        return False

    if status != 202:
        log.warning(
            "parent_relay.send: unexpected status %s from %s", status, url
        )
        return False
    return True


def _cli(argv: Optional[list[str]] = None) -> int:
    """Entry point for ``python -m core.parent_relay``.

    Returns 0 on success, 1 on a soft failure (env unset / HTTP
    error — anything :func:`send` returns False for), 2 on an
    argument error (surfaced by argparse itself before we reach
    this body).
    """
    parser = argparse.ArgumentParser(
        prog="python -m core.parent_relay",
        description=(
            "Send a message / observation / request from this sub-agent "
            "instance to the parent via the sub-agent relay. Reads "
            "ALICE_PARENT_RELAY_URL / ALICE_PARENT_RELAY_TOKEN / "
            "ALICE_INSTANCE_ID from the environment."
        ),
    )
    parser.add_argument(
        "--kind",
        required=True,
        choices=sorted(_ALLOWED_KINDS),
        help="One of: message, observation, request.",
    )
    parser.add_argument(
        "--title",
        required=True,
        help="Short headline (max 200 chars server-side).",
    )
    parser.add_argument(
        "--body",
        default="",
        help="Full body. Pass '-' to read from stdin.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_S,
        help=f"HTTP timeout seconds (default {DEFAULT_TIMEOUT_S}).",
    )

    args = parser.parse_args(argv)

    body: str = args.body
    if body == "-":
        body = sys.stdin.read()

    # The CLI is for operator smoke-tests — make transport failures
    # visible on the console rather than only in whatever log sink
    # is wired up in the host.
    logging.basicConfig(
        level=logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
    )

    ok = send(
        kind=args.kind,
        title=args.title,
        body=body,
        timeout_s=args.timeout,
    )
    if ok:
        print("ok: relay accepted (202)")
        return 0
    # Distinguish "unset env" from "HTTP error" for the operator —
    # send() returns False in both cases, but the env check is cheap.
    if not os.environ.get("ALICE_PARENT_RELAY_URL") or not os.environ.get(
        "ALICE_PARENT_RELAY_TOKEN"
    ):
        print(
            "relay disabled: ALICE_PARENT_RELAY_URL / "
            "ALICE_PARENT_RELAY_TOKEN not set",
            file=sys.stderr,
        )
    else:
        print("relay failed (see WARNING log above)", file=sys.stderr)
    return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_cli())


__all__ = ["send", "DEFAULT_TIMEOUT_S"]
