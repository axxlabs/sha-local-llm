# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""The knowledge database (SPEC §3.4): each account's entries, in `knowledge.json`: {"last": the last id given,
"entries": [{"id", "value", "tags"}]}. Ids count up from 1 and are never given again. The model adds, searches by
words and deletes by id, with no card; the app's Memory pane only shows the entries."""

from __future__ import annotations

import re
from collections.abc import Callable

from .. import search
from .registry import TOPIC, Registry, Tool, ToolContext, ToolResult, bounded, integer, params, string

FILE = "knowledge.json"
VALUE_CHARS = 2_000
TAGS = 10  # tags of one entry, at most
TAG_CHARS = 40  # of one tag
MAX_FOUND = 100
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
        return ToolResult(
            f"The argument `value` is not valid. Give a text of 1 to {VALUE_CHARS:,} characters.", error=True
        )
    given = args.get("tags")
    given = given.split(",") if isinstance(given, str) else given
    tags = [tag for t in given if (tag := " ".join(str(t).split()))] if isinstance(given, list) else []
    if not 0 < len(tags) <= TAGS or not all(0 < len(t) <= TAG_CHARS for t in tags):
        return ToolResult(
            f"The argument `tags` is not valid. Give 1 to {TAGS} tags, each of 1 to {TAG_CHARS} characters.", error=True
        )
    data = _load(ctx.account)
    n = data["last"] + 1
    _save(ctx.account, {"last": n, "entries": [*data["entries"], {"id": n, "value": value, "tags": tags}]})
    return ToolResult(f"The fact is saved as the entry with id {n}.", did=f"Added to knowledge: {value}")


async def knowledge_search(args: dict, ctx: ToolContext) -> ToolResult:
    """The entries whose value or tags share a word with the text, the most shared words first (SPEC §3.4)."""
    text = str(args.get("text", ""))
    if len(text) > search.MAX_QUERY:
        return ToolResult(
            f"The argument `text` is too long. Give a maximum of {search.MAX_QUERY:,} characters.", error=True
        )
    wanted = words(text)
    if not wanted:
        return ToolResult("The argument `text` has no word. Give the words to find.", error=True)
    count = bounded(args, "max", 1, MAX_FOUND, MAX_FOUND)
    if isinstance(count, ToolResult):
        return count
    skip = bounded(args, "skip", 0, None, 0)
    if isinstance(skip, ToolResult):
        return skip
    found = [(len(wanted & words(" ".join([e["value"], *e["tags"]]))), e) for e in entries(ctx.account)]
    found = sorted((f for f in found if f[0]), key=lambda f: -f[0])
    if not found:
        return ToolResult("No entry has a word of the text.")
    out = [
        f"[{e['id']}] {e['value']}" + (f" (tags: {', '.join(e['tags'])})" if e["tags"] else "")
        for _, e in found[skip : skip + count]
    ]
    if skip + count < len(found):
        out.append(
            f"(The result holds entries {skip + 1} to {skip + len(out)} of {len(found)}. "
            f"Call again with skip {skip + count} for the next entries.)"
        )
    elif not out:
        return ToolResult(f"The argument `skip` is past the last entry. Give 0 to {len(found) - 1}.", error=True)
    return ToolResult("\n".join(out))


async def knowledge_delete(args: dict, ctx: ToolContext) -> ToolResult:
    eid = str(args.get("id", "")).strip().strip("[]")
    data = _load(ctx.account)
    gone = next((e for e in data["entries"] if str(e["id"]) == eid), None)
    if gone is None:
        return ToolResult(f"No entry has the id {eid}. Find the id with knowledge_search.", error=True)
    _save(ctx.account, {**data, "entries": [e for e in data["entries"] if e is not gone]})
    return ToolResult(f"The entry with id {eid} is deleted.", did=f"Deleted from knowledge: {gone['value']}")


def register(reg: Registry) -> None:
    reg.add(
        Tool(
            "knowledge_add",
            "Save a fact about the user.",
            params(
                ["value", "tags"],
                value=string("The fact to keep"),
                tags={"type": "array", "items": {"type": "string"}, "description": "The words that find the fact"},
            ),
            knowledge_add,
        ),
        TOPIC,
    )
    reg.add(
        Tool(
            "knowledge_search",
            "Find saved facts about the user by word or tag.",
            params(
                ["text"],
                text=string("The words to find"),
                max=integer(
                    f"The maximum number of entries, best matches first, 1 to {MAX_FOUND}. The default is {MAX_FOUND}"
                ),
                skip=integer("The number of entries to pass over first. The default is 0"),
            ),
            knowledge_search,
        ),
        TOPIC,
    )
    reg.add(
        Tool(
            "knowledge_delete",
            "Delete a saved fact.",
            params(["id"], id={"type": "integer", "description": "The id of the entry"}),
            knowledge_delete,
        ),
        TOPIC,
    )
