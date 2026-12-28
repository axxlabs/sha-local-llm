# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""The browser's only way out: an HTTP forward proxy (CONNECT for https and websockets, absolute-form requests for
plain http) that resolves each name, refuses every address that isn't on the public internet, and connects to the
very address it checked. Runs in a container of its own, on the browser's internal network and the egress one."""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import os
import socket
from urllib.parse import urlsplit

from .policy.urls import public_ip

PORT = 3128
MAX_HEAD = 64 * 1024
HEAD_SECONDS = 30
CONNECT_SECONDS = 15
MAX_CLIENTS = 1024
HOP_HEADERS = {b"proxy-connection", b"proxy-authorization", b"connection", b"keep-alive"}


def host_addresses() -> frozenset[str]:
    return frozenset(os.environ.get("SHA_HOST_ADDRESSES", "").split())


def connectable(address: str, own: frozenset[str] = frozenset()) -> bool:
    ip = ipaddress.ip_address(address.split("%")[0])
    return public_ip(ip) and str(ip) not in own


async def public_addresses(host: str, port: int) -> list[str]:
    """Every address the name has, when all are public: one private answer refuses the name."""
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return []
    found = list(dict.fromkeys(info[4][0] for info in infos))
    own = host_addresses()
    return found if found and all(connectable(a, own) for a in found) else []


async def open_checked(host: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter] | None:
    for address in await public_addresses(host.strip("[]"), port):
        with contextlib.suppress(OSError, TimeoutError):
            return await asyncio.wait_for(asyncio.open_connection(address, port), CONNECT_SECONDS)
    return None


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
        opened = await open_checked(host, port)
        if opened is None:
            return refuse(client_writer, b"403 Forbidden", b"Only public internet addresses can be opened.\n")
        upstream_reader, upstream_writer = opened
        if method == b"CONNECT":
            client_writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        else:
            kept = [h for h in headers.split(b"\r\n") if h and h.split(b":")[0].strip().lower() not in HOP_HEADERS]
            upstream_writer.write(b"\r\n".join([b" ".join([method, path, version]), *kept, b"Connection: close"]))
            upstream_writer.write(b"\r\n\r\n")
        sending = asyncio.ensure_future(pipe(client_reader, upstream_writer))
        await pipe(upstream_reader, client_writer)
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

    server = await asyncio.start_server(limited, "0.0.0.0", PORT, limit=MAX_HEAD)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
