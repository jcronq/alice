"""Start alice-console on its two listeners (systemd ExecStart).

* ``ALICE_CONSOLE_HOST:ALICE_CONSOLE_PORT`` (default 0.0.0.0:8089): the main
  listener. LAN plain http, and cloudflared's tunnel ingress
  (console.jcronq.com → 127.0.0.1:8089).
* ``127.0.0.1:ALICE_CONSOLE_HOME_PROXY_PORT`` (default 8088; 0 = off): the
  home https front only (cozyhem-tls Caddy, console.jcronq.com via
  split-horizon DNS). Loopback-bound, so the internet and the LAN can't
  reach it. security.via_home_proxy() tells the two paths apart by this
  socket, since both now carry ``Host: console.jcronq.com``.

Two uvicorn servers in one event loop sharing the one app (the second runs
no lifespan, so startup/shutdown hooks run once). Not ``Server.run(sockets=)``:
with pre-bound sockets, responses stalled for seconds under a browser's
concurrent connections (verify_avatar.py caught it). Both: proxy headers
(X-Forwarded-For/-Proto) trusted only from 127.0.0.1 (cloudflared, Caddy),
no Server header. One SIGTERM/SIGINT handler stops both.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
from collections.abc import Iterator

import uvicorn


class _Server(uvicorn.Server):
    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        # serve_all() owns the signals for both servers.
        yield


def _port(name: str, default: str) -> int:
    return int(os.environ.get(name, default) or 0)


def _config(host: str, port: int, lifespan: str, trusted: str = "127.0.0.1") -> uvicorn.Config:
    return uvicorn.Config(
        "backend.main:app",
        host=host,
        port=port,
        lifespan=lifespan,
        proxy_headers=True,
        forwarded_allow_ips=trusted,
        server_header=False,
        log_level="info",
    )


async def serve_all(host: str, port: int, home: int) -> None:
    main = _Server(_config(host, port, "auto"))
    servers = [main]
    loop = asyncio.get_running_loop()

    def stop() -> None:
        for s in servers:
            if s.should_exit:
                s.force_exit = True
            s.should_exit = True

    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop)
    tasks = [asyncio.create_task(main.serve())]
    if home:
        # Only once the app has started (lifespan done) on the main listener.
        while not main.started and not tasks[0].done():
            await asyncio.sleep(0.05)
        if not tasks[0].done():
            # In a container (the ``app`` service) the front reaches this port through Docker, which
            # publishes it on the computer's own loopback only.
            inside = os.environ.get("ALICE_CONSOLE_HOME_PROXY_IN_CONTAINER") == "1"
            servers.append(_Server(_config(*(("0.0.0.0", home, "off", "*") if inside
                                             else ("127.0.0.1", home, "off")))))
            tasks.append(asyncio.create_task(servers[1].serve()))
    await asyncio.gather(*tasks)


def main() -> None:
    from . import voice_extra  # noqa: PLC0415

    voice_extra.prepare()
    asyncio.run(serve_all(
        os.environ.get("ALICE_CONSOLE_HOST", "0.0.0.0"),
        _port("ALICE_CONSOLE_PORT", "8089"),
        _port("ALICE_CONSOLE_HOME_PROXY_PORT", "8088"),
    ))


if __name__ == "__main__":
    main()
