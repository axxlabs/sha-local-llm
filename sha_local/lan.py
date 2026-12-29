# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""The home-network list: the addresses at home a person lets the browser open, none until they add one. Each
person's own list is kept with their account; the browser's proxy, a container with no key, reads every person's
entries from one file in a volume in memory that the agent writes (`publish`), and with them the household's address
on the internet, which never opens."""

from __future__ import annotations

import contextlib
import functools
import ipaddress
import json
import socket
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING

from .browser_proxy import LAN_FILE, host_addresses
from .policy.urls import Lan, lan_entry, own_networks, parse_web_address, public_ip, resolved
from .tools.trust import WATCHERS

if TYPE_CHECKING:
    from .accounts import Account

FILE = "lan.json"
MAX_ENTRIES = 100
MAX_ENTRY = 300
BAD = "lan_bad"
REFUSED = "lan_refused"
UNRESOLVED = "lan_unresolved"
FULL = "lan_full"
SEEN: dict[int, str] = {}


def household_address(address: str) -> None:
    """The address this computer reaches the internet from, as the gateway sees it: the router's own, at home. The
    last one of each IP version is kept."""
    with contextlib.suppress(ValueError):
        ip = ipaddress.ip_address(address)
        if public_ip(ip):
            SEEN[ip.version] = str(ip)


@functools.cache
def container_networks() -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    """The networks this container is on: with the agent on every one, each address of another container."""
    found: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for line in _lines("/proc/net/route")[1:]:
        fields = line.split()
        address, mask = (socket.inet_ntoa(bytes.fromhex(fields[n])[::-1]) for n in (1, 7))
        if mask != "0.0.0.0":
            found.append(ipaddress.ip_network(f"{address}/{mask}"))
    for line in _lines("/proc/net/ipv6_route"):
        fields = line.split()
        if length := int(fields[1], 16):
            found.append(ipaddress.IPv6Network((int(fields[0], 16), length)))
    return tuple(dict.fromkeys(found))


def _lines(path: str) -> list[str]:
    try:
        return Path(path).read_text().splitlines()
    except OSError:
        return []


def entries(account: Account) -> list[str]:
    data = account.vault.read_json(account.dir / FILE, None)
    found = data.get("entries") if isinstance(data, dict) else None
    return [e for e in found or [] if isinstance(e, str)]


def of(account: Account | None) -> Lan:
    listed = frozenset(entries(account)) if account is not None else frozenset()
    return Lan(listed, container_networks(), own_networks([*host_addresses(), *SEEN.values()]))


def _save(account: Account, found: list[str]) -> None:
    account.vault.write_json(account.dir / FILE, {"entries": found})
    for watcher in WATCHERS:
        watcher(account)


async def add(account: Account, text: str) -> str:
    """Adds what the person typed; the reason when it isn't added. An address is one at home that the browser may
    reach; a name is one that resolves now, to such addresses only."""
    found, entry = entries(account), lan_entry(text)
    if not entry:
        return BAD
    if entry in found:
        return ""
    answers = await resolved(parse_web_address(f"http://{entry}").host)
    if not answers:
        return UNRESOLVED
    if any(public_ip(ip) for ip in answers):
        return BAD
    if not all(of(None).reaches(ip) for ip in answers):
        return REFUSED
    if len(found) >= MAX_ENTRIES:
        return FULL
    _save(account, [*found, entry])
    return ""


def remove(account: Account, entry: str) -> bool:
    found = entries(account)
    if entry not in found:
        return False
    _save(account, [e for e in found if e != entry])
    return True


def publish(accounts: Iterable[Account]) -> None:
    """Every person's entries, the container networks and the household's address, for the proxy: written only
    when they changed. The address a file from before a restart holds stays until the gateway says the next."""
    listed = sorted({entry for account in accounts for entry in entries(account)})
    try:
        before = LAN_FILE.read_text() if LAN_FILE.exists() else ""
        if not SEEN:
            with contextlib.suppress(ValueError, AttributeError, TypeError):
                for address in json.loads(before or "{}").get("seen", []):
                    household_address(address)
        seen = [SEEN[version] for version in sorted(SEEN)]
        kept = [str(network) for network in container_networks()]
        text = json.dumps({"entries": listed, "kept": kept, "seen": seen})
        if before != text:
            fresh = LAN_FILE.with_name(LAN_FILE.name + ".new")
            fresh.write_text(text)
            fresh.replace(LAN_FILE)
    except OSError:
        pass
