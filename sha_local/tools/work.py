# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""`work`: the assistant gives work to the helpers, one row for each item. The agent runs the rows
(`ToolContext.work`, agent.py); the tool only checks the call. `private_write`: one mission that sends or changes
in the user's accounts, in a run of its own."""

from __future__ import annotations

from ..policy import addresses
from .registry import PRIVATE_READ, PRIVATE_WRITE, TOPIC, WEB, Registry, Tool, ToolContext, ToolResult, params, string

NAME = "work"
WRITE = "private_write"
MAX_ITEMS = 100
ON = {"web": WEB, "private": PRIVATE_READ}
ON_FORM = "on: web or private."
DO_MISSING = "do: what to do with one item and what to reply."
ITEMS_FORM = f"items: a list of 1 to {MAX_ITEMS} texts, one item each."
MISSION_MISSING = "mission: missing. One mission, or a list of missions."
MISSION_FORM = "mission: one mission, or a list of missions, each non-empty text."
TEXTS_FORM = "texts: a list, each a whole text for others."


def given_texts(args: dict) -> tuple[str, ...] | ToolResult:
    texts = args.get("texts") or []
    if not isinstance(texts, list) or not all(isinstance(t, str) and t.strip() for t in texts):
        return ToolResult(TEXTS_FORM, error=True)
    return tuple(t.strip() for t in texts)


async def work(args: dict, ctx: ToolContext) -> ToolResult:
    side = ON.get(args.get("on"))
    if side is None:
        return ToolResult(ON_FORM, error=True)
    do, items = args.get("do"), args.get("items")
    if not isinstance(do, str) or not do.strip():
        return ToolResult(DO_MISSING, error=True)
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_ITEMS:
        return ToolResult(ITEMS_FORM, error=True)
    if not all(isinstance(i, str) and i.strip() for i in items):
        return ToolResult(ITEMS_FORM, error=True)
    texts = given_texts(args) if side == WEB else ()
    if isinstance(texts, ToolResult):
        return texts
    items = [" ".join(i.split()) for i in items]
    if side == WEB:
        items = [addresses.shown_for(i, ctx.task.seen_urls) or i for i in items]
    return await ctx.work(side, do.strip(), items, texts)


async def private_write(args: dict, ctx: ToolContext) -> ToolResult:
    given = args.get("mission")
    if given in (None, []) or (isinstance(given, str) and not given.strip()):
        return ToolResult(MISSION_MISSING, error=True)
    texts = given_texts(args)
    if isinstance(texts, ToolResult):
        return texts
    missions = [given] if isinstance(given, str) else given
    if not isinstance(missions, list) or not all(isinstance(m, str) and m.strip() for m in missions):
        return ToolResult(MISSION_FORM, error=True)
    if len(missions) > MAX_ITEMS:
        return ToolResult(MISSION_FORM, error=True)
    return await ctx.work(PRIVATE_WRITE, "", [m.strip() for m in missions], texts)


TEXTS = {
    "type": "array",
    "items": {"type": "string"},
    "description": "Every text for others, whole, each on its own: a subject, an email, a message, a post, a comment. "
    "Goes out unchanged. Named by its number, from 1",
}


def register(reg: Registry) -> None:
    reg.add(
        Tool(
            NAME,
            "Give work to helpers: one row per item, each in a fresh context that sees only `do` and its item. "
            "web: search, pages, forms, bookings, sign-ins (hands the browser to the user). private: reads the "
            "user's email, WhatsApp, Drive, calendar. Returns each row's result with what it read.",
            params(
                ["on", "do", "items"],
                on={"type": "string", "enum": list(ON), "description": "Where the rows work"},
                do=string("What to do with one item, what to reply and when to stop. Complete on its own"),
                items={
                    "type": "array",
                    "items": {"type": "string"},
                    "description": f"One unit of work each: an address, a query, a product, a person, an id. 1 to "
                    f"{MAX_ITEMS}",
                },
                texts={**TEXTS, "description": TEXTS["description"] + ". Only on web"},
            ),
            work,
        ),
        TOPIC,
    )
    reg.add(
        Tool(
            WRITE,
            "Send or change in the user's own accounts in a fresh context: email, WhatsApp, Drive, calendar. "
            "Returns done, or why it stopped.",
            params(
                ["mission"],
                mission={
                    "anyOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}],
                    "description": "What to do and what to reply. Complete on its own. A list runs each mission in "
                    "a fresh context",
                },
                texts=TEXTS,
            ),
            private_write,
        ),
        TOPIC,
    )
