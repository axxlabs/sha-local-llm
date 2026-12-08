# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""A topic's grants, kept (SPEC §5.2, §5.3): what the topic may do without asking, the same in every run in it.

What the person ticked "always allow" on, the addresses the topic was shown, the ones its page views shortened
and the sites it opened belong to the topic, not to one run: a wakeup, which runs later and after a restart, has
them as the request that set it up did. One file per topic in the account's encrypted data:

    grants/<topic>.json: {"allowed": [key…], "shown": [address…], "short": {as read: as the page had it},
                          "opened": [host…]}

`shown` is in the order the addresses were shown and `opened` in the order the hosts were opened, the newest last;
each list keeps its newest. "Always allow"
never lapses: it goes with the topic (Delete topic, Clear history). Loaded when a run starts, saved when it
ends and at each "always" tick. This module is the only reader and writer of the files. Sign-in values are never
here: they stay in memory, for one request or wakeup (SPEC §5.8).
"""

from __future__ import annotations

import shutil
import weakref
from pathlib import Path

from . import topics
from .policy import addresses
from .tools.scopes import Grants, Hosts

DIR = "grants"
MAX_SHOWN = 5_000  # addresses kept per topic, the newest
MAX_SHORT = 1_000
MAX_OPENED = 500

# The grants a run holds now, by account and topic: whoever asks meanwhile gets the same object, so a change made
# from outside the run (the person editing the schedule) isn't lost when the run saves.
_LIVE: weakref.WeakValueDictionary[tuple[str, int], Grants] = weakref.WeakValueDictionary()


def path(account, topic: int) -> Path:
    return account.dir / DIR / f"{int(topic)}.json"


def load(account, topic: int) -> Grants:
    """Topic `topic`'s grants; empty for none, and for a run in no topic (kept nowhere)."""
    if not topic:
        return Grants()
    if (held := _LIVE.get((account.id, topic))) is not None:
        return held
    data = account.vault.read_json(path(account, topic), None) or {}
    grants = Grants(allowed={str(k) for k in data.get("allowed") or []})
    for host in data.get("opened") or []:  # in the order opened, the newest last
        grants.opened_hosts.add(str(host))
    for url in data.get("shown") or []:
        grants.seen_urls.note(str(url))
    for url in data.get("mail") or []:
        grants.mail_urls.note(str(url))
    grants.short_urls.update(data.get("short") or {})
    _LIVE[(account.id, topic)] = grants
    return grants


def save(account, topic: int, grants: Grants) -> None:
    """Write the topic's grants; nothing for a topic that's gone, or one with none."""
    if not topic or topics.get(account, topic) is None:
        return
    seen = grants.seen_urls
    shown = list(seen.urls.values())[-MAX_SHOWN:] if isinstance(seen, addresses.Seen) else []
    mail = grants.mail_urls
    from_mail = list(mail.urls.values())[-MAX_SHOWN:] if isinstance(mail, addresses.Seen) else []
    hosts = grants.opened_hosts
    opened = hosts.newest(MAX_OPENED) if isinstance(hosts, Hosts) else sorted(hosts)
    data = {
        "allowed": sorted(grants.allowed),
        "shown": shown,
        "mail": from_mail,
        "short": dict(list(grants.short_urls.items())[-MAX_SHORT:]),
        "opened": opened[-MAX_OPENED:],
    }
    file = path(account, topic)
    if not any(data.values()) and not file.exists():
        return
    account.vault.write_json(file, data)


def show(account, topic: int, urls: list[str]) -> None:
    """Addresses the person wrote for the topic outside a run (their edit of its schedule): theirs, so shown."""
    if not urls:
        return
    grants = load(account, topic)
    for url in urls:
        grants.seen_urls.note(url)
    save(account, topic, grants)


def forget(account, topic: int) -> None:
    """A topic's grants go with it (Delete topic)."""
    _LIVE.pop((account.id, topic), None)
    path(account, topic).unlink(missing_ok=True)


def clear(account) -> None:
    """Clear history: every topic goes, and its grants."""
    for key in [k for k in _LIVE if k[0] == account.id]:
        _LIVE.pop(key, None)
    shutil.rmtree(account.dir / DIR, ignore_errors=True)
