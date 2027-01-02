# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Approvals.

A tool call that needs approval becomes an approval card in the app. The task waits on a future that only the
person's reply can resolve: the model has no tool, message or argument that reaches this module. Declines,
expiry, `stop` and errors never run the action (default deny), and what the person approved is exactly what
runs. A card's answers are its kind's (KINDS): approve and decline, and "always" between them when a grant of the
topic can cover the action.

Each card's state is a record on disk (cards.py): open, then closed once, before anything else happens. The app
draws a topic's open card from that record, never from what it finds in its cache.
"""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import Callable, Container
from dataclasses import dataclass, field
from typing import Protocol

from . import cards, topics
from .accounts import Account
from .items import Image

MAX_VALUE = 2000
ON_PAGE = ("browser", "handover")


@dataclass
class Field:
    label: str
    value: str
    # text | longtext (several lines) | bool (✓ or —) | info
    kind: str = "text"
    # a list: one line of the card each, {"text"} and, when the thing has one, {"id"}
    items: list[dict] | None = None


def list_field(label: str, texts: list[str], ids: list | None = None) -> Field:
    """A list on a card, a line each. `value` holds the same lines for an app from before `items`."""
    items = [{"text": t} | ({"id": str(ids[i])} if ids else {}) for i, t in enumerate(texts)]
    return Field(label, "\n".join(texts), "info", items)


@dataclass
class Decision:
    approved: bool
    values: list[str] = field(default_factory=list)
    reason: str = ""  # declined | stopped
    card: str = ""  # the card it answered (a topic's schedule keeps the one that set it up)
    always: bool = False  # the answer was "always": the topic's grant (tools.guard.ask)
    built: object = None  # the value the action uses, built from the final values (tools.guard.send)
    asked: bool = True  # False: no tap, a grant, a trust level or a switch covered it (tools.guard)


APPROVE, ALWAYS, DECLINE = "approve", "always", "decline"
STATES = {APPROVE: "approved", ALWAYS: "approved_always", DECLINE: "declined"}
COVERED = "covered"
IN_TOPIC = "Always: in this topic"


@dataclass
class Pending:
    id: str
    account: Account
    kind: str
    title: str
    fields: list[Field]
    image: Image | None = None
    future: asyncio.Future | None = None
    why: str = ""  # why this card is shown (the (i)), for a kind with no reason of its own (KINDS)
    grant: str | None = None  # None: no "always" answer; else what the grant covers, named under the buttons
    security: list[dict] = field(default_factory=list)  # the Security items that govern it (tools.guard.Cover)
    plain_under: str = ""  # a switch of Security: while it is on, the card has its kind's answers, no "always"
    topic: int = 0
    tab: object = None
    covered: Callable[[], Decision | None] | None = None
    only: tuple[str, ...] = ()  # the answers of its kind that this card has; empty: each

    @property
    def answers(self) -> tuple[tuple[str, str], ...]:
        answers = KINDS.get(self.kind, KINDS["action"]).answers
        if self.only:
            return tuple(a for a in answers if a[0] in self.only)
        if self.grant is None:
            return answers
        (_, yes), *rest = answers
        return ((APPROVE, f"{yes} once"), (ALWAYS, f"Always {yes[0].lower()}{yes[1:]}"), *rest)


class Out(Protocol):
    """Where approvals are shown (the channel to the person's devices)."""

    async def card(self, account: Account, card: dict) -> None: ...
    async def state(self, account: Account, approval_id: str, state: str, topic: int = 0) -> None: ...


@dataclass(frozen=True)
class Kind:
    """One kind of card, all it needs in one place: its icon, its answers (the decision and its button, the yes
    first: what it does, in words that read well as "<yes> once" and "Always <yes>", and a no that says what is
    not done), and why it's shown (the (i) on the card). Cards of the browser and of opening addresses take their
    reason from the gate's rule instead (policy.gate.WHY). What covers a card, its "always" answer and its Security
    items come from the action, not the kind (tools.guard.Cover)."""

    icon: str
    answers: tuple[tuple[str, str], ...]
    why: str = ""


def yes_no(yes: str, no: str) -> tuple[tuple[str, str], ...]:
    return ((APPROVE, yes), (DECLINE, no))


KINDS = {
    "action": Kind("✋", yes_no("Approve", "Decline")),
    "browser": Kind("✋", yes_no("Approve", "Decline")),
    "email": Kind(
        "✉️",
        yes_no("Send", "Don't send"),
        "An email goes out, signed as written by sha. Check the recipients and the text: nothing private goes out.",
    ),
    "draft": Kind(
        "✉️",
        yes_no("Save draft", "Don't save"),
        "This saves a draft in the mailbox; nothing is sent. Check the recipients and the text.",
    ),
    "calendar": Kind(
        "📅",
        yes_no("Save", "Don't save"),
        "Saving an event can send invitations to its guests. Check the guests and the details: nothing private "
        "goes out.",
    ),
    "calendar_delete": Kind(
        "📅",
        yes_no("Delete", "Keep it"),
        "Deleting an event cannot be undone, and its guests may get a message. Check that it is the right event.",
    ),
    "email_change": Kind(
        "✉️",
        yes_no("Do it", "Don't do it"),
        "This changes the mailbox: the listed emails, a label or a draft. Check what it names.",
    ),
    "drive": Kind(
        "📄",
        yes_no("Save", "Don't save"),
        "This writes a file to Drive. Check the text, the folder and who can see the file.",
    ),
    "drive_trash": Kind(
        "📄",
        yes_no("Move to trash", "Keep it"),
        "This moves the file to the trash, and Drive deletes it after 30 days. Check that it is the right file.",
    ),
    "drive_share": Kind(
        "📄",
        yes_no("Give access", "Don't give access"),
        "This gives a person access to what the card names, and to all that a folder or a shared drive holds. "
        "Check the address and the access: nothing private goes out.",
    ),
    "drive_unshare": Kind(
        "📄",
        yes_no("Remove access", "Keep it"),
        "This takes away the access of a person. Check the person and the name.",
    ),
    "knowledge_delete": Kind(
        "🧠",
        yes_no("Delete", "Keep it"),
        "This deletes entries from Memory for good. Check the list.",
    ),
    "knowledge_replace": Kind(
        "🧠",
        yes_no("Replace", "Keep it"),
        "The new text takes the place of the entry for good. Check both.",
    ),
    "task": Kind(
        "⏳",
        yes_no("Start", "Don't start"),
        "This runs later, with nobody watching. Check what it does and when.",
    ),
    "handover": Kind(
        "🖥",
        yes_no("Open browser", "Don't open"),
        "What you type goes to the site only; sha never sees it. Check the site's name.",
    ),
    "injection": Kind(
        "⚠️",
        (
            ("blacklist_page", "Blacklist page"),
            ("blacklist_site", "Blacklist site"),
            ("attack", "Attack"),
            ("not_attack", "Not an attack"),
        ),
        "The reader found text written to instruct an AI. sha did not get what held it. After Attack, or on a "
        "blacklisted page or site, sha never gets it. After Not an attack, sha reads it the next time.",
    ),
}


def card(p: Pending) -> dict:
    kind = KINDS.get(p.kind, KINDS["action"])
    out = {
        "t": "approval",
        "id": p.id,
        "kind": p.kind,
        "icon": kind.icon,
        "title": p.title,
        "fields": [
            {"label": f.label, "value": f.value, "kind": f.kind} | ({"items": f.items} if f.items else {})
            for f in p.fields
        ],
        "buttons": [text for _, text in p.answers],
        "choices": [decision for decision, _ in p.answers],
    }
    if p.image is not None:
        out["image"] = p.image.to_dict()
    if why := kind.why or p.why:
        out["why"] = why
    if p.grant is not None:
        out["always"] = " · ".join(filter(None, [IN_TOPIC, p.grant]))
    plain = {"buttons": [text for _, text in kind.answers], "choices": [decision for decision, _ in kind.answers]}
    if security := p.security + ([{"switch": p.plain_under, "on": plain}] if p.plain_under else []):
        out["security"] = security
    return out


def new_card_id(account: Account, taken: Container[str] = ()) -> str:
    while (card_id := secrets.token_hex(4)) in taken or cards.get(account, card_id) is not None:
        pass
    return card_id


def notice(
    account: Account, topic: int, kind: str, title: str, fields: list[Field], only: tuple[str, ...], **kept
) -> dict:
    p = Pending(new_card_id(account), account, kind, title, fields, topic=topic, only=only)
    cards.open_card(account, p.id, topic, kind, title, **kept)
    account.audit({"approval": p.id, "kind": kind, "title": title, "asked": [f.value for f in fields]})
    return {**card(p), "topic": topic}


@dataclass
class Turn:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    queued: int = 0


class Approvals:
    def __init__(self, out: Out) -> None:
        self.out = out
        self._pending: dict[str, Pending] = {}
        self._turns: dict[tuple[str, int], Turn] = {}

    def pending(self, address: str) -> list[Pending]:
        return [p for p in self._pending.values() if p.account.address == address]

    def pending_in(self, address: str, topic: int) -> Pending | None:
        return next((p for p in self.pending(address) if p.topic == topic), None)

    async def ask(
        self, account: Account, *args, covered: Callable[[], Decision | None] | None = None, **kw
    ) -> Decision:
        """One card of a topic at a time. `covered`: asked when the card's turn comes, so what the person
        answered on the cards before it counts: its decision, when it gives one, stands and no card shows. Asked
        again while the card is open, each time what covers cards changes (`recheck`)."""
        topic = topics.TOPIC.get() or 0
        key = (account.address, topic)
        turn = self._turns.setdefault(key, Turn())
        turn.queued += 1
        try:
            async with turn.lock:
                if covered and (decision := covered()):
                    return decision
                return await self._ask(account, topic, *args, covered=covered, **kw)
        finally:
            turn.queued -= 1
            if not turn.queued:
                del self._turns[key]

    async def _ask(
        self,
        account: Account,
        topic: int,
        kind: str,
        title: str,
        fields: list[Field],
        image: Image | None = None,
        why: str = "",
        grant: str | None = None,
        security: list[dict] | None = None,
        plain_under: str = "",
        tab: object = None,
        covered: Callable[[], Decision | None] | None = None,
    ) -> Decision:
        p = Pending(
            new_card_id(account, self._pending),
            account,
            kind,
            title,
            fields,
            image,
            asyncio.get_running_loop().create_future(),
        )
        p.why, p.grant, p.security, p.topic, p.tab, p.covered = why, grant, security or [], topic, tab, covered
        p.plain_under = plain_under
        cards.open_card(account, p.id, topic, kind, title)
        self._pending[p.id] = p
        account.audit({"approval": p.id, "kind": kind, "title": title, "asked": [f.value for f in fields]})
        state = "stopped"
        try:
            await self.out.card(account, card(p))
            # A card waits until it's answered: the person answers when they check in.
            decision = await asyncio.shield(p.future)
            state = STATES[DECLINE] if not decision.approved else COVERED if not decision.asked else STATES[APPROVE]
        except asyncio.CancelledError:
            account.audit({"approval": p.id, "decision": "stopped"})
            raise
        finally:
            self._pending.pop(p.id, None)
            closed = cards.close(account, p.id, state)  # a tap closed it already: its state stands
            await asyncio.shield(self.out.state(account, p.id, closed["state"] if closed else state, topic))
        decision.card = p.id
        account.audit(
            {
                "approval": p.id,
                "decision": ("approved" if decision.asked else "covered") if decision.approved else decision.reason,
                "final": decision.values,
                **({"always": True} if decision.always else {}),
            }
        )
        return decision

    async def answer(self, account: Account, approval_id: str, decision: str) -> None:
        """A tap on a card: one of its answers. A tap on a card that isn't open gets its state again, in its own
        topic."""
        p = self._pending.get(approval_id)
        if p is None or p.account.address != account.address:
            await self._stale(account, approval_id)
            return
        if decision not in dict(p.answers):
            return
        cards.close(account, p.id, STATES[decision])
        if decision == DECLINE:
            self._resolve(p, Decision(False, reason="declined"))
        else:
            self._resolve(p, Decision(True, [f.value for f in p.fields], always=decision == ALWAYS))

    def recheck(self, account: Account) -> None:
        """What covers cards changed (Security: trust.WATCHERS; a host opened: tools.guard.WATCHERS): an open card
        whose action is now covered closes, and the action runs, as if its turn came now."""
        for p in self.pending(account.address):
            if p.covered and (decision := p.covered()):
                cards.close(account, p.id, COVERED)
                self._resolve(p, decision)

    async def _stale(self, account: Account, approval_id: str) -> None:
        card = cards.get(account, approval_id)
        if card is None:
            return  # no such card here: nothing to say, and nowhere to say it
        if card["state"] == cards.OPEN and not card.get("free"):  # its task is gone (a restart closes these at start)
            card = cards.close(account, approval_id, "stopped") or card
        await self.out.state(account, approval_id, card["state"], card.get("topic") or 0)

    async def reconcile(self, account: Account) -> int:
        """At start: a card still open belongs to a task that's gone (sha stopped, or was killed). Each is closed as
        stopped and its state published in its topic. Returns how many."""
        n = 0
        for c in cards.open_cards(account):
            if c["id"] in self._pending:
                continue
            closed = cards.close(account, c["id"], "stopped")
            if closed is not None:
                await self.out.state(account, c["id"], closed["state"], c.get("topic") or 0)
                n += 1
        return n

    @staticmethod
    def _resolve(p: Pending, decision: Decision) -> None:
        if not p.future.done():
            p.future.set_result(decision)
