# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Which URLs the browser and fetch_url may open (SPEC §5.2). Decided from the URL itself, in code."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from urllib.parse import urlsplit

PRIVATE_HOSTS = frozenset(
    {"web.whatsapp.com", "mail.google.com", "drive.google.com", "docs.google.com", "calendar.google.com"}
)
TWO_LEVEL_SUFFIXES = {"co", "com", "org", "net", "gov", "edu", "ac", "or", "ne", "go"}
LOCAL_SUFFIXES = (".local", ".localhost", ".internal", ".lan", ".home", ".arpa")


def numeric_last_label(host: str) -> bool:
    """WHATWG URL: a host whose last label is a number (decimal, or 0x hex) is an IPv4 address, however short."""
    last = host.rstrip(".").rsplit(".", 1)[-1]
    return bool(last) and (last.isdigit() or (last[:2] == "0x" and all(c in "0123456789abcdef" for c in last[2:])))


def whatwg_ipv4(host: str) -> ipaddress.IPv4Address | None:
    """The IPv4 address a browser reads in a host (WHATWG URL "IPv4 parser"): one to four parts, each decimal, octal
    (a leading 0) or hex (0x); the last part fills the remaining bytes. None when it isn't one."""
    parts = host.rstrip(".").split(".")
    if not 1 <= len(parts) <= 4:
        return None
    nums = []
    for p in parts:
        try:
            if p[:2] in ("0x", "0X"):
                n = int(p[2:] or "0", 16)
            elif len(p) > 1 and p[0] == "0":
                n = int(p, 8)
            else:
                n = int(p, 10)
        except ValueError:
            return None
        nums.append(n)
    if any(n > 255 for n in nums[:-1]) or nums[-1] >= 256 ** (5 - len(nums)):
        return None
    value = nums[-1]
    for i, n in enumerate(nums[:-1]):
        value += n << (8 * (3 - i))
    return ipaddress.IPv4Address(value)


def site_of(host: str) -> str:
    """Approximate registrable domain: www.restaurant.co.uk → restaurant.co.uk."""
    labels = host.lower().rstrip(".").split(".")
    if len(labels) >= 3 and len(labels[-1]) == 2 and labels[-2] in TWO_LEVEL_SUFFIXES:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def host_of(url: str) -> str:
    """The page's own host, "www." left off, for Security (SPEC §5.7): each subdomain its own row
    (2026-12-01, the person's call): web.whatsapp.com, mail.google.com."""
    try:
        host = (urlsplit(url.strip()).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""
    return host.removeprefix("www.")


def private_host(url: str) -> bool:
    return host_of(url) in PRIVATE_HOSTS


def check_url(url: str) -> tuple[str | None, str | None]:
    """(site, None) for a public http(s) URL; (None, reason) when it must be blocked."""
    try:
        parts = urlsplit(url.strip())
        host = (parts.hostname or "").lower()
    except ValueError:
        return None, "not a valid web address"
    if parts.scheme not in ("http", "https"):
        return None, f"only http and https pages can be opened (got '{parts.scheme or 'none'}')"
    if not host:
        return None, "the address has no host"
    if parts.username or parts.password:
        return None, "addresses with embedded passwords are not allowed"
    try:
        ip = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        ip = None
    if ip is None and numeric_last_label(host):  # 127.1, 0x7f.1, 0300.0250.1.1: an address to a browser
        ip = whatwg_ipv4(host)
        if ip is None:
            return None, "not a valid web address"
    if ip is not None:
        return (host, None) if ip.is_global else (None, "local and private network addresses are blocked")
    if "." not in host or host == "localhost" or host.endswith(LOCAL_SUFFIXES):
        return None, "local network names are blocked"
    return site_of(host), None


async def public_address(host: str) -> str | None:
    """The address to connect to: the host's, when every address its name resolves to is public; None otherwise.
    The caller connects to this one, so the name can't answer differently in between."""
    try:
        literal = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        literal = None
    if literal is not None:
        return str(literal) if literal.is_global else None
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError:
        return None
    found = [info[4][0].split("%")[0] for info in infos]
    if not found or not all(ipaddress.ip_address(a).is_global for a in found):
        return None
    return found[0]


async def resolves_privately(host: str) -> bool:
    """The name resolves, and to a local or private address somewhere among its answers. A name that doesn't
    resolve here isn't one (the browser got its page some other way, or it's gone)."""
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError:
        return False
    return any(not ipaddress.ip_address(info[4][0].split("%")[0]).is_global for info in infos)
