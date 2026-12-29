# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Which URLs the browser and fetch_url may open. Decided from the URL itself, in code."""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import re
import socket
from collections.abc import Iterable
from dataclasses import dataclass
from urllib.parse import unquote

import idna

PRIVATE_HOSTS = frozenset(
    {
        "web.whatsapp.com",
        "mail.google.com",
        "drive.google.com",
        "docs.google.com",
        "calendar.google.com",
        "contacts.google.com",
        "photos.google.com",
        "keep.google.com",
        "myaccount.google.com",
        "messages.google.com",
        "voice.google.com",
        "chat.google.com",
        "tasks.google.com",
        "passwords.google.com",
        "myactivity.google.com",
        "takeout.google.com",
        "pay.google.com",
        "gemini.google.com",
    }
)
TWO_LEVEL_SUFFIXES = {"co", "com", "org", "net", "gov", "edu", "ac", "or", "ne", "go"}
LOCAL_SUFFIXES = (".local", ".localhost", ".internal", ".lan", ".home", ".arpa")
DEFAULT_PORTS = {"http": 80, "https": 443}
SCHEME = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*):")
HOST_LABEL = re.compile(r"[a-z0-9_-]+")
UNRESERVED = re.compile(r"%([0-9a-fA-F]{2})")
PATH_ESCAPED = re.compile(r"[^\x21-\x7e]|[\"<>`{}]")
IPV4_COMPATIBLE = ipaddress.IPv6Network("::/96")
NAT64 = ipaddress.IPv6Network("64:ff9b::/96")
NOT_VALID = "not a valid web address"
LAN_NETWORKS = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")))


class NotAWebAddress(ValueError):
    pass


@dataclass(frozen=True)
class WebAddress:
    """An http(s) address as a browser reads it (WHATWG URL): `\\` is `/`, the host percent-decoded, mapped and
    IDNA-encoded, lowercase, without its trailing dot, a numeric host as the IP address it is, the port filled in."""

    scheme: str
    host: str
    port: int
    path: str
    query: str
    fragment: str
    credentials: bool
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None

    @property
    def origin(self) -> str:
        port = "" if self.port == DEFAULT_PORTS[self.scheme] else f":{self.port}"
        return f"{self.scheme}://{self.host}{port}"

    @property
    def href(self) -> str:
        return (
            self.origin
            + self.path
            + (f"?{self.query}" if self.query else "")
            + (f"#{self.fragment}" if self.fragment else "")
        )


def parse_web_address(url: str) -> WebAddress | None:
    try:
        return _parse(url)
    except NotAWebAddress:
        return None


def _parse(url: str) -> WebAddress:
    text = re.sub(r"[\t\n\r]", "", url.strip("".join(map(chr, range(33)))))
    m = SCHEME.match(text)
    scheme = m.group(1).lower() if m else ""
    if scheme not in DEFAULT_PORTS:
        raise NotAWebAddress(f"only http and https pages can be opened (got '{scheme or 'none'}')")
    rest = text[m.end() :]
    cut = min((i for i in (rest.find("?"), rest.find("#")) if i >= 0), default=len(rest))
    authority, _, path = rest[:cut].replace("\\", "/").lstrip("/").partition("/")
    tail = rest[cut:]
    query, fragment = "", ""
    if tail.startswith("?"):
        query, _, fragment = tail[1:].partition("#")
    elif tail:
        fragment = tail[1:]
    credentials = "@" in authority
    hostport = authority.rpartition("@")[2]
    if hostport.startswith("["):
        close = hostport.find("]")
        raw, after = hostport[: close + 1], hostport[close + 1 :]
        if close < 0 or (after and not after.startswith(":")):
            raise NotAWebAddress(NOT_VALID)
        port_text = after[1:] if after else ""
    else:
        raw, _, port_text = hostport.partition(":")
    if port_text and not (port_text.isascii() and port_text.isdigit() and int(port_text) <= 65535):
        raise NotAWebAddress(NOT_VALID)
    host, ip = _host(raw)
    port = int(port_text) if port_text else DEFAULT_PORTS[scheme]
    return WebAddress(scheme, host, port, _path("/" + path), query, fragment, credentials, ip)


def _host(raw: str) -> tuple[str, ipaddress.IPv4Address | ipaddress.IPv6Address | None]:
    if not raw:
        raise NotAWebAddress("the address has no host")
    if raw.startswith("["):
        try:
            ip = ipaddress.IPv6Address(raw[1:-1]) if "%" not in raw else None
        except ValueError:
            ip = None
        if ip is None:
            raise NotAWebAddress(NOT_VALID)
        return f"[{ip.compressed}]", ip
    try:
        labels = idna.uts46_remap(unquote(raw, errors="strict"), std3_rules=False, transitional=False).split(".")
        while len(labels) > 1 and not labels[-1]:
            labels.pop()
        encoded = [_ascii_label(label) for label in labels]
    except (idna.IDNAError, UnicodeError):
        raise NotAWebAddress(NOT_VALID) from None
    if not all(HOST_LABEL.fullmatch(label) for label in encoded):
        raise NotAWebAddress(NOT_VALID)
    host = ".".join(encoded)
    if not numeric_last_label(host):
        return host, None
    if (ip := whatwg_ipv4(host)) is None:
        raise NotAWebAddress(NOT_VALID)
    return str(ip), ip


def _ascii_label(label: str) -> str:
    if not label.isascii():
        return idna.alabel(label).decode()
    if label.startswith("xn--"):
        idna.ulabel(label)
    return label


def _path(path: str) -> str:
    out: list[str] = []
    segments = path.split("/")[1:]
    for n, segment in enumerate(segments):
        dots = segment.lower().replace("%2e", ".")
        last = n == len(segments) - 1
        if dots == "..":
            if out:
                out.pop()
        elif dots != ".":
            out.append(segment)
            continue
        if last:
            out.append("")
    escaped = PATH_ESCAPED.sub(lambda m: "".join(f"%{b:02X}" for b in m.group(0).encode()), "/" + "/".join(out))
    return UNRESERVED.sub(lambda m: _unescaped(m.group(1)), escaped)


def _unescaped(hex_pair: str) -> str:
    char = chr(int(hex_pair, 16))
    return char if char.isascii() and (char.isalnum() or char in "-._~") else f"%{hex_pair.upper()}"


def public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Reachable on the internet, and so is every IPv4 address it carries (mapped, compatible, NAT64, 6to4,
    Teredo)."""
    if not ip.is_global or ip.is_multicast:
        return False
    if ip.version == 4:
        return True
    return not ip.is_site_local and all(public_ip(v4) for v4 in carried_ipv4(ip))


def carried_ipv4(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> list[ipaddress.IPv4Address]:
    if ip.version == 4:
        return []
    embedded = [ip.ipv4_mapped, ip.sixtofour, ip.teredo[1] if ip.teredo else None]
    if ip in IPV4_COMPATIBLE or ip in NAT64:
        embedded.append(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
    return [v4 for v4 in embedded if v4 is not None]


@dataclass(frozen=True)
class Lan:
    """The home-network addresses a person let the browser open: `entries` are hosts, `host` or `host:port`, as
    WebAddress writes them. `kept` (the container networks) and `own` (this computer's addresses and the household's
    address on the internet, see `own_networks`) never open."""

    entries: frozenset[str] = frozenset()
    kept: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = ()
    own: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = ()

    def entry(self, host: str, port: int) -> str:
        return next((entry for entry in (host, f"{host}:{port}") if entry in self.entries), "")

    def lists(self, host: str, port: int) -> bool:
        return bool(self.entry(host, port))

    def entry_of(self, url: str) -> str:
        address = parse_web_address(url)
        return self.entry(address.host, address.port) if address is not None else ""

    def reaches(self, ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
        at_home = any(ip in network for network in LAN_NETWORKS)
        return at_home and not self.ours(ip) and not any(ip in network for network in self.kept)

    def ours(self, ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
        return any(address in network for address in (ip, *carried_ipv4(ip)) for network in self.own)

    def opens(self, host: str, port: int, ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
        """The address a name gave may be connected to: public, or at home under a listed name. An address at home
        opens only under the host that is listed, so a name off the list can't point at it."""
        return (public_ip(ip) and not self.ours(ip)) or (self.lists(host, port) and self.reaches(ip))


NO_LAN = Lan()


def own_networks(addresses: Iterable[str]) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    """The household's own addresses as what never opens: each address itself, and for a public IPv6 address its
    whole /64, which is the home network's prefix (its devices, and this computer's next temporary address)."""
    found = []
    for text in addresses:
        try:
            ip = ipaddress.ip_address(text)
        except ValueError:
            continue
        ip = ip.ipv4_mapped or ip if ip.version == 6 else ip
        wide = ip.version == 6 and ip.is_global
        found.append(ipaddress.ip_network(f"{ip}/{64 if wide else ip.max_prefixlen}", strict=False))
    return tuple(dict.fromkeys(found))


def lan_entry(text: str) -> str:
    """What a person typed, as an entry: the host, with its port when one is written. A scheme and a path drop."""
    authority = re.split(r"[/?#]", re.sub(r"(?i)^https?://", "", text.strip()), maxsplit=1)[0]
    with contextlib.suppress(ValueError):
        authority = f"[{ipaddress.IPv6Address(authority)}]"
    address = parse_web_address(f"http://{authority}") if authority else None
    if address is None or address.credentials:
        return ""
    return f"{address.host}:{address.port}" if re.search(r":\d+$", authority) else address.host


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
    """The page's own host, "www." left off, for Security: each subdomain its own row
    (2026-12-01, the person's call): web.whatsapp.com, mail.google.com."""
    address = parse_web_address(url)
    return address.host.removeprefix("www.") if address else ""


def private_host(url: str) -> bool:
    return host_of(url) in PRIVATE_HOSTS


def check_url(url: str, lan: Lan = NO_LAN) -> tuple[str | None, str | None]:
    """(site, None) for a public http(s) URL, or one of the person's home-network list; (None, reason) when it must
    be blocked."""
    try:
        address = _parse(url)
    except NotAWebAddress as e:
        return None, str(e)
    if address.credentials:
        return None, "addresses with embedded passwords are not allowed"
    host = address.host
    if address.ip is not None:
        if lan.opens(host, address.port, address.ip):
            return host, None
        return None, "local and private network addresses are blocked"
    if lan.lists(host, address.port):
        return site_of(host), None
    if "." not in host or host == "localhost" or host.endswith(LOCAL_SUFFIXES):
        return None, "local network names are blocked"
    return site_of(host), None


async def resolved(host: str) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    try:
        literal = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        literal = None
    if literal is not None:
        return [literal]
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError:
        return []
    return [ipaddress.ip_address(info[4][0].split("%")[0]) for info in infos]


async def public_address(host: str, own: Lan = NO_LAN) -> str | None:
    """The address to connect to: the host's, when every address its name resolves to is public and none is the
    household's own; None otherwise. The caller connects to this one, so the name can't answer differently in
    between."""
    found = await resolved(host)
    return str(found[0]) if found and all(public_ip(ip) and not own.ours(ip) for ip in found) else None


async def resolves_privately(host: str, port: int = 0, lan: Lan = NO_LAN) -> bool:
    """The name resolves, and to a local or private address somewhere among its answers, other than an address at
    home under a listed name. A name that doesn't resolve here isn't one (the browser got its page some other way,
    or it's gone)."""
    return not all(lan.opens(host, port, ip) for ip in await resolved(host))
