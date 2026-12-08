# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""The gate (SPEC §5.2): the one place that decides whether an action runs, shows a card, or is blocked.

Every tool call that can send something out is described as an `Action` (what kind, where it goes, what it
carries) and passed to `decide()` with what the harness knows about the task (`Facts`). Nothing else decides a
policy card. The model never sees the outcome as such: a tool runs or it doesn't (SPEC §5.1).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from . import addresses
from .chats import is_chat_site

Kind = Literal["read", "type", "open", "search", "send", "block", "other"]
Outcome = Literal["run", "card", "block", "refuse"]


@dataclass(frozen=True)
class Action:
    kind: Kind
    site: str = ""  # the destination's registrable domain, from the browser's address or the URL
    url: str = ""  # for open
    reason: str = ""  # why it's blocked
    # A send's kind (email, draft, calendar…) and who receives it (an "always" tick is for that kind and those people);
    # None: no one in particular (a memory, a topic deferred, a deletion, a message typed on a site)
    what: str = ""
    to: tuple[str, ...] | None = None
    # A message typed on a site: the chat it goes to, read from the page by the harness (policy/chats.py), never
    # from the model's words; shown on its card
    chat: str = ""
    # Who the chat is with, when the page says more than a name anyone can take (a LinkedIn profile id): in the
    # trust key (Security), never on the card
    chat_id: str = ""
    # The page's own host, "www." left off (web.whatsapp.com): a site's row in Security, each subdomain its own
    host: str = ""


@dataclass
class Facts:
    """What the harness itself knows about the task, never the model's words."""

    shown: set[tuple] = field(default_factory=set)  # addresses shown in the topic (addresses.key)
    opened: set[str] = field(default_factory=set)  # hosts opened in the topic, "www." left off


@dataclass(frozen=True)
class Verdict:
    outcome: Outcome
    # run: "trusted" or "allowed" (audited, guard.check); card: which rule asked (WHY, shown on the card's (i));
    # block: the reason; refuse: an address it may not open, said to the model ("search")
    why: str = ""
    url: str = ""  # run: the shown address to open instead of the one asked for (addresses.shown_for)


def decide(a: Action, f: Facts) -> Verdict:
    """SPEC §5.2, rule by rule."""
    if a.kind == "block":
        return Verdict("block", a.reason or "this action is disabled")
    if a.kind == "send" and a.site:  # a message typed on a site: a chat, user-driven (policy/chats.py)
        return Verdict("card", "message")
    if a.kind == "send":
        return Verdict("card", "send")
    if a.kind == "type" and a.what != "search_box" and is_chat_site(a.site):  # typed on a chat site, but a search
        return Verdict("card", "chat")
    if a.kind == "search":  # web_search: the words go to the search engine, whatever site is trusted
        return Verdict("card", "search")
    if a.kind == "open":
        return opening(a, f)
    if a.kind == "read":
        return Verdict("run")
    if a.kind == "other" and a.what == "commit":
        return Verdict("card", "commit")
    if a.kind == "type":
        return Verdict("card", "type")
    return Verdict("card", "other")  # not classified yet


def opening(a: Action, f: Facts) -> Verdict:
    """Opening an address (SPEC §5.2.24-32), one rule: a search engine's results page is a search, done with
    web_search; an address the task was shown opens; one nothing showed, past a home page, is the person's to open
    (card "address": the model may have made it up, and its path and query can carry what sha put there), but for
    a bare address (no query, no fragment) of a page shown with one: the latest shown address of that page opens
    instead, as a click on its link would; a home page opens on a host already opened in the task, and otherwise
    asks once."""
    if addresses.is_search(a.url):
        return Verdict("refuse", "search")
    if addresses.key(a.url) in f.shown:
        return Verdict("run")
    if addresses.made_up(a.url, f.shown):
        shown = addresses.shown_for(a.url, f.shown)
        return Verdict("run", url=shown) if shown else Verdict("card", "address")
    if a.host and a.host in f.opened:
        return Verdict("run")
    return Verdict("card", "open")


# Why a card is shown: the rule that asked, for the person (the (i) on the card, SPEC §7.4). Code decides cards
# (SPEC §5.2), so code says why. `{site}`: the action's site.
TRUST_HINT = " Tick it as trusted in Security and it won't ask again."
WHY = {
    "send": "Nothing goes out in your name without your OK. You can change the text before it goes." + TRUST_HINT,
    "message": "Nothing goes out in your name without your OK. The card names the chat it goes to, as the page "
    'shows it; "Always allow" covers only that chat. You can change the text before it goes.' + TRUST_HINT,
    "chat": "Everything typed on {site}, but in its search box, is shown to you first, every time: on a chat "
    "site, what sha types is yours to decide.",
    "type": "Whatever sha types into {site} (a search, a form, an answer) is shown to you first." + TRUST_HINT,
    "search": "A web search sends its words to the search engine, so each search is shown to you first." + TRUST_HINT,
    "open": "sha wants to open a site it hasn't opened in this topic, so it's shown to you first. Links on pages it "
    "read, and sites already opened in this topic, don't ask." + TRUST_HINT,
    "address": "No page or message in this topic showed this address. Its path and query can carry data." + TRUST_HINT,
    "commit": "This button pays, books, sends, deletes or grants something in your name on {site}, so it's shown "
    "to you first." + TRUST_HINT,
    "other": "sha doesn't know yet whether this action sends anything out, so it asks first.",
}


def explain(why: str, site: str = "") -> str:
    """The card's (i) text for a verdict's `why`; "" when there's none."""
    text = WHY.get(why, "")
    site = site or "this site"
    return text.replace("{site}", site)
