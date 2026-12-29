# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""`work`: the assistant gives web work to web agents, one for each item. The agent runs them
(`ToolContext.work`, agent.py); the tool only checks the call."""

from __future__ import annotations

import re

from .registry import TOPIC, Registry, Tool, ToolContext, ToolResult, params, string

NAME = "work"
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


def register(reg: Registry) -> None:
    reg.add(
        Tool(
            NAME,
            "Search the web, read pages, fill forms, shop and book. One web agent works on each item, all at the "
            "same time. The result gives for each item its number, how it ended (done or stopped) and its report.",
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
