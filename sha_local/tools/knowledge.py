# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""The knowledge database (SPEC §3.4): each account's entries, in `knowledge.json`: {"last": the last id given,
"entries": [{"id", "value", "tags"}]}. Ids count up from 1 and are never given again. The model adds, searches by
words and deletes by id, with no card; the app's Memory pane only shows the entries."""

from __future__ import annotations

import re
from collections.abc import Callable

from .. import search
from .registry import TOPIC, Registry, Tool, ToolContext, ToolResult, params, string

FILE = "knowledge.json"
VALUE_CHARS = 2_000
TAGS = 10  # tags of one entry, at most
TAG_CHARS = 40  # of one tag
MAX_FOUND = 12_000  # characters knowledge_search returns: the best matches first
_WORD = re.compile(r"\w+")
# Told of every change: the channel sends the entries to the person's devices, so an open Memory pane stays current.
WATCHERS: list[Callable[[object], None]] = []


def _load(account) -> dict:
    return account.vault.read_json(account.dir / FILE, None) or {"last": 0, "entries": []}


def entries(account) -> list[dict]:
    return _load(account)["entries"]


def _save(account, data: dict) -> None:
    account.vault.write_json(account.dir / FILE, data)
    for watcher in WATCHERS:
        watcher(account)


def clear(account) -> None:
    """Every entry deleted, by the person (the Memory pane's Clear): ids carry on from the last one given."""
    _save(account, {**_load(account), "entries": []})


def words(text: str) -> set[str]:
    """The words of a text, folded as the app's filter folds them."""
    return set(_WORD.findall(search.fold(text)))


async def knowledge_add(args: dict, ctx: ToolContext) -> ToolResult:
    value = str(args.get("value", "")).strip()
    if not value or len(value) > VALUE_CHARS:
        return ToolResult(f"value: 1 to {VALUE_CHARS:,} characters.", error=True)
    given = args.get("tags")
    tags = [" ".join(str(t).split()) for t in given] if isinstance(given, list) else []
    if not 0 < len(tags) <= TAGS or not all(0 < len(t) <= TAG_CHARS for t in tags):
        return ToolResult(f"tags: 1 to {TAGS}, each 1 to {TAG_CHARS} characters.", error=True)
    data = _load(ctx.account)
    n = data["last"] + 1
    _save(ctx.account, {"last": n, "entries": [*data["entries"], {"id": n, "value": value, "tags": tags}]})
    return ToolResult(f"Added {n}.", did=f"Added to knowledge: {value}", notice=True)


async def knowledge_search(args: dict, ctx: ToolContext) -> ToolResult:
    """The entries whose value or tags share a word with the text, the most shared words first (SPEC §3.4)."""
    wanted = words(str(args.get("text", ""))[: search.MAX_QUERY])
    if not wanted:
        return ToolResult("text: words to find.", error=True)
    found = [(len(wanted & words(" ".join([e["value"], *e["tags"]]))), e) for e in entries(ctx.account)]
    found = sorted((f for f in found if f[0]), key=lambda f: -f[0])
    out, size = [], 0
    for i, (_, e) in enumerate(found):
        line = f"[{e['id']}] {e['value']}" + (f" (tags: {', '.join(e['tags'])})" if e["tags"] else "")
        if size + len(line) > MAX_FOUND:
            out.append(f"[{len(found) - i} more not shown]")
            break
        out.append(line)
        size += len(line) + 1
    return ToolResult("\n".join(out) if out else "No entry matches.")


async def knowledge_delete(args: dict, ctx: ToolContext) -> ToolResult:
    eid = str(args.get("id", "")).strip().strip("[]")
    data = _load(ctx.account)
    gone = next((e for e in data["entries"] if str(e["id"]) == eid), None)
    if gone is None:
        return ToolResult(f"No entry has id {eid}.", error=True)
    _save(ctx.account, {**data, "entries": [e for e in data["entries"] if e is not gone]})
    return ToolResult(f"Deleted {eid}.", did=f"Deleted from knowledge: {gone['value']}", notice=True)


def register(reg: Registry) -> None:
    reg.add(
        Tool(
            "knowledge_add",
            "Saves a fact about the user.",
            params(
                ["value", "tags"],
                value=string("What to keep"),
                tags={"type": "array", "items": {"type": "string"}, "description": "Words to find it by"},
            ),
            knowledge_add,
        ),
        TOPIC,
    )
    reg.add(
        Tool(
            "knowledge_search",
            "Finds saved facts about the user by keyword or tag.",
            params(["text"], text=string("Words to find")),
            knowledge_search,
        ),
        TOPIC,
    )
    reg.add(
        Tool(
            "knowledge_delete",
            "Deletes a saved fact.",
            params(["id"], id={"type": "integer", "description": "The entry's id"}),
            knowledge_delete,
        ),
        TOPIC,
    )
