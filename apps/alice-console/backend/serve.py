"""Start alice-console on its two listeners (systemd ExecStart).

* ``ALICE_CONSOLE_HOST:ALICE_CONSOLE_PORT`` (default 0.0.0.0:8089): the main
  listener. LAN plain http, and cloudflared's tunnel ingress
  (console.jcronq.com → 127.0.0.1:8089).
* ``127.0.0.1:ALICE_CONSOLE_HOME_PROXY_PORT`` (default 8088; 0 = off): the
  home https front only (cozyhem-tls Caddy, console.jcronq.com via
  split-horizon DNS). Loopback-bound, so the internet and the LAN can't
  reach it. security.via_home_proxy() tells the two paths apart by this
  socket, since both now carry ``Host: console.jcronq.com``.

Both: ``--proxy-headers`` trusting X-Forwarded-For/-Proto only from
127.0.0.1 (cloudflared, Caddy), no Server header.
"""

from __future__ import annotations

import os
import socket

import uvicorn


def _bind(host: str, port: int) -> socket.socket:
    fam = socket.AF_INET6 if ":" in host else socket.AF_INET
    s = socket.socket(fam, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind((host, port))
    s.set_inheritable(True)
    return s


def _port(name: str, default: str) -> int:
    return int(os.environ.get(name, default) or 0)


def main() -> None:
    host = os.environ.get("ALICE_CONSOLE_HOST", "0.0.0.0")
    port = _port("ALICE_CONSOLE_PORT", "8089")
    home = _port("ALICE_CONSOLE_HOME_PROXY_PORT", "8088")
    config = uvicorn.Config(
        "backend.main:app",
        host=host,
        port=port,
        proxy_headers=True,
        forwarded_allow_ips="127.0.0.1",
        server_header=False,
        log_level="info",
    )
    sockets = [_bind(host, port)]
    if home:
        sockets.append(_bind("127.0.0.1", home))
    uvicorn.Server(config).run(sockets=sockets)


if __name__ == "__main__":
    main()
