# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""The gate: the one place that decides whether an action runs, shows a card, or is blocked.

Every tool call that can send something out is described as an `Action` (what kind, where it goes, what it
carries) and passed to `decide()` with what the harness knows about the task (`Facts`). Nothing else decides a
policy card. The model never sees the outcome as such: a tool runs or it doesn't.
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
    # None: no one in particular (a topic deferred, a deletion, a message typed on a site)
    what: str = ""
    to: tuple[str, ...] | None = None
    # A message typed on a site: the chat it goes to, read from the page by the harness (policy/chats.py), never
    # from the model's words; shown on its card
    chat: str = ""
    # The page's own host, "www." left off (web.whatsapp.com): a site's row in Security, each subdomain its own
    host: str = ""
    named: tuple[str, ...] = ()
    blind_copies: tuple[str, ...] = ()
    # A send to no one: the one thing it changes and leaves (a file, a folder, an event, a calendar, a label, a
    # mailbox), by id; none when the action takes the thing away
    on: str = ""


@dataclass
class Facts:
    """What the harness itself knows about the task, never the model's words."""

    shown: set[tuple] = field(default_factory=set)  # addresses shown in the topic (addresses.key)
    opened: set[str] = field(default_factory=set)  # hosts opened in the topic, "www." left off
    private: set[tuple] = field(default_factory=set)  # addresses a private side tool showed (addresses.key)


@dataclass(frozen=True)
class Verdict:
    outcome: Outcome
    # card: which rule asked (WHY, shown on the card's (i));
    # block: the reason; refuse: an address it may not open, said to the model ("search")
    why: str = ""
    url: str = ""  # run: the shown address to open instead of the one asked for (addresses.shown_for)


def site_key(a: Action) -> str:
    """The site a grant or a trust level of the action is for: the page's exact host."""
    return a.host or a.site


def chat_key(a: Action) -> str:
    """The site a chat message's grant or trust is for: a chat site's own name, else the exact host."""
    return a.site if is_chat_site(a.site) else site_key(a)


def typed_in_chat(a: Action) -> bool:
    return a.kind == "type" and a.what != "search_box" and is_chat_site(a.site)


def for_others(a: Action) -> bool:
    return a.kind == "send" or typed_in_chat(a)


def decide(a: Action, f: Facts) -> Verdict:
    """Rule by rule."""
    if a.kind == "block":
        return Verdict("block", a.reason or "this action is disabled")
    if a.kind == "send" and a.site:  # a message typed on a site: a chat, user-driven (policy/chats.py)
        return Verdict("card", "message")
    if a.kind == "send":
        return Verdict("card", "send")
    if typed_in_chat(a):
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
    """Opening an address, one rule: a search engine's results page is a search, done with
    web_search; an address the task was shown opens; a home page opens on a host already opened in the task; one only
    the person's accounts showed is theirs to open, once (card "private_link": a message can lead to a fake site); for
    a bare address (no query, no fragment) of a page shown with one, the latest shown address of that page opens
    instead, as a click on its link would. Otherwise one nothing showed, past a home page, is the person's to open
    (card "address": the model may have made it up, and its path, query and host labels can carry what sha put
    there), and a home page asks once (card "open"; what covers either card is tools.guard.Cover)."""
    if addresses.is_search(a.url):
        return Verdict("refuse", "search")
    if addresses.key(a.url) in f.shown:
        return Verdict("run")
    made_up = addresses.made_up(a.url, f.shown)
    if not made_up and a.host and a.host in f.opened:
        return Verdict("run")
    if addresses.key(a.url) in f.private:
        return Verdict("card", "private_link")
    if made_up and (shown := addresses.shown_for(a.url, f.shown)):
        return Verdict("run", url=shown)
    return Verdict("card", "address" if made_up else "open")


# Why a card is shown: the rule that asked, for the person (the (i) on the card). Code decides cards,
# so code says why. `{site}`: the action's site.
WHY = {
    "send": "This sends text to the internet. Check the recipients and the text: nothing private goes out.",
    "message": "This sends a message. Check the chat and the text: nothing private goes out. "
    '"Always approve" covers only this chat.',
    "chat": "Text typed on {site} goes to other people, so it asks every time. Check the text: nothing private "
    "goes out.",
    "type": "Text typed into {site} goes to that site. Check the text and the field: nothing private goes out.",
    "search": "A search sends its words to the search engine. Check the words: nothing private goes out.",
    "open": "This opens {site}, a site new to this topic. Check that it is the expected site.",
    "address": "No page or message in this topic showed this address. Its path and query go to the site and can "
    "carry data: check them for private text.",
    "private_link": "Links from {source} can lead to fake sites, so each asks once. Check the site is the expected "
    "one.",
    "commit": "This button can buy, book, send, delete or confirm on {site}. Check what it does.",
    "other": "sha does not know yet what this action sends out. Check the details: nothing private goes out.",
}
# How the person stops a card, by the Security items on it: a card with none says none.
STOPS = {"dest": "trust it in Security", "open_any": 'turn on "Open websites to read without asking"'}


def stop_asking(security: list[dict]) -> str:
    ways = dict.fromkeys(STOPS.get(item.get("switch", "dest"), "") for item in security)
    said = ", or ".join(way for way in ways if way)
    return f" To stop asking: {said}." if said else ""


def explain(why: str, site: str = "", source: str = "", security: list[dict] | None = None) -> str:
    """The card's (i) text for a verdict's `why`, ending with what the card's Security items offer; "" when
    there's none."""
    text = WHY.get(why, "")
    site = site or "this site"
    return text.replace("{site}", site).replace("{source}", source) + (stop_asking(security or []) if text else "")
