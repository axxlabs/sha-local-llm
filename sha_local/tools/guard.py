# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""Running actions through the gate (SPEC §5.1, §5.2).

The tools describe an action; this module asks the gate with what the task knows, writes trusted runs to the
audit, shows the card when the gate says so, and words the outcome the same way whatever happened: the model
never learns whether a card was shown, approved as it was, edited, or skipped because of trust.

This is the only module that shows cards (`ask`): every tool reaches the person through it, so every card is
audited and declined the same way (tests check no tool calls `approvals.ask` itself).

"Always allow for this topic" (SPEC §4.1, §5.3): every action card has the tick. Ticked and approved, the same
action (searching, typing on that site, an email to those people…, its `allow_key`) runs without a card in that
topic from then on, its wakeups included. It's one of the topic's grants (grants.py) and never lapses.
"""

from __future__ import annotations

from ..approvals import Decision, Field
from ..items import Image
from ..policy import addresses, chats
from ..policy.browser import open_action
from ..policy.chats import user_driven
from ..policy.gate import Action, Facts, Verdict, decide, explain
from ..policy.urls import check_url, host_of
from . import trust
from .registry import ToolContext, ToolResult

STOPPED = "This wasn't done: the user stopped it."
STOPPED_FOR_MESSAGE = "This wasn't done: the user didn't allow it."
MESSAGE_FOLLOWS = "They sent a new message instead: read it before you go on."


def facts(ctx: ToolContext) -> Facts:
    return Facts(shown=ctx.task.seen_urls, opened=ctx.task.opened_hosts)


def allow_key(action: Action) -> str:
    """What an "always" tick on this action's card covers: the same kind of action, to the same place or people."""
    if action.kind == "send" and action.site:  # a chat message: "always" only for the chat the page named
        who = f"{action.chat}#{action.chat_id}" if action.chat_id else action.chat
        if not who and chats.anyone(action.site):
            who = chats.ANYONE
        return f"message:{action.site}:{who}" if who else ""
    if user_driven(action.kind, action.site, action.what):  # typing on a chat site, but its search box: never
        return ""
    if action.kind == "send" and action.what == "task":  # each deferral is its own decision (2026-11-27)
        return ""
    if action.kind == "send":
        return f"{action.what}:{','.join(sorted(action.to))}" if action.to else action.what
    if action.kind == "search":
        return "search"
    if action.what == "search_box":
        return f"search_box:{action.site}"
    return f"{action.kind}:{action.site}" if action.site else action.kind


def check(ctx: ToolContext, action: Action, tool: str) -> Verdict:
    """The gate's verdict, then the person's choices: where it goes trusted enough in Security (SPEC §5.7), or
    "always" in this topic, runs without asking. Every card that comes up is counted for Security, shown or not.
    A run because of trust or an "always" is audited (the tool and what it covers, never the values)."""
    verdict = decide(action, facts(ctx))
    if verdict.outcome != "card":
        return verdict
    places = trust.dests(action)
    if ctx.account is not None and places:
        trust.seen(ctx.account, places)
    key = allow_key(action)
    if ctx.account is not None and trust.trusted(ctx.account, places):
        verdict, covered = Verdict("run", "trusted"), ",".join(d for d, _ in places)
    elif key and key in ctx.task.allowed:
        verdict, covered = Verdict("run", "allowed"), key
    elif (
        ctx.account is not None
        and verdict.why == "open"
        and addresses.plain_home(action.url)
        and trust.opens_any(ctx.account)
    ):
        verdict, covered = Verdict("run", "open_any"), action.site or ""
    else:
        return verdict
    if ctx.account is not None:
        ctx.account.audit({verdict.why: covered, "tool": tool})
    return verdict


def remember(ctx: ToolContext, key: str) -> None:
    """The person ticked "always" on a card: its topic allows it, in this run and every later one, its wakeups and
    their items included. It never lapses (SPEC §4.1, §5.3). Written now, with the topic's other grants."""
    ctx.task.allowed.add(key)
    if ctx.task.topic and ctx.account is not None:
        from .. import grants

        grants.save(ctx.account, ctx.task.topic, ctx.task.grants)


def blocked(why: str) -> ToolResult:
    """An action the policy blocks: the same words wherever it's blocked."""
    return ToolResult(f"Blocked by sha's safety policy: {why}.", error=True)


def stopped(decision: Decision, then: str = "", declined: str = "") -> ToolResult:
    """A card the person said no to (or stopped): the same words for every kind of card. `declined`: what a
    card that isn't an action (a check the person does) says instead."""
    if decision.reason == "message":  # they wrote instead of answering: their message comes next
        return ToolResult(f"{declined or STOPPED_FOR_MESSAGE} {MESSAGE_FOLLOWS}", error=True)
    if declined:
        text = declined + (f" They said: “{decision.note}”. Follow that." if decision.note else "")
        return ToolResult(text, error=True)
    text = STOPPED
    if decision.note:
        text += f" They said: “{decision.note}”. Follow that."
    else:
        text += " " + (then or "Don't retry it unchanged; ask them how they'd like to go on.")
    return ToolResult(text, error=True)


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
) -> tuple[Decision, ToolResult | None]:
    """Show a card. (decision, None) when approved; (decision, the result to return) when not. `why`: the gate's
    reason, for the card's (i) (policy.gate.explain); without it, the kind's own (approvals.KINDS). `allow`: the
    action's `allow_key`, for the card's "Always allow for this task" tick (none on cards the person fills in:
    a sign-in, a human check); `allow_for`: what it covers, named on the tick (a site)."""
    named = {"always_for": allow_for} if allow_for else {}
    decision = await ctx.approvals.ask(ctx.account, kind, title, fields, image, why=why, always=bool(allow), **named)
    if decision.approved and decision.always and allow:
        remember(ctx, allow)
    return decision, (None if decision.approved else stopped(decision, then, declined))


async def send(
    ctx: ToolContext,
    kind: str,
    title: str,
    fields: list[Field],
    then: str = "",
    to: list[str] | None = None,
    what: str = "",
    image: Image | None = None,
) -> tuple[Decision, ToolResult | None]:
    """Something that goes out in the person's name or changes what they keep (an email, an event, a memory, a
    change in Drive): a `send` for the gate (SPEC §5.2 rule 2), a card unless the person trusts that kind to those
    people in Security, or ticked "always" on one for the same kind and people in this task (`to`: the
    addresses; `what`: the kind when not the card's, as changing an event). Then it runs as it is."""
    action = Action("send", what=what or kind, to=None if to is None else tuple(to))
    verdict = check(ctx, action, kind)
    if verdict.outcome == "block":
        return Decision(False, reason="blocked"), blocked(verdict.why)
    if verdict.outcome == "run":
        return Decision(True, [f.value for f in fields]), None
    return await ask(ctx, kind, title, fields, image, then=then, allow=allow_key(action))


async def open_address(ctx: ToolContext, url: str, tool: str) -> tuple[str, Verdict, ToolResult | None]:
    """Opening an address, in the browser or by fetch_url, through the gate (SPEC §5.2 rule 7): the gate's verdict,
    and the result to return instead when it doesn't open."""
    url = ctx.task.short_urls.get(url, url)  # copied from the view, shortened: the address the page had
    action = open_action(url)
    verdict = check(ctx, action, tool)
    if verdict.outcome == "block":
        return url, verdict, blocked(verdict.why)
    if verdict.url:  # a bare address of a page shown with its query: the shown one opens (SPEC §5.2 rule 7)
        return verdict.url, verdict, None
    if verdict.outcome == "refuse":
        return url, verdict, ToolResult(made_up(url) if verdict.why == "made_up" else SEARCH_INSTEAD, error=True)
    if verdict.outcome == "card":
        title, fields = f"Open {action.site}?", [Field("Address", url, "info")]
        why = explain(verdict.why, action.site)
        allow = allow_key(action)  # the site, for the rest of the topic
        _, refused = await ask(ctx, "action", title, fields, why=why, allow=allow, allow_for=action.site)
        if refused:
            return url, verdict, refused
    return url, verdict, None


SEARCH_INSTEAD = "Not opened: that's a search engine's results page. Search with web_search instead."


def made_up(url: str) -> str:
    home = addresses.home(url)
    return (
        f"URL blocked: {url} wasn't seen previously. Please navigate: open a link on a page you read by its ref "
        f"(e12), or the site's home page, {home}, and its links."
    )


def opened(ctx: ToolContext, url: str) -> None:
    """An address that was opened (it ran, or the person approved it): its site counts as opened in the topic and
    the address as shown, so neither asks again (SPEC §5.2)."""
    site, _ = check_url(url)
    if site:
        ctx.task.opened_hosts.add(host_of(url))
    if isinstance(ctx.task.seen_urls, addresses.Seen):
        ctx.task.seen_urls.note(url)
    elif k := addresses.key(url):
        ctx.task.seen_urls.add(k)
