# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""`work`: the assistant gives web work to web agents, one for each item. The agent runs them
(`ToolContext.work`, agent.py); the tool only checks the call."""

from __future__ import annotations

from .registry import TOPIC, Registry, Tool, ToolContext, ToolResult, params, string

NAME = "work"
MAX_ITEMS = 100
DO_MISSING = "do: what to do with one item and what to report."
ITEMS_FORM = f"items: a list of 1 to {MAX_ITEMS} texts, one thing each."


async def work(args: dict, ctx: ToolContext) -> ToolResult:
    do, items = args.get("do"), args.get("items")
    if not isinstance(do, str) or not do.strip():
        return ToolResult(DO_MISSING, error=True)
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_ITEMS:
        return ToolResult(ITEMS_FORM, error=True)
    if not all(isinstance(i, str) and i.strip() for i in items):
        return ToolResult(ITEMS_FORM, error=True)
    return await ctx.work(do.strip(), [" ".join(i.split()) for i in items])


def register(reg: Registry) -> None:
    reg.add(
        Tool(
            NAME,
            "Do work on the web: search, read pages, fill forms, shop, book. One web agent for each item, all side "
            "by side, each in its own browser tab with the same sign-ins and the same state on a site. A web agent "
            "sees only `do` and its item, decides its own steps, and reports. Returns for each item its number, "
            "how it ended (done, stopped), its report, and what it did and read, as the computer saw it.",
            params(
                ["do", "items"],
                do=string(
                    "The one instruction for every item: what to do with it, what to report, when to stop, with "
                    "every choice already made. Complete on its own"
                ),
                items={
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "One thing each: one address, search, product, place or page, with what is "
                    "its own (a quantity, a choice). Many things: as many items, never a batch in one. "
                    f"1 to {MAX_ITEMS}",
                },
            ),
            work,
        ),
        TOPIC,
    )
