# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Running actions through the gate.

The tools describe an action; `check` is the one place that says whether it runs, shows a card or is blocked:
the gate's rule (policy.gate.decide), then what covers its card (`Cover`: the trust of where it goes, a grant of
the topic, a switch of Security). The same `Cover` fills the card: its "always" answer, the Security items on it
and the level each needs. The model never learns whether a card was shown and approved or skipped.

This is the only module that shows cards (`ask`): every tool reaches the person through it, so every card is
audited and declined the same way (no tool calls `approvals.ask` itself). A card is decided again in full when
its turn comes and each time Security or the topic's opened hosts change (`Ruling.again`).

"Always": the answer of a card whose action a grant can cover. The same action (searching, typing into that field
of that site, an email to those people…, its `allow_key`) then runs without a card in that topic, its wakeups
included. It's one of the topic's grants (grants.py) and never lapses.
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
from ..policy.gate import Action, Facts, Outcome, chat_key, decide, explain, site_key
from ..policy.urls import check_url, host_of, private_host
from . import trust
from .registry import CALLED, ToolContext, ToolResult

STOPPED = "The user stopped this call, and the call did nothing."
USER_DECLINED = "The user declined this call."
NO_RETRY = "Do not make the same call again. Find another way, or stop."
PRIVATE_LINK = "private_link"
ACCOUNTS = "your accounts"
PRIVATE_HOST = "{host} opens only on the private side"
THIS_ADDRESS = "this address only"
THIS_CHAT = "this chat"
THESE_PEOPLE = "these people"
OPEN_ANY, MESSAGE, SCHEDULE = trust.SWITCHES


@dataclass(frozen=True)
class Cover:
    """What lets an action run with no card: every place at the level it needs, or the grant, or the switch.
    Empty: nothing does, and the card shows every time."""

    places: tuple[tuple[str, str], ...] = ()  # Security's rows, each with the level the action needs there
    key: str = ""  # the topic's grant (`allow_key`)
    names: str = ""  # what the grant covers, as the card names it
    switch: str = ""  # a switch of Security
    about: str | int = ""  # what the audit says the switch covered
    raises: bool = False  # an approval raises its people while Security's switch is on: the card has that switch

    def security(self) -> list[dict]:
        """The Security items on the card: each place with the level that clears it, then the switch that does."""
        places = [{"dest": dest, "need": need} for dest, need in self.places]
        return places + ([{"switch": self.switch}] if self.switch else [])


NOTHING = Cover()


@dataclass(frozen=True)
class Ruling:
    """What `check` decided. run: `why` is what covered it, "" when the gate's rule ran it. card: `why` is the
    rule that asked (policy.gate.WHY) and `cover` what would have let it run. block: the reason. refuse: an
    address it may not open."""

    outcome: Outcome
    why: str = ""
    url: str = ""  # run: the shown address to open instead of the one asked for
    cover: Cover = NOTHING
    action: Action | None = None  # card: the action as the gate decided it
    again: Callable[[], Ruling] | None = None  # card: the same decision, made now


def facts(ctx: ToolContext) -> Facts:
    return Facts(shown=ctx.task.seen_urls, opened=ctx.task.opened_hosts, private=ctx.task.private_urls)


def allow_key(action: Action) -> str:
    """What an "always" on this action's card covers: the same kind of action, to the same place or people."""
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


def granted(action: Action, key: str, thing: str) -> str:
    """What the grant `key` covers, as the card names it. `thing`: the one thing a send to no one changes."""
    if action.kind == "send" and action.what == "post":
        return f"public posts on {site_key(action)}"
    if action.kind == "send" and action.site:
        return f"anyone on {chat_key(action)}" if key.endswith(":" + chats.ANYONE) else THIS_CHAT
    if action.kind == "send":
        return THESE_PEOPLE if action.to else thing
    if action.kind == "search":
        return ""
    if action.kind == "open" and action.what == "address":
        return THIS_ADDRESS
    return named_on(action) if action.kind in ("type", "other") and action.what != "search_box" else site_key(action)


def cover_of(ctx: ToolContext, action: Action, thing: str = "") -> Cover:
    """The one description of what covers an action's card."""
    key = allow_key(action)
    switch, about = "", ""
    home = action.kind == "open" and action.what != "address" and action.host == action.site
    if home and len(action.url) <= MAX_VALUE:  # a site's own home page, no host labels before the site but "www."
        switch, about = OPEN_ANY, action.site
    if action.kind == "send" and action.what == "task" and ctx.task.attended and not ctx.task.read_outside:
        switch, about = SCHEDULE, ctx.task.topic
    return Cover(
        tuple(trust.dests(action)), key, granted(action, key, thing), switch, about, bool(trust.people(action))
    )


def covered(ctx: ToolContext, cover: Cover, tool: str) -> str:
    """Why an action that asks runs with no card: the switch's name, "trusted" (where it goes, in Security),
    "allowed" (an "always" of the topic), or "". Audited: the tool and what covers it, never the values."""
    account = ctx.account
    if account is not None and cover.switch and trust.switches(account)[cover.switch]:
        why, by = cover.switch, cover.about
    elif account is not None and trust.trusted(account, list(cover.places)):
        why, by = "trusted", ",".join(d for d, _ in cover.places)
    elif cover.key and cover.key in ctx.task.allowed:
        why, by = "allowed", cover.key
    else:
        return ""
    if account is not None:
        account.audit({why: by, "tool": tool})
    return why


def decided(action: Action, why: str) -> Action:
    """The action as the gate decided it: an open of an address nothing showed is its own kind of open, with its
    own key and the trust a private write needs."""
    return replace(action, what="address") if why == "address" else action


def check(ctx: ToolContext, action: Action, tool: str, each_time: bool = False, thing: str = "") -> Ruling:
    """The one place that decides. Every card that comes up is counted for Security, shown or not; a switch that
    covers a card leaves no count. `each_time`: the card shows whatever the trust, the grants and the switches
    (text a reader could not read, a field with no label, a file others see). An address only the person's
    accounts showed shows its card too, until approved. `thing`: the one thing a send to no one changes, as the
    card names it."""

    def rule(count: bool) -> Ruling:
        verdict = decide(action, facts(ctx))
        if verdict.outcome != "card":
            return Ruling(verdict.outcome, verdict.why, verdict.url)
        asked = decided(action, verdict.why)
        fixed = each_time or verdict.why == PRIVATE_LINK
        cover = NOTHING if fixed else cover_of(ctx, asked, thing)
        by = covered(ctx, cover, tool)
        if count and by not in trust.SWITCHES and ctx.account is not None and (places := trust.dests(asked)):
            trust.seen(ctx.account, places)
        return Ruling("run", by) if by else Ruling("card", verdict.why, cover=cover, action=asked, again=again)

    def again() -> Ruling:
        return rule(count=False)

    return rule(count=True)


def check_grant(ctx: ToolContext, key: str) -> Ruling:
    """A card only a grant of the topic covers (no rule of the gate, no place in Security)."""
    cover = Cover(key=key)

    def rule() -> Ruling:
        by = covered(ctx, cover, tool)
        return Ruling("run", by) if by else Ruling("card", cover=cover, again=rule)

    tool = CALLED.get()
    return rule()


def remember(ctx: ToolContext, key: str) -> None:
    """The person answered "always" on a card: its topic allows it, in this run and every later one, its wakeups
    and their items included. It never lapses. Written now, with the topic's other grants."""
    ctx.task.allowed.add(key)
    keep_grants(ctx)


def keep_grants(ctx: ToolContext) -> None:
    if ctx.task.topic and ctx.account is not None:
        from .. import grants

        grants.save(ctx.account, ctx.task.topic, ctx.task.grants)


def raise_people(account: Account, action: Action) -> list[str]:
    """An approved message with Security's switch on: each of its people who asked gets the level Message."""
    from .. import actions

    if not trust.switches(account)[MESSAGE]:
        return []
    asking = [dest for dest in trust.people(action) if trust.level(account, dest) == trust.ASK]
    return [dest for dest in asking if actions.set_trust(account, dest, "message", via="approval")]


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
    ruling: Ruling | None = None,
    image: Image | None = None,
    then: str = "",
    why: str = "",
    declined: str = "",
    tab: object = None,
) -> tuple[Decision, ToolResult | None]:
    """Show a card. (decision, None) when approved; (decision, the result to return) when not. `ruling`: what
    `check` decided: its cover gives the card its "always" answer and its Security items, its rule the (i) when
    the kind has no reason of its own, and it is decided again when the card's turn comes and while it is open:
    covered then, the card does not show, or closes. Without one, nothing covers the card. `why`: the (i), said
    by the caller."""
    ruling = ruling or Ruling("card")
    cover, action = ruling.cover, ruling.action
    security = cover.security()

    def unasked() -> Decision | None:
        now = ruling.again() if ruling.again else ruling
        return Decision(True, [f.value for f in fields], asked=False) if now.outcome == "run" and not now.url else None

    decision = await ctx.approvals.ask(
        ctx.account,
        kind,
        title,
        fields,
        image,
        why=why or explain(ruling.why, site_key(action) if action else "", security=security),
        grant=cover.names if cover.key else None,
        security=security,
        plain_under=MESSAGE if cover.raises else "",
        tab=tab,
        covered=unasked,
    )
    if decision.approved and decision.asked:
        raised = raise_people(ctx.account, action) if action is not None and ctx.account is not None else []
        if decision.always and cover.key and not raised:
            remember(ctx, cover.key)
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
    change in Drive): a `send` for the gate, a card unless something covers it (`check`). `what`: the kind when
    not the card's, as changing an event.

    `build` makes the one value from the card's values: the gate reads it, the card shows it, the
    action uses it (`decision.built`); text it could not read is marked on the card, which then always shows.
    A builder that gives a string: nothing runs, and that is the result. `card`: the card shows every time (a
    file put where others see it). `on`: the one thing a send to no one changes and leaves for a later call, by
    id, which its "always" is for; an action that takes its thing away (a deletion, a move to the trash) has none,
    so no key and no "always". `covers`: that thing as the card names it. `decision.asked` is False when it ran
    with no card."""
    out = build([f.value for f in fields]) if build else Outgoing()
    if isinstance(out, str):
        return Decision(False, reason="invalid"), ToolResult(out, error=True)
    fields = _as_built(fields, out)
    action = Action("send", what=what or kind, to=out.to, blind_copies=out.blind_copies, on=on)
    ruling = check(ctx, action, CALLED.get(), each_time=card or bool(out.unread), thing=covers)
    if ruling.outcome == "block":
        return Decision(False, reason="blocked"), blocked(ruling.why)
    if ruling.outcome == "run":
        return Decision(True, [f.value for f in fields], built=out.data, asked=False), None
    shown = fields + ([Field(NOT_READ, ", ".join(out.unread), "info")] if out.unread else [])
    decision, refused = await ask(ctx, kind, title, shown, ruling, image, then=then)
    if refused:
        return decision, refused
    decision.values = [f.value for f in fields]
    decision.built = out.data
    return decision, None


async def open_address(
    ctx: ToolContext, url: str, tool: str, later: bool = False, own: bool = False
) -> tuple[str, Ruling, ToolResult | None]:
    """Opening an address, in the browser, through the gate: what `check` decided,
    and the result to return instead when it doesn't open. `later`: an address written now for a later run (a
    schedule's prompt): only one nothing showed asks now; a home page asks when it opens. `own`: the tool of a
    private host opens its own host."""
    if why := closed_here(ctx, url, own):
        return url, Ruling("block", why), blocked(why)
    action = open_action(url, lan.of(ctx.account))
    if later and decide(action, facts(ctx)).why == "open":
        return url, Ruling("run"), None
    ruling = check(ctx, action, tool)
    if ruling.outcome == "block":
        return url, ruling, blocked(ruling.why)
    if ruling.url:  # a bare address of a page shown with its query: the shown one opens
        return ruling.url, ruling, None
    if ruling.outcome == "refuse":
        return url, ruling, ToolResult(SEARCH_INSTEAD, error=True)
    if ruling.outcome == "card":
        if len(url) > MAX_VALUE:  # a card shows the whole address, or none
            return url, ruling, ToolResult(TOO_LONG, error=True)
        if ruling.why == PRIVATE_LINK:
            source = ctx.task.private_urls.sources.get(addresses.key(url), ACCOUNTS)
            fields = [Field("Address", url, "info"), Field("Site", host_of(url), "info")]
            why = explain(PRIVATE_LINK, source=source)
            _, refused = await ask(ctx, "action", f"Open link from {source}?", fields, ruling, why=why)
            if not refused and isinstance(ctx.task.seen_urls, addresses.Seen):
                ctx.task.seen_urls.note(url)
                ctx.task.private_urls.forget(url)
                keep_grants(ctx)
            return url, ruling, refused
        title = OPEN_ADDRESS if ruling.action.what == "address" else OPEN_SITE
        _, refused = await ask(ctx, "action", title, [Field("Address", url, "info")], ruling)
        if refused:
            return url, ruling, refused
    return url, ruling, None


SEARCH_INSTEAD = "The address is not opened, because it is the results page of a search engine. Search with web_search."
TOO_LONG = f"The address is not opened, because it has more than {MAX_VALUE:,} characters."
OPEN_SITE, OPEN_ADDRESS = "Open this site?", "Open this address?"
HAND_OVER = "sha needs you in the browser"
HAND_OVER_DECLINED = "{host} needed the user in the browser, and the user declined"


async def hand_over(ctx: ToolContext, host: str) -> ToolResult | None:
    said = HAND_OVER_DECLINED.format(host=host)
    _, refused = await ask(ctx, "handover", HAND_OVER, [Field("Site", host, "info")], tab=ctx.browser, declined=said)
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
    if ctx.account is not None:
        for watcher in WATCHERS:
            watcher(ctx.account)


# Told of each address opened: a card on screen for a home page of a host now opened closes (Approvals.recheck).
WATCHERS: list[Callable[[Account], None]] = []
