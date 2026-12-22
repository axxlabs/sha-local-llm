# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""`work`: the assistant gives work to the helpers, one row for each item. The agent runs the rows
(`ToolContext.work`, agent.py); the tool only checks the call. `work_more` answers or continues rows; a helper calls
`ask`."""

from __future__ import annotations

from ..policy import addresses
from .registry import PRIVATE_READ, TOPIC, WEB, Registry, Tool, ToolContext, ToolResult, params, string

NAME = "work"
MORE = "work_more"
ASK = "ask"
ROWS_FORM = "rows: a list, each with row (a row's number) and say (a text)."
QUESTION_MISSING = "question: what to ask."
MAX_ITEMS = 100
ON = {"web": WEB, "private": PRIVATE_READ}
ON_FORM = "on: web or private."
DO_MISSING = "do: what to do with one item and what to reply."
ITEMS_FORM = f"items: a list of 1 to {MAX_ITEMS} texts, one item each."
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
    return await ctx.work(side, do.strip(), items, texts, side == WEB and args.get("one_by_one") is True)


async def work_more(args: dict, ctx: ToolContext) -> ToolResult:
    given = args.get("rows")
    if not isinstance(given, list) or not given or not all(isinstance(r, dict) for r in given):
        return ToolResult(ROWS_FORM, error=True)
    says = [(r.get("row"), r.get("say")) for r in given]
    if not all(isinstance(n, int) and isinstance(say, str) and say.strip() for n, say in says):
        return ToolResult(ROWS_FORM, error=True)
    return await ctx.more([(n, say.strip()) for n, say in says])


async def ask(args: dict, ctx: ToolContext) -> ToolResult:
    return ToolResult(QUESTION_MISSING, error=True)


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
            "Give work to helpers: one row per item, the rows at the same time, each a new helper that sees only "
            "`do` and its item. Web rows work side by side in the user's browser, each in its own tab, with the same "
            "sign-ins and the same state on a site: many things on one site are one item each. web: search, "
            "pages, forms, bookings, sign-ins (hands the browser to the user). "
            "private: reads the user's email, WhatsApp, Drive, calendar. Returns for each row its number, how it "
            "ended (done, stopped, asks), its reply, and what it did and read, as the computer saw it.",
            params(
                ["on", "do", "items"],
                on={"type": "string", "enum": list(ON), "description": "Where the rows work"},
                do=string(
                    "The one instruction for every item: what to do with it, what to reply, when to stop, with every "
                    "choice already made. Complete on its own"
                ),
                items={
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "One thing each, for one helper: one address, query, product, person, "
                    f"conversation or file. Many things: as many items, never a batch in one. 1 to {MAX_ITEMS}",
                },
                texts={**TEXTS, "description": TEXTS["description"] + ". Only on web"},
                one_by_one={
                    "type": "boolean",
                    "description": "Only on web. True: one row at a time, in order, each from the page the one before "
                    "left: much slower. Only when an item starts from the page the item before it left. Items on one "
                    "site or in one account run side by side without it",
                },
            ),
            work,
        ),
        TOPIC,
    )
    reg.add(
        Tool(
            MORE,
            "Answer a row that asks, or give a done or stopped row more to do: it goes on from its last result "
            "and page. "
            "Returns each row's result.",
            params(
                ["rows"],
                rows={
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "row": {"type": "integer", "description": "The row's number"},
                            "say": string("The answer to its question, or what to do next. Complete on its own"),
                        },
                        "required": ["row", "say"],
                    },
                },
            ),
            work_more,
        ),
        TOPIC,
    )
    reg.add(
        Tool(
            ASK,
            "Ask the assistant and go on with its answer: a choice that changes the result and that the mission does "
            "not decide, a contradiction, something missing that only the user knows. Not to confirm.",
            params(["question"], question=string("One question, with what was found and the choices")),
            ask,
        ),
        (WEB, PRIVATE_READ),
    )
