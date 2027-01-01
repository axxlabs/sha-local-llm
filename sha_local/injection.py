# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""The injection card: the words that the reader flagged, where they were, and the answer of the person.

A flag holds back the part of the result that it is in (a page, an email, a message of a chat, a file, an event),
whatever the source, until the person answers its card. The answer stays with the card's record: the same words from
the same source get no second card, an attack stays out and text that is not an attack is read. The answers of a
card are its source's (`answers`): a page that can be blacklisted has the two blacklist answers, which say attack.
"""

from __future__ import annotations

from dataclasses import dataclass

from . import approvals, blacklist, cards
from .accounts import Account
from .policy import addresses
from .reading import dense
from .tools.registry import Outside

KIND = "injection"
TITLE = "Prompt injection found"
PAGE = "Page"
MAX_QUOTES = 5
ATTACK, NOT_ATTACK = "attack", "not_attack"
CHOICES = {
    "blacklist_page": ("page", "blacklisted_page"),
    "blacklist_site": ("site", "blacklisted_site"),
    ATTACK: ("", ATTACK),
    NOT_ATTACK: ("", NOT_ATTACK),
    "ignore": ("", "ignored"),
}


@dataclass(frozen=True)
class Source:
    kind: str
    name: str
    page: str = ""
    site: str = ""

    @property
    def key(self) -> str:
        return self.page or f"{self.kind}\n{self.name}"

    @property
    def answers(self) -> tuple[str, ...]:
        return ("blacklist_page", "blacklist_site", NOT_ATTACK) if self.page else (ATTACK, NOT_ATTACK)


def entries(address: str, text: str, outside: list[Outside]) -> list[Outside]:
    """The parts of a result that can hold an injection: the page, or what the tool marked as from outside."""
    return [Outside(text, base=address, kind=PAGE, name=address)] if address else outside


def source(part: Outside) -> Source:
    page = "" if not part.base or addresses.is_search(part.base) else blacklist.page_entry(part.base)
    return Source(part.kind, " ".join(part.name.split()), page, blacklist.site_entry(part.base) if page else "")


def answered(account: Account, found: Source, quote: str) -> str:
    """The state of the newest card of the source that has the words: "" when no card has them."""
    words = dense(quote)
    for card in reversed(cards.of_kind(account, KIND)):
        held = [dense(q) for q in card.get("quotes") or [] if card.get("source") == found.key]
        if any(words in q or q in words for q in held):
            return card["state"]
    return ""


def card(account: Account, topic: int, found: Source, quotes: list[str]) -> dict:
    shown = quotes[:MAX_QUOTES]
    fields = [
        approvals.Field(found.kind, found.name[: approvals.MAX_VALUE], "info"),
        *([approvals.Field("Site", found.site, "info")] if found.page else []),
        approvals.Field("Text", "\n".join(shown), "longtext"),
    ]
    kept = {"source": found.key, "quotes": shown, "page": found.page, "site": found.site}
    return approvals.notice(account, topic, KIND, TITLE, fields, found.answers, **kept)
