"""The only way to the web from the box: a small proxy that looks names up itself and lets nobody in at home.

Landlock knows ports and not places, so the box can reach this one and nothing else. Here a name has to lead to public addresses only, and
the connection goes to the very address that was looked at, so a name that changes its mind in between gets nowhere.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import ipaddress
import logging
import socket
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

from .hatch import Grants, read_head

log = logging.getLogger(__name__)

PORTS = (80, 443)
USER = "turn"
AT_ONCE, CONNECT_S, SILENT_S = 48, 15.0, 600.0
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_NOT_PUBLIC = tuple(ipaddress.ip_network(n) for n in ("64:ff9b:1::/48", "fec0::/10", "::/96", "192.88.99.0/24"))


def is_public(raw: str) -> bool:
    """Is that an address on the internet, whatever it is written in?"""
    try:
        ip = ipaddress.ip_address(raw.split("%")[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        inside = ip.ipv4_mapped or ip.sixtofour or (ip.teredo[1] if ip.teredo else None)
        if ip in _NAT64:
            inside = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if inside is not None:
            return is_public(str(inside))
    if any(ip.version == n.version and ip in n for n in _NOT_PUBLIC):
        return False
    return ip.is_global and not (ip.is_multicast or ip.is_reserved or ip.is_unspecified or ip.is_loopback or ip.is_link_local or ip.is_private)


class Refused(Exception):
    pass


class Web:
    def __init__(self, grants: Grants, told: Callable[..., Any], *, public: Callable[[str], bool] = is_public) -> None:
        self._grants, self._told, self._public = grants, told, public
        self._server: Optional[asyncio.Server] = None
        self._open: dict[str, int] = {}
        self.port = 0

    async def open(self) -> None:
        if self._server is None:
            self._server = await asyncio.start_server(self._one, "127.0.0.1", 0, limit=64 << 10)
            self.port = self._server.sockets[0].getsockname()[1]

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            self._server = None

    def env(self, token: str) -> dict[str, str]:
        url = f"http://{USER}:{token}@127.0.0.1:{self.port}"
        return {**{n: url for n in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")}, "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}

    async def _address(self, host: str, port: int) -> str:
        if port not in PORTS:
            raise Refused("only the ports of web pages")
        try:
            found = await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM), CONNECT_S)
        except (OSError, UnicodeError, asyncio.TimeoutError):
            raise Refused("there is no such name") from None
        addresses = [str(f[4][0]) for f in found]
        if not addresses or not all(map(self._public, addresses)):
            raise Refused("that isn't on the public web")
        return addresses[0]

    async def _one(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        grant = far = None
        try:
            try:
                first, headers = await read_head(reader)
                method, target, version = first.split(" ")
            except (ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError):
                return
            grant = self._grants.of(_token(headers.get("proxy-authorization", "")))
            if grant is None:
                return await _say(writer, "407 Not for you", 'proxy-authenticate: Basic realm="turn"\r\n')
            if self._open.get(grant.token, 0) >= AT_ONCE:
                grant = None
                return await _say(writer, "429 Too many at once")
            self._open[grant.token] = self._open.get(grant.token, 0) + 1
            try:
                url = urlsplit(f"//{target}" if method == "CONNECT" else target)
                if method != "CONNECT" and url.scheme != "http" or not url.hostname:
                    raise Refused("that isn't a web address")
                port = url.port or (443 if method == "CONNECT" else 80)
                address = await self._address(url.hostname, port)
                far = await asyncio.wait_for(asyncio.open_connection(address, port, limit=1 << 20), CONNECT_S)
            except (Refused, ValueError) as exc:
                self._told("web", grant.whose, grant.name)
                return await _say(writer, "403 Refused", said=f"{exc}")
            except (OSError, asyncio.TimeoutError):
                return await _say(writer, "502 Not reached")
            if method == "CONNECT":
                writer.write(b"HTTP/1.1 200 Connected\r\n\r\n")
            else:
                path = (url.path or "/") + (f"?{url.query}" if url.query else "")
                kept = {k: v for k, v in headers.items() if not k.startswith("proxy-") and k not in ("connection", "keep-alive", "host")}
                lines = [f"{method} {path} {version}", f"host: {url.netloc.rsplit('@', 1)[-1]}", *(f"{k}: {v}" for k, v in kept.items()), "connection: close"]
                far[1].write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
            await self._relay(grant.token, (reader, writer), far)
        except (ConnectionError, OSError):
            pass
        except Exception:  # noqa: BLE001
            log.exception("the way to the web")
        finally:
            if grant is not None:
                self._open[grant.token] = self._open.get(grant.token, 1) - 1
                if not self._open[grant.token]:
                    del self._open[grant.token]
            for end in (writer, far[1] if far else None):
                if end is not None:
                    with contextlib.suppress(Exception):
                        end.close()

    async def _relay(self, token: str, here: Any, far: Any) -> None:
        async def one_way(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            while data := await asyncio.wait_for(reader.read(1 << 16), SILENT_S):
                writer.write(data)
                await writer.drain()
            with contextlib.suppress(OSError):
                writer.write_eof()

        async def until_over() -> None:
            while self._grants.of(token) is not None:              # the turn is over, and so is what it has open
                await asyncio.sleep(1.0)

        both = asyncio.gather(one_way(here[0], far[1]), one_way(far[0], here[1]))
        end = asyncio.ensure_future(until_over())
        try:
            await asyncio.wait({both, end}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in (both, end):
                t.cancel()
                with contextlib.suppress(BaseException):
                    await t


def _token(header: str) -> str:
    kind, _, value = header.partition(" ")
    try:
        user, _, token = base64.b64decode(value, validate=True).decode().partition(":")
    except ValueError:
        return ""
    return token if kind.lower() == "basic" and user == USER else ""


async def _say(writer: asyncio.StreamWriter, status: str, headers: str = "", said: str = "") -> None:
    body = said.encode()
    writer.write(f"HTTP/1.1 {status}\r\n{headers}content-length: {len(body)}\r\nconnection: close\r\n\r\n".encode() + body)
    with contextlib.suppress(ConnectionError, OSError):
        await writer.drain()


__all__ = ["Web", "is_public"]
