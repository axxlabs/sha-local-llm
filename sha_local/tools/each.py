# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Sub-tasks (SPEC §3.3.32-44): `for_each`, the same work on each item of a list, each in a run of its own;
`web`, `private_read` and `private_write`, one mission in a run of its own: the web agent, on the open web; the private
reader, which reads the user's own accounts; the private writer, which sends and changes in them. No run has two of
them: text goes from one to another only in a mission the topic wrote.

A request that reads ten orders in its own context holds ten orders' pages, and runs out of window or of steps
before the last. Here each item is a sub-task: the same system prompt and tools (less those it can't use), then
the instruction and that one item, none of the topic's log and none of the other items' pages. The agent runs them
one after another (`ToolContext.each`, agent.py), each with its own step limit, under the parent's rules (the
same approvals, addresses shown, "always allow" and record), and gives back each item's result whole, asked to
be short (`ITEM_CHARS`). The tool only checks the call. An item has the side of the run that called `for_each`; an
agent's tool given a list of missions runs each as an item on its own side, its brief only its own mission.

An agent is the same run without the list (`agent._child` runs both): one mission, a longer result asked for
(`AGENT_CHARS`). `delegate` is an agent on the caller's own side. Sub-tasks nest to any depth: a sub-task has the
sub-task tools of its side and the step limit of its kind.
"""

from __future__ import annotations

from functools import partial

from ..policy import addresses
from . import human
from .registry import (
    AGENTS,
    NOT_A_PARAMETER,
    PRIVATE_READ,
    PRIVATE_WRITE,
    TOPIC,
    WEB,
    Registry,
    Tool,
    ToolContext,
    ToolResult,
    params,
    string,
)

NAME = "for_each"
MAX_ITEMS = 20  # a call's items, one after another
ITEM_CHARS = 1_500  # of one item's result: twenty fit in less than two pages
AGENT_TOOLS = {WEB: "web", PRIVATE_READ: "private_read", PRIVATE_WRITE: "private_write"}
AGENT_CHARS = 4_000  # of its result: about a thousand tokens
DELEGATE = "delegate"
MISSION_MISSING = "mission: missing. One mission, or a list of missions."
MISSION_FORM = "mission: one mission, or a list of missions, each non-empty text."
DELEGATE_MISSING = "mission: missing. One mission."
DELEGATE_FORM = "mission: one mission, as text."


def checked_items(items, ctx: ToolContext) -> list[str] | ToolResult:
    if isinstance(items, str):  # a list written as lines
        items = [line for line in items.splitlines() if line.strip()]
    if not isinstance(items, list) or not items:
        return ToolResult("items: a list, one item each.", error=True)
    items = [" ".join(str(i).split()) for i in items if str(i).strip()]
    if len(items) > MAX_ITEMS:
        return ToolResult(f"{len(items)} items: {MAX_ITEMS} at most a call. Call again for the rest.", error=True)
    # A link's reference on the page in view becomes its address, as the page has it: by the time an item runs,
    # an earlier one has moved the browser on, and the model never writes the address (SPEC §5.2.24-32).
    from .browser_page import REF, link_address

    for n, item in enumerate(items):
        if not human.is_ref(item):
            if REF.match(item):
                return ToolResult(f"items: a link's ref is {human.REF_FORM}.", error=True)
            continue
        address = link_address(ctx, item)
        if not address and ctx.task.last_snapshot:  # with no page in view it's an id that looks like one
            return ToolResult(f"items: {item} isn't a link on the page now. Give its address.", error=True)
        items[n] = address or item
    # One no page showed asks at the item's first open (SPEC §5.2.29).
    return [addresses.shown_for(item, ctx.task.seen_urls) or item for item in items]  # as the gate opens it


async def for_each(args: dict, ctx: ToolContext) -> ToolResult:
    instruction = str(args.get("instruction", "")).strip()
    items = checked_items(args.get("items"), ctx)
    if isinstance(items, ToolResult):
        return items
    if not instruction:
        return ToolResult("instruction: what to do with one item.", error=True)
    return await ctx.each(items, instruction, ctx.task.side)


async def mission(side: str, args: dict, ctx: ToolContext) -> ToolResult:
    if "items" in args:
        return ToolResult(NOT_A_PARAMETER.format(param="items"), error=True)
    given = args.get("mission")
    if given in (None, []) or (isinstance(given, str) and not given.strip()):
        return ToolResult(MISSION_MISSING, error=True)
    if isinstance(given, str):
        return await ctx.agent(AGENT_TOOLS[side], side, given.strip())
    if not isinstance(given, list) or not all(isinstance(m, str) and m.strip() for m in given):
        return ToolResult(MISSION_FORM, error=True)
    if len(given) > MAX_ITEMS:
        return ToolResult(f"{len(given)} missions: {MAX_ITEMS} at most a call. Call again for the rest.", error=True)
    return await ctx.each([m.strip() for m in given], "", side)


async def delegate(args: dict, ctx: ToolContext) -> ToolResult:
    given = args.get("mission")
    if given is None or (isinstance(given, str) and not given.strip()):
        return ToolResult(DELEGATE_MISSING, error=True)
    if not isinstance(given, str):
        return ToolResult(DELEGATE_FORM, error=True)
    return await ctx.agent(DELEGATE, ctx.task.side, given.strip())


AGENT_WORK = {
    WEB: "Do a mission on the open web in a fresh context: search, pages, forms, bookings, sign-ins (hands the "
    "browser to the user). Returns only the result, or why it failed.",
    PRIVATE_READ: "Read the user's own accounts in a fresh context: email, WhatsApp, Drive, calendar. Returns only "
    "what was asked, or why it failed.",
    PRIVATE_WRITE: "Send or change in the user's own accounts in a fresh context: email, WhatsApp, Drive, calendar. "
    "Returns done, or why it failed.",
}


def register(reg: Registry) -> None:
    reg.add(
        Tool(
            NAME,
            "Do the same work on each item, one at a time, each in a fresh context that sees only the instruction "
            f"and its item. Returns one short result per item. At most {MAX_ITEMS} items.",
            params(
                ["items", "instruction"],
                items={
                    "type": "array",
                    "items": {"type": "string"},
                    "description": f"One link's ref ({human.REF_FORM}), address, name or id each",
                },
                instruction=string("What to do with one item and what to reply. Complete on its own"),
            ),
            for_each,
        ),
        AGENTS,
    )
    for side, name in AGENT_TOOLS.items():
        reg.add(
            Tool(
                name,
                AGENT_WORK[side],
                params(
                    ["mission"],
                    mission={
                        "anyOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}],
                        "description": "What to do or find and what to reply. Complete on its own. A list runs each "
                        f"mission in a fresh context. At most {MAX_ITEMS}",
                    },
                ),
                partial(mission, side),
            ),
            TOPIC,
        )
    reg.add(
        Tool(
            DELEGATE,
            "One sub-task in a fresh context with the same tools. Returns only its result.",
            params(["mission"], mission=string("What to do or find and what to reply. Complete on its own")),
            delegate,
        ),
        AGENTS,
    )
