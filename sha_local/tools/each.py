# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""Sub-tasks (SPEC §3.3.32-44): `for_each`, the same work on each item of a list, each in a run of its own;
and `delegate`, one piece of work in a run of its own.

A request that reads ten orders in its own context holds ten orders' pages, and runs out of window or of steps
before the last. Here each item is a sub-task: the same system prompt, tools and <context> block, then the
instruction and that one item, none of the topic's turns and none of the other items' pages. The agent runs them
one after another (`ToolContext.each`, agent.py), each with its own step limit, under the parent's rules (the
same approvals, addresses shown, "always allow" and record), and gives back one short result per item: a longer
one is stored whole under a handle (tools/results.py) and cut, the cut naming the handle. The tool only checks
the call.

`delegate` is the same run without the list (`agent._child` runs both): one instruction, more steps
(`DELEGATE_STEPS`), a longer result (`DELEGATE_CHARS`), stored and cut the same way. Sub-tasks nest to a depth of
two (`scopes.MAX_DEPTH`): a request's `delegate`, or a scheduled run's wakeup, may run a `for_each`.
"""

from __future__ import annotations

from ..policy import addresses
from .registry import Registry, Tool, ToolContext, ToolResult, params, string

NAME = "for_each"
MAX_ITEMS = 20  # a call's items: each may take ITEM_STEPS model calls, one after another
ITEM_STEPS = 8  # model calls one item may take; the last must answer
ITEM_CHARS = 1_500  # of one item's result: twenty fit in less than two pages
CUT = " …(cut by sha; whole in {handle})"  # ends a longer one: `result_read` reads the handle
MAX_ITEM = 500  # characters of one item as given
DELEGATE = "delegate"
DELEGATE_STEPS = 20  # model calls a delegated sub-task may take, the last answering: half a request's own
DELEGATE_CHARS = 4_000  # of its result: about a thousand tokens
NESTED = "{name} can't be used this deep in sub-tasks. Do the work here."


def tree_calls(own: int) -> int:
    """The model calls a request or scheduled run has for everything under it (SPEC §3.3.26-31): its own steps
    and one full `for_each`. Every call at any depth takes one: a `delegate`'s too, and a second `for_each` has
    what the first left."""
    return own + MAX_ITEMS * ITEM_STEPS


MAX_INSTRUCTION = 2_000


async def for_each(args: dict, ctx: ToolContext) -> ToolResult:
    if ctx.each is None:
        return ToolResult(NESTED.format(name=NAME), error=True)
    items = args.get("items")
    if isinstance(items, str):  # a list written as lines
        items = [line for line in items.splitlines() if line.strip()]
    if not isinstance(items, list) or not items:
        return ToolResult("items: a list, one item each.", error=True)
    items = [" ".join(str(i).split())[:MAX_ITEM] for i in items if str(i).strip()]
    instruction = str(args.get("instruction", "")).strip()[:MAX_INSTRUCTION]
    if not instruction:
        return ToolResult("instruction: what to do with one item.", error=True)
    if len(items) > MAX_ITEMS:
        return ToolResult(f"{len(items)} items: {MAX_ITEMS} at most a call. Call again for the rest.", error=True)
    # A link's reference on the page in view becomes its address, as the page has it: by the time an item runs,
    # an earlier one has moved the browser on, and the model never writes the address (SPEC §5.2.24-32).
    from .browser_page import REF, link_address

    for n, item in enumerate(items):
        if by_ref := REF.match(item):
            address = link_address(ctx, by_ref.group(1))
            if not address and ctx.task.last_snapshot:  # with no page in view it's an id that looks like one
                return ToolResult(f"No link {by_ref.group(1)} on the page in view. Give its address.", error=True)
            items[n] = address or item
    # An address copied from the view, shortened, is the one the page had (as `open_address` reads it). One no page
    # showed would be blocked at the item's first step (SPEC §5.2.24-32): the call is refused whole,
    # before any item starts (seen: order addresses written without their query).
    items = [ctx.task.short_urls.get(item, item) for item in items]
    items = [addresses.shown_for(item, ctx.task.seen_urls) or item for item in items]  # as the gate opens it
    if unseen := [item for item in items if addresses.made_up(item, ctx.task.seen_urls)]:
        listed = "\n".join(unseen)
        return ToolResult(f"Not started. Addresses no page showed:\n{listed}\nGive their link refs (e12).", error=True)
    return await ctx.each(items, instruction)


async def delegate(args: dict, ctx: ToolContext) -> ToolResult:
    if ctx.delegate is None:
        return ToolResult(NESTED.format(name=DELEGATE), error=True)
    instruction = str(args.get("instruction", "")).strip()[:MAX_INSTRUCTION]
    if not instruction:
        return ToolResult("instruction: what to do and what to reply.", error=True)
    return await ctx.delegate(instruction)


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
                    "description": "One link reference (e12), address, name or id each",
                },
                instruction=string("What to do with one item and what to reply. Complete on its own"),
            ),
            for_each,
        )
    )
    reg.add(
        Tool(
            DELEGATE,
            "Do one separate piece of work in a fresh context that sees only the instruction. Returns its short "
            "result.",
            params(["instruction"], instruction=string("What to do and what to reply. Complete on its own")),
            delegate,
        )
    )
