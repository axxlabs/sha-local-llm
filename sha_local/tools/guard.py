# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Running actions through the gate.

The tools describe an action; this module asks the gate with what the task knows, writes trusted runs to the
audit, shows the card when the gate says so, and words the outcome the same way whatever happened: the model
never learns whether a card was shown and approved or skipped because of trust.

This is the only module that shows cards (`ask`): every tool reaches the person through it, so every card is
audited and declined the same way (no tool calls `approvals.ask` itself).

"Always allow for this topic": every action card has the tick. Ticked and approved, the same
action (searching, typing into that field of that site, an email to those people…, its `allow_key`) runs without
a card in that topic from then on, its wakeups included. It's one of the topic's grants (grants.py) and never lapses.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

from .. import lan
from ..accounts import Account
from ..approvals import MAX_VALUE, Decision, Field
from ..items import Image
from ..messages import DECLINED
from ..policy import addresses, chats
from ..policy.browser import open_action
from ..policy.chats import user_driven
from ..policy.gate import Action, Facts, Verdict, chat_key, decide, explain, site_key
from ..policy.urls import check_url, host_of, private_host
from . import trust
from .registry import ToolContext, ToolResult

STOPPED = "The user stopped this call, and the call did nothing."
USER_DECLINED = "The user declined this call."
NO_RETRY = "Do not make the same call again. Find another way, or stop."
PRIVATE_LINK = "private_link"
ACCOUNTS = "your accounts"
PRIVATE_HOST = "{host} opens only on the private side"


def facts(ctx: ToolContext) -> Facts:
    open_any = ctx.account is not None and trust.opens_any(ctx.account)
    return Facts(
        shown=ctx.task.seen_urls, opened=ctx.task.opened_hosts, private=ctx.task.private_urls, open_any=open_any
    )


def allow_key(action: Action) -> str:
    """What an "always" tick on this action's card covers: the same kind of action, to the same place or people."""
    if action.kind == "send" and action.site:  # a chat message: "always" only for the chat the page named
        who = action.chat
        if not who and chats.anyone(action.site):
            who = chats.ANYONE
        return f"message:{chat_key(action)}:{who}" if who else ""
    if user_driven(action.kind, action.site, action.what):  # typing on a chat site, but its search box: never
        return ""
    if action.kind == "send" and action.what in trust.EACH_TIME:  # each is its own decision (2026-11-27)
        return ""
    if action.kind == "send" and action.to:
        return f"{action.what}:{','.join(sorted(action.to))}"
    if action.kind == "send":  # to no one: only on the thing the card named, never the bare kind
        return f"{action.what}:on:{action.on}" if action.on else ""
    if action.kind == "search":
        return "search"
    if action.what == "search_box":
        return f"search_box:{site_key(action)}"
    if action.kind == "open" and action.what == "address":  # this address only, never its site
        return f"address:{addresses.canon(action.url)}"
    if action.kind in ("type", "other"):
        return f"{action.kind}:{site_key(action)}:{'\x1f'.join(sorted(action.named))}" if named_on(action) else ""
    return f"{action.kind}:{site_key(action)}" if action.site else action.kind


def named_on(action: Action) -> str:
    if not action.site or not action.named or not all(action.named):
        return ""
    return ", ".join(f"“{label}”" for label in action.named) + f" on {site_key(action)}"


def decided(action: Action, verdict: Verdict) -> Action:
    """The action as the gate decided it: an open of an address nothing showed is its own kind of open, with its
    own key and the trust a private write needs."""
    return replace(action, what="address") if verdict.why == "address" else action


def check(ctx: ToolContext, action: Action, tool: str, card: bool = False) -> Verdict:
    """The gate's verdict, then the person's choices: where it goes trusted enough in Security, or
    "always" in this topic, runs without asking. Every card that comes up is counted for Security, shown or not.
    A run because of trust or an "always" is audited (the tool and what it covers, never the values). `card`:
    the action always shows its card, whatever the trust and the grants (text a reader could not read). An address
    only the person's accounts showed shows its card too, until approved."""
    verdict = decide(action, facts(ctx))
    if verdict.why == "open_any" and ctx.account is not None:
        ctx.account.audit({"open_any": action.site or "", "tool": tool})
    if verdict.outcome != "card":
        return verdict
    action = decided(action, verdict)
    places = trust.dests(action)
    if ctx.account is not None and places:
        trust.seen(ctx.account, places)
    if card or verdict.why == PRIVATE_LINK:
        return verdict
    why = covered(ctx, allow_key(action), action, tool)
    return Verdict("run", why) if why else verdict


def covered(ctx: ToolContext, key: str, action: Action | None, tool: str) -> str:
    """Why an action that asks runs with no card: "trusted" (where it goes, in Security), "allowed" (an "always"
    of the topic), or "". Audited: the tool and what covers it, never the values."""
    places = trust.dests(action) if action is not None else []
    if ctx.account is not None and trust.trusted(ctx.account, places):
        why, by = "trusted", ",".join(d for d, _ in places)
    elif key and key in ctx.task.allowed:
        why, by = "allowed", key
    else:
        return ""
    if ctx.account is not None:
        ctx.account.audit({why: by, "tool": tool})
    return why


def remember(ctx: ToolContext, key: str) -> None:
    """The person ticked "always" on a card: its topic allows it, in this run and every later one, its wakeups and
    their items included. It never lapses. Written now, with the topic's other grants."""
    ctx.task.allowed.add(key)
    keep_grants(ctx)


def keep_grants(ctx: ToolContext) -> None:
    if ctx.task.topic and ctx.account is not None:
        from .. import grants

        grants.save(ctx.account, ctx.task.topic, ctx.task.grants)


def trust_people(account: Account, action: Action) -> None:
    from .. import actions

    for dest in trust.messaged(account, action):
        if trust.level(account, dest) == trust.ASK:
            actions.set_trust(account, dest, "message", via="approval")


def blocked(why: str) -> ToolResult:
    """An action the policy blocks: the same words wherever it's blocked."""
    return ToolResult(f"The safety policy of the code blocks this call: {why}.", error=True, why=f"Blocked: {why}")


def stopped(decision: Decision, then: str = "", declined: str = "") -> ToolResult:
    """A card the person said no to (or stopped): the same words for every kind of card. `declined`: what a
    card that isn't an action (a check the person does) says instead."""
    if declined:
        return ToolResult(declined, error=True, why=DECLINED)
    if decision.reason != "declined":
        return ToolResult(STOPPED, error=True, why=DECLINED)
    return ToolResult(f"{USER_DECLINED} {then or NO_RETRY}", error=True, why=DECLINED)


async def ask(
    ctx: ToolContext,
    kind: str,
    title: str,
    fields: list[Field],
    image: Image | None = None,
    then: str = "",
    why: str = "",
    declined: str = "",
    allow: str = "",
    allow_for: str = "",
    action: Action | None = None,
    tab: object = None,
    each_time: bool = False,
) -> tuple[Decision, ToolResult | None]:
    """Show a card. (decision, None) when approved; (decision, the result to return) when not. `why`: the gate's
    reason, for the card's (i) (policy.gate.explain); without it, the kind's own (approvals.KINDS). `allow`: the
    action's `allow_key`, for the card's "Always allow for this task" tick (none on a hand-over);
    `allow_for`: what it covers, named on the tick (a site). The cards of a topic show one at a time: when this
    one's turn comes, an "always" or a trust the person gave on a card before it covers it as it would have
    at the start, and it does not show. `each_time`: nothing covers it."""
    named = {"always_for": allow_for} if allow_for else {}

    def unasked() -> Decision | None:
        if each_time or not covered(ctx, allow, action, kind):
            return None
        return Decision(True, [f.value for f in fields], asked=False)

    decision = await ctx.approvals.ask(
        ctx.account, kind, title, fields, image, why=why, always=bool(allow), tab=tab, covered=unasked, **named
    )
    if decision.approved and decision.always and allow:
        remember(ctx, allow)
    if decision.approved and decision.asked and action is not None and ctx.account is not None:
        trust_people(ctx.account, action)
    return decision, (None if decision.approved else stopped(decision, then, declined))


NOT_READ = "Not read"


@dataclass(frozen=True)
class Outgoing:
    """One value for the gate, the card and the action: what a builder makes from a card's values.
    `to`: the addresses it goes to (None: no recipients). `unread`: text a reader could not read, never sent to,
    shown under "Not read", always a card. `values`: the card's values as built (recipients written from what was
    found); None keeps them. `data`: what the action uses."""

    to: tuple[str, ...] | None = None
    unread: tuple[str, ...] = ()
    values: tuple[str, ...] | None = None
    data: Any = None
    blind_copies: tuple[str, ...] = ()


Builder = Callable[[list[str]], "Outgoing | str"]  # a card's values -> the value, or why there is none


def _as_built(fields: list[Field], out: Outgoing) -> list[Field]:
    if out.values is None:
        return fields
    return [replace(f, value=v) for f, v in zip(fields, out.values, strict=True)]


async def send(
    ctx: ToolContext,
    kind: str,
    title: str,
    fields: list[Field],
    then: str = "",
    what: str = "",
    image: Image | None = None,
    build: Builder | None = None,
    card: bool = False,
    on: str = "",
    covers: str = "",
) -> tuple[Decision, ToolResult | None]:
    """Something that goes out in the person's name or changes what they keep (an email, an event, a
    change in Drive): a `send` for the gate, a card unless the person trusts that kind to those
    people in Security, or ticked "always" on one for the same kind and people in this task. `what`: the kind when
    not the card's, as changing an event.

    `build` makes the one value from the card's values: the gate reads it, the card shows it, the
    action uses it (`decision.built`); text it could not read is marked on the card, which then always shows.
    A builder that gives a string: nothing runs, and that is the result. `card`: the card shows whatever the trust
    and the grants (a file put where others see it). `on`: the one thing a send to no one changes, by
    id, which its "always" tick is for; `covers`: that thing as the tick names it."""
    out = build([f.value for f in fields]) if build else Outgoing()
    if isinstance(out, str):
        return Decision(False, reason="invalid"), ToolResult(out, error=True)
    fields = _as_built(fields, out)
    action = Action("send", what=what or kind, to=out.to, blind_copies=out.blind_copies, on=on)
    verdict = check(ctx, action, kind, card=card or bool(out.unread))
    if verdict.outcome == "block":
        return Decision(False, reason="blocked"), blocked(verdict.why)
    if verdict.outcome == "run":
        return Decision(True, [f.value for f in fields], built=out.data), None
    shown = fields + ([Field(NOT_READ, ", ".join(out.unread), "info")] if out.unread else [])
    allow = allow_key(action)
    named = covers if allow.startswith(f"{action.what}:on:") else ""
    decision, refused = await ask(
        ctx,
        kind,
        title,
        shown,
        image,
        then=then,
        allow=allow,
        allow_for=named,
        action=action,
        each_time=card or bool(out.unread),
    )
    if refused:
        return decision, refused
    decision.values = [f.value for f in fields]
    decision.built = out.data
    return decision, None


async def open_address(
    ctx: ToolContext, url: str, tool: str, later: bool = False, own: bool = False
) -> tuple[str, Verdict, ToolResult | None]:
    """Opening an address, in the browser, through the gate: the gate's verdict,
    and the result to return instead when it doesn't open. `later`: an address written now for a later run (a
    schedule's prompt): only one nothing showed asks now; a home page asks when it opens. `own`: the tool of a
    private host opens its own host."""
    if why := closed_here(ctx, url, own):
        return url, Verdict("block", why), blocked(why)
    action = open_action(url, lan.of(ctx.account))
    # Later, with "open any" on: no address card now; the schedule's own card shows every address
    if later and decide(action, facts(ctx)).why in ("open", "open_any"):
        return url, Verdict("run"), None
    verdict = check(ctx, action, tool)
    if verdict.outcome == "block":
        return url, verdict, blocked(verdict.why)
    if verdict.url:  # a bare address of a page shown with its query: the shown one opens
        return verdict.url, verdict, None
    if verdict.outcome == "refuse":
        return url, verdict, ToolResult(SEARCH_INSTEAD, error=True)
    if verdict.outcome == "card":
        if len(url) > MAX_VALUE:  # a card shows the whole address, or none
            return url, verdict, ToolResult(TOO_LONG, error=True)
        action = decided(action, verdict)
        if verdict.why == PRIVATE_LINK:
            source = ctx.task.private_urls.sources.get(addresses.key(url), ACCOUNTS)
            fields = [Field("Address", url, "info"), Field("Site", host_of(url), "info")]
            why = explain(PRIVATE_LINK, source=source)
            _, refused = await ask(ctx, "action", f"Open link from {source}?", fields, why=why)
            if not refused and isinstance(ctx.task.seen_urls, addresses.Seen):
                ctx.task.seen_urls.note(url)
                ctx.task.private_urls.forget(url)
                keep_grants(ctx)
            return url, verdict, refused
        title, fields = f"Open {site_key(action)}?", [Field("Address", url, "info")]
        why = explain(verdict.why, site_key(action))
        covers = THIS_ADDRESS if action.what == "address" else site_key(action)  # named on the tick
        _, refused = await ask(
            ctx, "action", title, fields, why=why, allow=allow_key(action), allow_for=covers, action=action
        )
        if refused:
            return url, verdict, refused
    return url, verdict, None


SEARCH_INSTEAD = "The address is not opened, because it is the results page of a search engine. Search with web_search."
TOO_LONG = f"The address is not opened, because it has more than {MAX_VALUE:,} characters."
THIS_ADDRESS = "this address"


async def hand_over(ctx: ToolContext, host: str) -> ToolResult | None:
    title, fields = f"sha needs you in the browser: {host}", [Field("Site", host, "info")]
    _, refused = await ask(ctx, "handover", title, fields, tab=ctx.browser)
    return refused


def closed_here(ctx: ToolContext, url: str, own: bool = False) -> str:
    from .. import blacklist

    if private_host(url) and not own:
        return PRIVATE_HOST.format(host=host_of(url))
    entry = blacklist.match(ctx.account, url)
    return blacklist.BLOCKED.format(entry=entry) if entry else ""


def opened(ctx: ToolContext, url: str) -> None:
    """An address that was opened (it ran, or the person approved it): its host counts as opened in the topic, so
    its home page doesn't ask again. The address itself is shown only if something showed it: then it
    is the newest. One the person approved with no tick asks again."""
    site, _ = check_url(url, lan.of(ctx.account))
    if site:
        ctx.task.opened_hosts.add(host_of(url))
    if isinstance(ctx.task.seen_urls, addresses.Seen) and addresses.key(url) in ctx.task.seen_urls:
        ctx.task.seen_urls.note(url)
