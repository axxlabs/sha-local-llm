# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""The browser's only way out: an HTTP forward proxy (CONNECT for https and websockets, absolute-form requests for
plain http, one to a connection) that resolves each name, refuses the household's own addresses, and connects to the
very address it checked. Its main port opens the public internet only. Each home port opens one host of the
home-network list and nothing else, while the agent has a tab on that host, and only to that tab's person's own
browser container: the tab's page is in a browser context of its own whose proxy is that port, so no page of
another site and no other person's browser can send a request to the device. Runs in a
container of its own, on the browser's internal network and the egress one."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import ipaddress
import json
import os
import socket
from pathlib import Path
from urllib.parse import urlsplit

from .policy.urls import Lan, own_networks

PORT = 3128
HOME_PORTS = range(3200, 3232)
MAX_HEAD = 64 * 1024
HEAD_SECONDS = 30
CONNECT_SECONDS = 15
MAX_CLIENTS = 1024
HOP_HEADERS = {b"proxy-connection", b"proxy-authorization", b"connection", b"keep-alive"}
LAN_FILE = Path(os.environ.get("SHA_LAN_FILE", "/lan/allowed.json"))


def host_addresses() -> frozenset[str]:
    return frozenset(os.environ.get("SHA_HOST_ADDRESSES", "").split())


class HomeNetwork:
    """What the agent published: the person and the host each home port opens, the container networks and the
    household's address on the internet. Read again when the file changed; no home port opens while it can't be
    read."""

    def __init__(self) -> None:
        self.stamp: tuple[int, int] | None = None
        self.lan = Lan(own=own_networks(host_addresses()))
        self.homes: dict[int, tuple[str, str]] = {}

    def read(self) -> tuple[Lan, dict[int, tuple[str, str]]]:
        try:
            stat = LAN_FILE.stat()
            stamp = (stat.st_mtime_ns, stat.st_ino)
            if stamp != self.stamp:
                data = json.loads(LAN_FILE.read_text())
                kept = tuple(ipaddress.ip_network(network) for network in data["kept"])
                own = own_networks([*host_addresses(), *map(str, data.get("seen", []))])
                homes = {int(port): (str(person), str(entry)) for port, (person, entry) in data["homes"].items()}
                self.lan, self.homes, self.stamp = Lan(kept=kept, own=own), homes, stamp
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            self.stamp, self.lan, self.homes = None, Lan(own=own_networks(host_addresses())), {}
        return self.lan, self.homes


HOME_NETWORK = HomeNetwork()


def named(host: str) -> str:
    """The host as an entry of the list writes it."""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return host.lower().rstrip(".")
    return f"[{ip}]" if ip.version == 6 else str(ip)


async def addresses(host: str, port: int | None) -> list[str]:
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return []
    return list(dict.fromkeys(info[4][0] for info in infos))


async def checked_addresses(host: str, port: int, door: int, client: str) -> list[str]:
    """Every address the name has, when all may be opened through this door: one that may not refuses the name.
    The main door opens public addresses; a home port opens its one host, at home, to its person's own browser
    container, and resolves no other name."""
    lan, homes = HOME_NETWORK.read()
    name = named(host)
    if door != PORT:
        person, entry = homes.get(door, ("", ""))
        lan = dataclasses.replace(lan, entries=frozenset({entry} if entry else ()))
        if not lan.lists(name, port) or client not in await addresses(f"sha-browser-{person}", None):
            return []
    found = await addresses(host, port)
    opens = lan.reaches if door != PORT else lambda ip: lan.opens(name, port, ip)
    return found if found and all(opens(ipaddress.ip_address(a.split("%")[0])) for a in found) else []


async def open_checked(
    host: str, port: int, door: int, client: str
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter] | None:
    for address in await checked_addresses(host.strip("[]"), port, door, client):
        with contextlib.suppress(OSError, TimeoutError):
            return await asyncio.wait_for(asyncio.open_connection(address, port, limit=MAX_HEAD), CONNECT_SECONDS)
    return None


def body_length(headers: list[bytes]) -> int | None:
    """How many bytes follow a plain request's head; None for a body this proxy can't measure."""
    lengths = {h.split(b":", 1)[1].strip() for h in headers if h.split(b":")[0].strip().lower() == b"content-length"}
    chunked = any(h.split(b":")[0].strip().lower() == b"transfer-encoding" for h in headers)
    if chunked or len(lengths) > 1 or not all(n.isdigit() for n in lengths):
        return None
    return int(lengths.pop()) if lengths else 0


async def pipe_exactly(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, count: int) -> None:
    with contextlib.suppress(OSError):
        while count and (data := await reader.read(min(count, 65536))):
            count -= len(data)
            writer.write(data)
            await writer.drain()


async def pipe_one_response(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """The server's answer with `Connection: close` in its head, so the browser sends nothing more on this
    connection: the next request would reach this server whatever host it names."""
    try:
        interim = True
        while interim:
            status, *headers = (await reader.readuntil(b"\r\n\r\n"))[:-4].split(b"\r\n")
            interim = status.split(b" ")[1:2] in ([b"100"], [b"102"], [b"103"])
            kept = [h for h in headers if h.split(b":")[0].strip().lower() not in HOP_HEADERS]
            writer.write(b"\r\n".join([status, *kept, *([] if interim else [b"Connection: close"])]) + b"\r\n\r\n")
        await pipe(reader, writer)
    except asyncio.IncompleteReadError as cut:
        writer.write(cut.partial)


async def pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    with contextlib.suppress(OSError, asyncio.IncompleteReadError):
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    with contextlib.suppress(OSError):
        writer.write_eof()


def refuse(writer: asyncio.StreamWriter, status: bytes, why: bytes) -> None:
    writer.write(b"HTTP/1.1 " + status + b"\r\nContent-Type: text/plain\r\nConnection: close\r\n")
    writer.write(b"Content-Length: %d\r\n\r\n" % len(why) + why)


def target_of(method: bytes, target: bytes) -> tuple[str, int, bytes] | None:
    """(host, port, origin-form path) of a request line; None for one this proxy doesn't take."""
    text = target.decode("ascii", "strict")
    if method == b"CONNECT":
        parts = urlsplit(f"//{text}")
        return (parts.hostname, parts.port, b"") if parts.hostname and parts.port else None
    parts = urlsplit(text)
    if parts.scheme != "http" or not parts.hostname or parts.username or parts.password:
        return None
    path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    return parts.hostname, parts.port or 80, path.encode("ascii")


async def serve(client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter) -> None:
    upstream_writer = None
    try:
        head = await asyncio.wait_for(client_reader.readuntil(b"\r\n\r\n"), HEAD_SECONDS)
        line, _, headers = head.partition(b"\r\n")
        method, target, version = line.split(b" ")
        try:
            where = target_of(method, target)
        except (UnicodeError, ValueError):
            where = None
        if where is None:
            return refuse(client_writer, b"400 Bad Request", b"Not a proxy request.\n")
        host, port, path = where
        length = body_length(headers.split(b"\r\n")) if method != b"CONNECT" else 0
        if length is None:
            return refuse(client_writer, b"411 Length Required", b"A request body needs one Content-Length.\n")
        door, client = (client_writer.get_extra_info(end) for end in ("sockname", "peername"))
        opened = await open_checked(host, port, door[1], client[0])
        if opened is None:
            return refuse(client_writer, b"403 Forbidden", b"This address is not opened.\n")
        upstream_reader, upstream_writer = opened
        if method == b"CONNECT":
            client_writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            sending = asyncio.ensure_future(pipe(client_reader, upstream_writer))
            await pipe(upstream_reader, client_writer)
        else:
            kept = [h for h in headers.split(b"\r\n") if h and h.split(b":")[0].strip().lower() not in HOP_HEADERS]
            upstream_writer.write(b"\r\n".join([b" ".join([method, path, version]), *kept, b"Connection: close"]))
            upstream_writer.write(b"\r\n\r\n")
            sending = asyncio.ensure_future(pipe_exactly(client_reader, upstream_writer, length))
            await pipe_one_response(upstream_reader, client_writer)
        sending.cancel()
    except (OSError, ValueError, TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
        pass
    finally:
        for writer in (client_writer, upstream_writer):
            if writer is not None:
                with contextlib.suppress(OSError):
                    writer.close()


async def main() -> None:
    clients = asyncio.Semaphore(MAX_CLIENTS)

    async def limited(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if clients.locked():
            writer.close()
            return
        async with clients:
            await serve(reader, writer)

    doors = [await asyncio.start_server(limited, "0.0.0.0", port, limit=MAX_HEAD) for port in (PORT, *HOME_PORTS)]
    await asyncio.gather(*(door.serve_forever() for door in doors))


if __name__ == "__main__":
    asyncio.run(main())
