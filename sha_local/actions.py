# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""The person's own actions on what sha keeps for them.

Forgetting a site, trusting a kind of card, clearing the browser, disconnecting an account,
stopping or changing a topic's schedule: each is one function here, whether the person did it in Settings or with a chat
command, so both do the same thing and write the same audit line (`via`: "settings" or "chat"). These are the
person's own actions, never the model's: no card, and no tool reaches them.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from . import blacklist, cards, injection, lan
from . import topics as topic_list
from .accounts import Account
from .tools import background, google, signins, trust

if TYPE_CHECKING:
    from .agent import Agent

log = logging.getLogger("sha.actions")


def set_trust(account: Account, dest: str, level: str, via: str) -> bool:
    """Security's choice: how far sha may go there without asking."""
    if not trust.set_level(account, dest, level):
        return False
    account.audit({"trust": dest, "level": level, "via": via})
    return True


def set_switch(account: Account, name: str, on: bool, via: str) -> None:
    """Security's switches: "Open websites to read without asking", "Message people without asking
    after the first approval"."""
    trust.set_switch(account, name, on)
    account.audit({name: bool(on), "via": via})


def link_person(account: Account, dest: str, to: str, via: str) -> bool:
    """Security's "Same person as…"; `to` "" undoes it."""
    done = trust.link(account, dest, to) if to else trust.unlink(account, dest)
    if done:
        account.audit({"linked" if to else "unlinked": dest, **({"to": to} if to else {}), "via": via})
    return done


def set_blacklisted(account: Account, entry: str, on: bool, via: str) -> str:
    if not on:
        if blacklist.remove(account, entry):
            account.audit({"blacklist_removed": entry, "via": via})
        return ""
    if entry in blacklist.entries(account):
        return ""
    if not (why := blacklist.add(account, entry)):
        account.audit({"blacklisted": entry, "via": via})
    return why


async def set_lan(account: Account, address: str, on: bool, via: str) -> str:
    if not on:
        if lan.remove(account, address):
            account.audit({"lan_removed": address, "via": via})
        return ""
    before = lan.entries(account)
    why = await lan.add(account, address)
    for entry in set(lan.entries(account)) - set(before):
        account.audit({"lan_added": entry, "via": via})
    return why


def answer_injection(account: Account, card: dict, decision: str) -> str:
    which, state = injection.CHOICES.get(decision, ("", ""))
    if not state or (which and set_blacklisted(account, card.get(which, ""), True, via="card")):
        return ""
    cards.close(account, card["id"], state)
    account.audit({"approval": card["id"], "decision": state})
    return state


def connect_email(account: Account, email: str, refresh_token: str, scopes: list[str], via: str) -> bool:
    """A Google sign-in's result, from `sha mail connect` or the app's Connect: stored the same way, encrypted in
    the account's folder. Another address adds a connection; the same one again replaces its token and its
    permissions. False if something is missing."""
    scopes = [s for s in scopes if s in google.SCOPES]
    if "@" not in email or not refresh_token or not scopes:
        return False
    google.add_connection(account, "gmail", email, refresh_token, scopes)
    account.audit({"email_connected": email, "via": via})
    return True


async def disconnect_email(account: Account, email: str, via: str) -> bool:
    """One connected address, from Settings. Never every one: a message without an address does nothing (every
    one is only `sha` on the computer). False if there was nothing to do."""
    if not email or not google.address(account):
        return False
    await google.disconnect(account, email)
    account.audit({"email_disconnected": email or "all", "via": via})
    return True


def delete_topic(account: Account, n: int, via: str) -> bool:
    """The person's Delete topic: it goes with its messages, its logs and whatever it was checking
    on. False if there's no such topic."""
    if topic_list.remove(account, n) is None:
        return False
    account.forget_topic(n)
    account.audit({"topic_deleted": n, "via": via})
    return True


def stop_topic(account: Account, n: int, via: str) -> bool:
    """The topic's Stop: it no longer checks on its own."""
    if background.stop(account, n) is None:
        return False
    account.audit({"topic_schedule_stopped": n, "via": via})
    return True


def edit_topic(account: Account, n: int, changes: dict, via: str) -> str:
    """ "" when the topic's schedule was changed, else why not."""
    if why := background.edit(account, n, changes):
        return why
    account.audit({"topic_schedule_edited": n, "fields": sorted(changes), "via": via})
    return ""


def mark_topic(account: Account, n: int, marked: bool, via: str) -> bool:
    if topic_list.mark(account, n, marked) is None:
        return False
    account.audit({"topic_marked" if marked else "topic_unmarked": n, "via": via})
    return True


def run_topic_now(account: Account, n: int, via: str) -> bool:
    if not background.run_now(account, n):
        return False
    account.audit({"topic_run_now": n, "via": via})
    return True


class Browser:
    """The person's own browser: it keeps everything in its own profile."""

    def __init__(self, agent: Agent) -> None:
        self.agent = agent

    def _session(self, account: Account):
        pool = self.agent.browser
        return pool.for_account(account.id) if pool is not None else None

    async def sites(self, account: Account) -> list[str]:
        """The sites the person's browser keeps data for, read from it."""
        try:
            return await signins.sites(self._session(account))
        except Exception:
            log.warning("couldn't read the browser's sites")
            return await signins.sites(None)

    async def listing(self, account: Account) -> list[dict]:
        """Security → Browser: the sites it remembers."""
        return [{"site": s} for s in sorted(set(await self.sites(account)))]

    async def forget_site(self, account: Account, site: str, via: str) -> bool:
        """Forget everything about one site: the browser's cookies and storage. Trust is Security's."""
        name = signins.site_name(site) or site
        found = await signins.forget(account, self._session(account), site)
        if found:
            account.audit({"site_forgotten": name, "via": via})
        return found

    async def clear(self, account: Account, via: str) -> None:
        """Clear browser: stop the running task, then the person's browser, and delete their whole profile: every
        site forgotten."""

        async def forget_browser() -> None:
            if self.agent.browser is not None:
                await self.agent.browser.forget(account.id)

        await self.agent.stop_run_while(account, forget_browser)
        lan.forget_signins(account)
        account.audit({"browser_cleared": True, "via": via})
        log.info("browser cleared for an account: its profile deleted")
