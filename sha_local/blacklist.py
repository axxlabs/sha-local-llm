# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
from __future__ import annotations

import re
from urllib.parse import urlencode

from . import approvals
from .accounts import Account
from .policy import addresses
from .policy.urls import check_url, host_of
from .tools.trust import WATCHERS

FILE = "blacklist.json"
MAX_ENTRIES = 1_000
MAX_ENTRY = approvals.MAX_VALUE
BLOCKED = "the user blacklisted {entry}"
NAMED = "Blacklisted by the user: {sites}. Do not open them."
FULL = "blacklist_full"
BAD = "bad_address"


def site_entry(url: str) -> str:
    return host_of(url)


def page_entry(url: str) -> str:
    key = addresses.key(url)
    if key is None:
        return ""
    return host_of(url) + key.path + (f"?{urlencode(key.query)}" if key.query else "")


def typed(text: str) -> str:
    text = text.strip()
    url = text if re.match(r"(?i)https?://", text) else f"https://{text}"
    if not text or " " in text or check_url(url)[0] is None:
        return ""
    page = page_entry(url)
    return site_entry(url) if page == f"{host_of(url)}/" else page


def entries(account: Account) -> list[str]:
    data = account.vault.read_json(account.dir / FILE, None)
    found = data.get("entries") if isinstance(data, dict) else None
    return [e for e in found or [] if isinstance(e, str)]


def _save(account: Account, found: list[str]) -> None:
    account.vault.write_json(account.dir / FILE, {"entries": found})
    for watcher in WATCHERS:
        watcher(account)


def add(account: Account, entry: str) -> str:
    found = entries(account)
    if not entry or len(entry) > MAX_ENTRY:
        return BAD
    if entry in found:
        return ""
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


def covers(entry: str, host: str) -> bool:
    entry = host_of(f"https://{entry}")
    return bool(entry) and (host == entry or host.endswith(f".{entry}"))


def match(account: Account | None, url: str) -> str:
    if account is None or not (host := host_of(url)):
        return ""
    page = page_entry(url)
    return next(
        (e for e in entries(account) if (page_entry(f"https://{e}") == page if "/" in e else covers(e, host))), ""
    )


def named(account: Account, text: str) -> str:
    sites = [
        e
        for e in entries(account)
        if "/" not in e and re.search(rf"(?<![\w-]){re.escape(e)}(?![\w-]|\.\w)", text, re.I)
    ]
    return NAMED.format(sites=", ".join(sites)) if sites else ""
