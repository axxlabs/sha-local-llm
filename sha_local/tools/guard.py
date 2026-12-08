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

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import urlsplit

from ..approvals import MAX_VALUE, Decision, Field
from ..items import Image
from ..messages import DECLINED
from ..policy import addresses, chats
from ..policy.browser import open_action
from ..policy.chats import user_driven
from ..policy.gate import Action, Facts, Verdict, decide, explain
from ..policy.urls import check_url, host_of
from . import trust
from .registry import MAIL, ToolContext, ToolResult

STOPPED = "This wasn't done: the user stopped it."
STOPPED_FOR_MESSAGE = "This wasn't done: the user didn't allow it."
MESSAGE_FOLLOWS = "They sent a new message instead: read it before you go on."


def facts(ctx: ToolContext) -> Facts:
    open_any = ctx.account is not None and trust.opens_any(ctx.account)
    return Facts(shown=ctx.task.seen_urls, opened=ctx.task.opened_hosts, mail=ctx.task.mail_urls, open_any=open_any)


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
    if action.kind == "open" and action.what == "address":  # this address only, never its site
        return f"address:{addresses.canon(action.url)}"
    return f"{action.kind}:{action.site}" if action.site else action.kind


def decided(action: Action, verdict: Verdict) -> Action:
    """The action as the gate decided it: an open of an address nothing showed is its own kind of open, with its
    own key and the trust a private write needs."""
    return replace(action, what="address") if verdict.why == "address" else action


def check(ctx: ToolContext, action: Action, tool: str, card: bool = False) -> Verdict:
    """The gate's verdict, then the person's choices: where it goes trusted enough in Security (SPEC §5.7), or
    "always" in this topic, runs without asking. Every card that comes up is counted for Security, shown or not.
    A run because of trust or an "always" is audited (the tool and what it covers, never the values). `card`:
    the action always shows its card, whatever the trust and the grants (text a reader could not read). An address
    only an email showed always shows its card too (SPEC §5.2)."""
    verdict = decide(action, facts(ctx))
    if verdict.why == "open_any" and ctx.account is not None:
        ctx.account.audit({"open_any": action.site or "", "tool": tool})
    if verdict.outcome != "card":
        return verdict
    action = decided(action, verdict)
    places = trust.dests(action)
    if ctx.account is not None and places:
        trust.seen(ctx.account, places)
    if card or verdict.why == MAIL:
        return verdict
    key = allow_key(action)
    if ctx.account is not None and trust.trusted(ctx.account, places):
        verdict, covered = Verdict("run", "trusted"), ",".join(d for d, _ in places)
    elif key and key in ctx.task.allowed:
        verdict, covered = Verdict("run", "allowed"), key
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
    return ToolResult(f"Blocked by sha's safety policy: {why}.", error=True, why=f"Blocked: {why}")


def stopped(decision: Decision, then: str = "", declined: str = "") -> ToolResult:
    """A card the person said no to (or stopped): the same words for every kind of card. `declined`: what a
    card that isn't an action (a check the person does) says instead."""
    if decision.reason == "message":  # they wrote instead of answering: their message comes next
        return ToolResult(f"{declined or STOPPED_FOR_MESSAGE} {MESSAGE_FOLLOWS}", error=True, why=DECLINED)
    if declined:
        text = declined + (f" They said: “{decision.note}”. Follow that." if decision.note else "")
        return ToolResult(text, error=True, why=DECLINED)
    text = STOPPED
    if decision.note:
        text += f" They said: “{decision.note}”. Follow that."
    else:
        text += " " + (then or "Don't retry it unchanged; ask them how they'd like to go on.")
    return ToolResult(text, error=True, why=DECLINED)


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
    keep: bool = True,
) -> tuple[Decision, ToolResult | None]:
    """Show a card. (decision, None) when approved; (decision, the result to return) when not. `why`: the gate's
    reason, for the card's (i) (policy.gate.explain); without it, the kind's own (approvals.KINDS). `allow`: the
    action's `allow_key`, for the card's "Always allow for this task" tick (none on cards the person fills in:
    a sign-in, a human check); `allow_for`: what it covers, named on the tick (a site). `keep=False`: the caller
    keeps the grant itself, from the values the card was approved with (send)."""
    named = {"always_for": allow_for} if allow_for else {}
    decision = await ctx.approvals.ask(ctx.account, kind, title, fields, image, why=why, always=bool(allow), **named)
    if decision.approved and decision.always and allow and keep:
        remember(ctx, allow)
    return decision, (None if decision.approved else stopped(decision, then, declined))


NOT_READ = "Not read"


@dataclass(frozen=True)
class Outgoing:
    """One value for the gate, the card and the action (SPEC §5.1.11): what a builder makes from a card's values.
    `to`: the addresses it goes to (None: no recipients). `unread`: text a reader could not read, never sent to,
    shown under "Not read", always a card. `values`: the card's values as built (recipients written from what was
    found); None keeps them. `data`: what the action uses."""

    to: tuple[str, ...] | None = None
    unread: tuple[str, ...] = ()
    values: tuple[str, ...] | None = None
    data: Any = None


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
) -> tuple[Decision, ToolResult | None]:
    """Something that goes out in the person's name or changes what they keep (an email, an event, a memory, a
    change in Drive): a `send` for the gate (SPEC §5.2.17-23), a card unless the person trusts that kind to those
    people in Security, or ticked "always" on one for the same kind and people in this task. `what`: the kind when
    not the card's, as changing an event.

    `build` makes the one value from the card's values (SPEC §5.1.11): the gate reads it, the card shows it, the
    action uses it (`decision.built`). After the card it runs again on the final values; the "always" key comes
    from that, and text it could not read brings the card back, marked (SPEC §5.1.12, §5.2.54). A builder that
    gives a string: nothing runs, and that is the result."""
    out = build([f.value for f in fields]) if build else Outgoing()
    if isinstance(out, str):
        return Decision(False, reason="invalid"), ToolResult(out, error=True)
    fields = _as_built(fields, out)
    action = Action("send", what=what or kind, to=out.to)
    verdict = check(ctx, action, kind, card=bool(out.unread))
    if verdict.outcome == "block":
        return Decision(False, reason="blocked"), blocked(verdict.why)
    if verdict.outcome == "run":
        return Decision(True, [f.value for f in fields], built=out.data), None
    while True:
        shown = fields + ([Field(NOT_READ, ", ".join(out.unread), "info")] if out.unread else [])
        decision, refused = await ask(ctx, kind, title, shown, image, then=then, allow=allow_key(action), keep=False)
        if refused:
            return decision, refused
        if build is None:  # nothing to build again: the values as answered
            if decision.always and (key := allow_key(action)):
                remember(ctx, key)
            return decision, None
        final = [decision.values[i] if i < len(decision.values) else f.value for i, f in enumerate(fields)]
        out = build(final)
        if isinstance(out, str):
            return Decision(False, reason="invalid"), ToolResult(out, error=True)
        action = Action("send", what=what or kind, to=out.to)
        fields = _as_built([replace(f, value=v) for f, v in zip(fields, final, strict=True)], out)
        if out.unread:  # the edit left text the reader could not read: the card again, with it marked
            continue
        if decision.always and (key := allow_key(action)):
            remember(ctx, key)
        decision.values = [f.value for f in fields]
        decision.built = out.data
        return decision, None


async def open_address(
    ctx: ToolContext, url: str, tool: str, later: bool = False
) -> tuple[str, Verdict, ToolResult | None]:
    """Opening an address, in the browser or by fetch_url, through the gate (SPEC §5.2.24-32): the gate's verdict,
    and the result to return instead when it doesn't open. `later`: an address written now for a later run (a
    schedule's prompt): only one nothing showed asks now; a home page asks when it opens."""
    url = ctx.task.short_urls.get(url, url)  # copied from the view, shortened: the address the page had
    action = open_action(url)
    # Later, with "open any" on: no address card now; the schedule's own card shows every address (SPEC §5.2.66)
    if later and decide(action, facts(ctx)).why in ("open", "open_any"):
        return url, Verdict("run"), None
    verdict = check(ctx, action, tool)
    if verdict.outcome == "block":
        return url, verdict, blocked(verdict.why)
    if verdict.url:  # a bare address of a page shown with its query: the shown one opens (SPEC §5.2.24-32)
        return verdict.url, verdict, None
    if verdict.outcome == "refuse":
        return url, verdict, ToolResult(SEARCH_INSTEAD, error=True)
    if verdict.outcome == "card":
        if len(url) > MAX_VALUE:  # a card shows the whole address, or none
            return url, verdict, ToolResult(TOO_LONG, error=True)
        action = decided(action, verdict)
        if verdict.why == MAIL:  # no tick: a link from an email asks every time
            fields = [Field("Address", url, "info"), Field("Site", urlsplit(url).hostname or "", "info")]
            why = explain(MAIL, action.site)
            _, refused = await ask(ctx, "action", FROM_MAIL, fields, why=why)
            return url, verdict, refused
        title, fields = f"Open {action.site}?", [Field("Address", url, "info")]
        why = explain(verdict.why, action.site)
        covers = THIS_ADDRESS if action.what == "address" else action.site  # named on the tick
        _, refused = await ask(ctx, "action", title, fields, why=why, allow=allow_key(action), allow_for=covers)
        if refused:
            return url, verdict, refused
    return url, verdict, None


FROM_MAIL = "Open link from email?"
SEARCH_INSTEAD = "Not opened: that's a search engine's results page. Search with web_search instead."
TOO_LONG = f"Not opened: address over {MAX_VALUE:,} characters."
THIS_ADDRESS = "this address"


def opened(ctx: ToolContext, url: str) -> None:
    """An address that was opened (it ran, or the person approved it): its host counts as opened in the topic, so
    its home page doesn't ask again (SPEC §5.2). The address itself is shown only if something showed it: then it
    is the newest. One the person approved with no tick asks again."""
    site, _ = check_url(url)
    if site:
        ctx.task.opened_hosts.add(host_of(url))
    if isinstance(ctx.task.seen_urls, addresses.Seen) and addresses.key(url) in ctx.task.seen_urls:
        ctx.task.seen_urls.note(url)
