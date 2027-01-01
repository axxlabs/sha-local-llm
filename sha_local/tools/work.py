# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""`work`: the assistant gives web work to web agents, one for each item; `work_wait` and `work_stop`: it waits
for the items that have not ended, or stops them. The agent runs them (`ToolContext.work` and `reports`,
agent.py); the tools only check the calls."""

from __future__ import annotations

import re

from .registry import TOPIC, Registry, Tool, ToolContext, ToolResult, params, string

NAME, WAIT, STOP = "work", "work_wait", "work_stop"
ALL_FORM = "all: true or false."
STOP_FORM = "items: a list of the numbers of the items to stop."
MAX_ITEMS = 100
DO_MISSING = "The argument `do` is empty. Give what to do with one item and what to report."
DO_ONE_WORD = "The argument `do` is one word. Give what to do with one item and what to report."
ITEMS_FORM = f"The argument `items` is not valid. Give a list of 1 to {MAX_ITEMS} texts, one thing in each text."
SECRET = re.compile(r"\bpass ?(?:word|code)\b\s*(?:is\b|:|=)", re.I)
SECRET_GIVEN = (
    "The call holds a password. A web agent never types a password: it hands the sign-in to the user in the tab. "
    "Take the password out of the call."
)


async def work(args: dict, ctx: ToolContext) -> ToolResult:
    do, items = args.get("do"), args.get("items")
    if not isinstance(do, str) or not do.strip():
        return ToolResult(DO_MISSING, error=True)
    if do.isascii() and len(do.split()) == 1:
        return ToolResult(DO_ONE_WORD, error=True)
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_ITEMS:
        return ToolResult(ITEMS_FORM, error=True)
    if not all(isinstance(i, str) and i.strip() for i in items):
        return ToolResult(ITEMS_FORM, error=True)
    if any(SECRET.search(text) for text in (do, *items)):
        return ToolResult(SECRET_GIVEN, error=True)
    return await ctx.work(do.strip(), [" ".join(i.split()) for i in items])


async def work_wait(args: dict, ctx: ToolContext) -> ToolResult:
    every = args.get("all", False)
    return await ctx.reports(every=every) if isinstance(every, bool) else ToolResult(ALL_FORM, error=True)


async def work_stop(args: dict, ctx: ToolContext) -> ToolResult:
    items = args.get("items") or []
    if not isinstance(items, list) or not all(type(n) is int for n in items):
        return ToolResult(STOP_FORM, error=True)
    return await ctx.reports(stop=items)


def register(reg: Registry) -> None:
    reg.add(
        Tool(
            NAME,
            "Search the web, read pages, fill forms, shop and book. One web agent works on each item, all at the "
            "same time. Returns when the first item ends, with its report and the numbers of the items that have not "
            "ended.",
            params(
                ["do", "items"],
                do=string(
                    "The one instruction for every item: what to do with the item, what to report and when to stop"
                ),
                items={
                    "type": "array",
                    "items": {"type": "string"},
                    "description": f"A list of 1 to {MAX_ITEMS} texts. Each item is one thing: one address, search, "
                    "product, place or page, with what belongs only to it",
                },
            ),
            work,
        ),
        TOPIC,
    )
    reg.add(
        Tool(
            WAIT,
            "Wait for the items of the work call that have not ended. Returns when the next item ends, with the "
            "reports that no result gave.",
            params(all={"type": "boolean", "description": "true: return only when every item ended"}),
            work_wait,
        ),
        TOPIC,
    )
    reg.add(
        Tool(
            STOP,
            "Stop items of the work call that have not ended. Returns their reports: what each did and read.",
            params(
                items={
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "The numbers of the items to stop. Without it, every item that has not ended",
                }
            ),
            work_stop,
        ),
        TOPIC,
    )
