# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Approval cards' states, kept on disk: `cards.json` per person.

    {"cards": {"<id>": {"id", "topic", "run"?, "item"?, "kind", "title", "state", "opened", "closed"?}}}

`state`: "open", then one of CLOSED, once ("expired" is in the protocol; nothing closes a card that way: one
that isn't answered waits). `run`: the request or wakeup that raised it (the id its transcript records carry), and
`item`: which item of its `for_each` (an agent's card has none), so a card left by a run that's gone still says
whose it was. This module is
the only writer of the file and of a topic's `open_card`: a card is opened here before it's shown, and closed here
before anything else happens (the task goes on, its state is published). A closed card's record stays, so a tap
on it later gets its state back, in its topic.
"""

from __future__ import annotations

import time
from contextvars import ContextVar

from . import topics
from .accounts import TASK

# The item of a `for_each` that runs now, from 1 (agent.py sets it): a card raised meanwhile is that item's.
ITEM: ContextVar[int] = ContextVar("sha_item", default=0)

FILE = "cards.json"
OPEN = "open"
CLOSED = (
    "approved",
    "approved_always",
    "covered",
    "declined",
    "expired",
    "stopped",
    "cancelled",
    "blacklisted_page",
    "blacklisted_site",
    "ignored",
    "attack",
    "not_attack",
)
KEEP = 500  # closed records kept for lookups, the newest


def _load(account) -> dict:
    data = account.vault.read_json(account.dir / FILE, None) or {}
    return dict(data.get("cards") or {})


def _save(account, cards: dict) -> None:
    closed = sorted((c for c in cards.values() if c["state"] != OPEN), key=lambda c: c.get("closed", 0))
    for c in closed[:-KEEP] if len(closed) > KEEP else []:
        del cards[c["id"]]
    account.vault.write_json(account.dir / FILE, {"cards": cards})


def get(account, card_id: str) -> dict | None:
    return _load(account).get(card_id)


def open_cards(account) -> list[dict]:
    return [c for c in _load(account).values() if c["state"] == OPEN and not c.get("free")]


def free_cards(account) -> list[dict]:
    return [c for c in _load(account).values() if c["state"] == OPEN and c.get("free")]


def of_kind(account, kind: str) -> list[dict]:
    return sorted((c for c in _load(account).values() if c["kind"] == kind), key=lambda c: c["opened"])


def open_card(account, card_id: str, topic: int, kind: str, title: str, **free) -> None:
    """Open a card in its topic, for the run that raises it (read from where it's raised: the run's own task)."""
    cards = _load(account)
    whose = {**({"run": run} if (run := TASK.get()) else {}), **({"item": item} if (item := ITEM.get()) else {})}
    card = {"id": card_id, "topic": topic, **whose, "kind": kind, "title": title, "state": OPEN, "opened": _now()}
    cards[card_id] = card | ({**free, "free": True} if free else {})
    _save(account, cards)
    if topic and not free:
        topics.update(account, topic, lambda e: {**e, "open_card": card_id})


def close(account, card_id: str, state: str) -> dict | None:
    """Close an open card as `state`. The first close wins: returns the record as it is now (its recorded state),
    or None if there's no such card."""
    assert state in CLOSED, state
    cards = _load(account)
    card = cards.get(card_id)
    if card is None or card["state"] != OPEN:
        return card
    card = {**card, "state": state, "closed": _now()}
    cards[card_id] = card
    _save(account, cards)
    if card.get("topic"):
        topics.update(
            account,
            card["topic"],
            lambda e: {**e, "open_card": None} if e.get("open_card") == card_id else e,
        )
    return card


def clear(account) -> None:
    """Clear history: the cards go with it."""
    (account.dir / FILE).unlink(missing_ok=True)


def _now() -> int:
    return int(time.time())
