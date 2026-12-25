# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""`work`: the assistant gives web work to web agents, one for each item. The agent runs them
(`ToolContext.work`, agent.py); the tool only checks the call."""

from __future__ import annotations

from .registry import TOPIC, Registry, Tool, ToolContext, ToolResult, params, string

NAME = "work"
MAX_ITEMS = 100
DO_MISSING = "The argument `do` is empty. Give what to do with one item and what to report."
ITEMS_FORM = f"The argument `items` is not valid. Give a list of 1 to {MAX_ITEMS} texts, one thing in each text."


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
            "Search the web, read pages, fill forms, shop and book. One web agent works on each item, all at the "
            "same time, each in its own tab with the same sign-ins and the same state on a site. A web agent sees "
            "only `do` and its item, decides its own steps, and writes a report. The result gives for each item its "
            "number, how it ended (done or stopped), its report, and what the web agent did and read, as the code "
            "saw it.",
            params(
                ["do", "items"],
                do=string(
                    "The one instruction for every item, which says what to do with the item, what to report and "
                    "when to stop, with every choice made. The instruction is complete without other text"
                ),
                items={
                    "type": "array",
                    "items": {"type": "string"},
                    "description": f"The things to work on, a list of 1 to {MAX_ITEMS} texts. Each item is one "
                    "address, search, product, place or page, with what belongs only to that item (a quantity, a "
                    "choice). For many things, give one item for each thing, never several things in one item",
                },
            ),
            work,
        ),
        TOPIC,
    )
