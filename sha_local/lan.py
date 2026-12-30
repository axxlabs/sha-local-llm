# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""The home-network list: the addresses at home a person lets the browser open, none until they add one. Each
person's own list is kept with their account and never leaves the agent. A tab that opens an entry gets a home port
of the browser's proxy for as long as it shows that host; the proxy, a container with no key, reads which host each
home port opens from one file in a volume in memory that the agent writes (`publish`), and with it the household's
address on the internet, which never opens. What a device stored in the tab (its cookies and local storage) is kept
with the person's account, per entry, and put back into the next tab that opens that entry."""

from __future__ import annotations

import contextlib
import functools
import ipaddress
import json
import socket
from pathlib import Path
from typing import TYPE_CHECKING

from .browser_proxy import HOME_PORTS, LAN_FILE, host_addresses
from .policy.urls import Lan, lan_entry, own_networks, parse_web_address, public_ip, resolved
from .tools.trust import WATCHERS

if TYPE_CHECKING:
    from .accounts import Account

FILE = "lan.json"
SIGNINS = "lan-signins.json"
MAX_STORED = 256 * 1024
MAX_ENTRIES = 100
MAX_ENTRY = 300
BAD = "lan_bad"
REFUSED = "lan_refused"
UNRESOLVED = "lan_unresolved"
FULL = "lan_full"
SEEN: dict[int, str] = {}
HOMES: dict[int, tuple[str, str]] = {}
NO_HOME_PORT = "every home port is taken"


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


def take_home(account_id: str, entry: str) -> int:
    """A home port of the proxy that opens this entry and nothing else, until `give_home`."""
    port = next((port for port in HOME_PORTS if port not in HOMES), None)
    if port is None:
        raise RuntimeError(NO_HOME_PORT)
    HOMES[port] = (account_id, entry)
    publish()
    return port


def give_home(port: int) -> None:
    if HOMES.pop(port, None) is not None:
        publish()


def signin(account: Account, entry: str) -> dict:
    """What the device of this entry stored for this person: `cookies`, and `storage` by origin."""
    data = account.vault.read_json(account.dir / SIGNINS, None)
    found = data.get(entry) if isinstance(data, dict) else None
    return found if isinstance(found, dict) else {"cookies": [], "storage": {}}


def keep_signin(account: Account, entry: str, state: dict) -> None:
    if entry in entries(account) and state != signin(account, entry):
        _keep_signins(account, {entry: state})


def forget_signins(account: Account, but: list[str] | None = None) -> None:
    """Every entry's stored sign-in goes, except those of the entries in `but`."""
    _keep_signins(account, {}, but or [])


def _keep_signins(account: Account, changed: dict[str, dict], but: list[str] | None = None) -> None:
    path = account.dir / SIGNINS
    data = account.vault.read_json(path, None)
    before = data if isinstance(data, dict) else {}
    after = {**before, **changed} if but is None else {e: s for e, s in before.items() if e in but}
    after = {e: s for e, s in after.items() if s.get("cookies") or s.get("storage")}
    if not after:
        path.unlink(missing_ok=True)
    elif after != before:
        account.vault.write_json(path, after)


def _save(account: Account, found: list[str]) -> None:
    account.vault.write_json(account.dir / FILE, {"entries": found})
    forget_signins(account, found)
    for port, (account_id, entry) in HOMES.items():
        if account_id == account.id and entry not in found:
            HOMES[port] = (account_id, "")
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


def publish() -> None:
    """The person and the host of each home port, the container networks and the household's address, for the
    proxy: written only when they changed. The address a file from before a restart holds stays until the gateway
    says the next."""
    try:
        before = LAN_FILE.read_text() if LAN_FILE.exists() else ""
        if not SEEN:
            with contextlib.suppress(ValueError, AttributeError, TypeError):
                for address in json.loads(before or "{}").get("seen", []):
                    household_address(address)
        seen = [SEEN[version] for version in sorted(SEEN)]
        kept = [str(network) for network in container_networks()]
        homes = {str(port): home for port, home in sorted(HOMES.items()) if home[1]}
        text = json.dumps({"homes": homes, "kept": kept, "seen": seen})
        if before != text:
            fresh = LAN_FILE.with_name(LAN_FILE.name + ".new")
            fresh.write_text(text)
            fresh.replace(LAN_FILE)
    except OSError:
        pass
