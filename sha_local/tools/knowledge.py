# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""The knowledge database: each account's entries, in `knowledge.json`: {"last": the last id given,
"entries": [{"id", "value", "tags"}]}, and an entry the model added since kinds also has "kind" (KINDS), "added" (the
local day it was saved) and, when it was given one, "until" (the day it stops holding), each YYYY-MM-DD. Ids count
up from 1 and are never given again. The model adds, searches by words and deletes by id; the app's Memory pane only
shows the entries. The model deletes only ids that a search or an add showed it in the run, or that the person's
message of the run gives, and a run's deletes past its fifth entry show a card. An add that replaces an entry
deletes it under the same two rules."""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Callable

from .. import dates, search
from ..approvals import Field, list_field
from . import guard
from .registry import TOPIC, Registry, Tool, ToolContext, ToolResult, bounded, integer, params, string

FILE = "knowledge.json"
VALUE_CHARS = 2_000
TAGS = 10  # tags of one entry, at most
TAG_CHARS = 40  # of one tag
MAX_FOUND = 100
QUOTED_CHARS = 80
UNASKED_DELETES = 5  # entries a run deletes with no card
DELETE, REPLACE = "knowledge_delete", "knowledge_replace"  # the cards past them, and their grants
LISTED_CHARS = 120  # of an entry on the card
KINDS = ("lasting", "open", "passing")
NOT_SHOWN = "[{id}] not shown. Find it with knowledge_search first."
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
_WORD = re.compile(r"\w+")
_NUMBER = re.compile(r"\d+")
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


def named_in(text: str) -> set[int]:
    """The ids a message of the person gives: the Memory pane shows each entry's id."""
    return {int(n) for n in _NUMBER.findall(text)}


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
    kind = args.get("kind")
    if kind not in KINDS:
        return ToolResult(f"The argument `kind` is not valid. Give {', '.join(KINDS[:-1])} or {KINDS[-1]}.", error=True)
    until = args.get("until")
    if until is not None and _day(until) is None:
        return ToolResult("The argument `until` is not valid. Give a day as YYYY-MM-DD.", error=True)
    data = _load(ctx.account)
    kept, old = data["entries"], None
    if (replaces := args.get("replaces")) is not None:
        eid = str(replaces).strip().strip("[]").strip()
        if eid not in {str(n) for n in ctx.task.knowledge_ids}:
            return ToolResult(NOT_SHOWN.format(id=eid), error=True)
        old = next((e for e in kept if str(e["id"]) == eid), None)
        if old is None:
            return ToolResult(f"[{eid}] not found.", error=True)
        asks = ctx.task.knowledge_deleted >= UNASKED_DELETES
        if asks and (ruling := guard.check_grant(ctx, REPLACE)).outcome == "card":
            fields = [list_field("Entries", [_line(old["value"])], [old["id"]]), Field("New", value, "info")]
            _, refused = await guard.ask(ctx, REPLACE, "Replace this entry in Memory?", fields, ruling)
            if refused:
                return refused
        ctx.task.knowledge_deleted += 1
        kept = [e for e in kept if e is not old]
    n = data["last"] + 1
    entry = {"id": n, "value": value, "tags": tags, "kind": kind, "added": dates.now(ctx).date().isoformat()}
    _save(ctx.account, {"last": n, "entries": [*kept, entry | ({"until": until} if until else {})]})
    ctx.task.knowledge_ids.add(n)
    if old is None:
        return ToolResult(f"The fact is saved as the entry with id {n}.", did=f"Added to knowledge: {value}")
    return ToolResult(
        f"The fact is saved as the entry with id {n}, in place of [{old['id']}].",
        did=f"Replaced in knowledge: {old['value']} → {value}",
    )


def _day(value) -> dt.date | None:
    try:
        return dt.date.fromisoformat(value) if isinstance(value, str) and _DAY.fullmatch(value) else None
    except ValueError:
        return None


def _said(day: dt.date, today: dt.date) -> str:
    return f"{day.day} {day:%b}" + ("" if day.year == today.year else f" {day.year}")


def _facts(entry: dict, today: dt.date) -> list[str]:
    """What an entry has of its kind, the day it was saved and the day it stops holding, for its line of a result."""
    added, until = _day(entry.get("added")), _day(entry.get("until"))
    ends = until and ("past its date" if until < today else f"until {_said(until, today)}")
    return [part for part in (entry.get("kind"), added and _said(added, today), ends) if part]


async def knowledge_search(args: dict, ctx: ToolContext) -> ToolResult:
    """The entries whose value, tags or kind share a word with the text, the most shared words first."""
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
    found = [(len(wanted & _indexed(e)), e) for e in entries(ctx.account)]
    found = sorted((f for f in found if f[0]), key=lambda f: -f[0])
    if not found:
        return ToolResult("No entry has a word of the text.", empty=True)
    page = [e for _, e in found[skip : skip + count]]
    ctx.task.knowledge_ids.update(e["id"] for e in page)
    today = dates.now(ctx).date()
    out = [
        f"[{e['id']}] {' · '.join([*_facts(e, today), _one_entry(e['value'])])}"
        + (f" (tags: {', '.join(e['tags'])})" if e["tags"] else "")
        for e in page
    ]
    if skip + count < len(found):
        out.append(
            f"(The result holds entries {skip + 1} to {skip + len(out)} of {len(found)}. "
            f"Call again with skip {skip + count} for the next entries.)"
        )
    elif not out:
        return ToolResult(f"The argument `skip` is past the last entry. Give 0 to {len(found) - 1}.", error=True)
    return ToolResult("\n".join(out))


def _indexed(entry: dict) -> set[str]:
    return words(" ".join([entry["value"], *entry["tags"], entry.get("kind", "")]))


def _one_entry(value: str) -> str:
    """A value whose later lines are indented: only the line of an entry starts with its id."""
    return "\n  ".join(value.splitlines())


def _ids(args: dict) -> list[str]:
    given = args.get("ids", args.get("id", ""))
    given = given if isinstance(given, list) else str(given).split(",")
    return list(dict.fromkeys(eid for g in given if (eid := str(g).strip().strip("[]").strip())))


def _quoted(value: str) -> str:
    return value if len(value) <= QUOTED_CHARS else value[:QUOTED_CHARS] + "…"


def _line(value: str) -> str:
    line = " ".join(value.split())
    return line if len(line) <= LISTED_CHARS else line[: LISTED_CHARS + 1].rsplit(" ", 1)[0][:LISTED_CHARS] + "…"


async def knowledge_delete(args: dict, ctx: ToolContext) -> ToolResult:
    wanted = _ids(args)
    if not wanted:
        return ToolResult("The argument `ids` is empty. Give the ids of the entries.", error=True)
    data = _load(ctx.account)
    by_id = {str(e["id"]): e for e in data["entries"]}
    shown = {str(n) for n in ctx.task.knowledge_ids}
    lines, gone = [], []
    for eid in wanted:
        if eid not in shown:
            lines.append(NOT_SHOWN.format(id=eid))
        elif eid not in by_id:
            lines.append(f"[{eid}] not found.")
        else:
            gone.append(by_id[eid])
            lines.append(f"Deleted [{eid}]: {_quoted(by_id[eid]['value'])}")
    asks = gone and ctx.task.knowledge_deleted + len(gone) > UNASKED_DELETES
    if asks and (ruling := guard.check_grant(ctx, DELETE)).outcome == "card":
        fields = [list_field("Entries", [_line(e["value"]) for e in gone], [e["id"] for e in gone])]
        title = f"Delete {len(gone)} entries from Memory?" if len(gone) > 1 else "Delete this entry from Memory?"
        _, refused = await guard.ask(ctx, DELETE, title, fields, ruling)
        if refused:
            return refused
    if gone:
        ctx.task.knowledge_deleted += len(gone)
        _save(ctx.account, {**data, "entries": [e for e in data["entries"] if e not in gone]})
    did = "; ".join(e["value"] for e in gone)
    return ToolResult("\n".join(lines), error=not gone, did=f"Deleted from knowledge: {did}" if gone else "")


def register(reg: Registry) -> None:
    reg.add(
        Tool(
            "knowledge_add",
            "Save a fact about the user.",
            params(
                ["value", "tags", "kind"],
                value=string("The fact to keep"),
                tags={"type": "array", "items": {"type": "string"}, "description": "The words that find the fact"},
                kind={
                    "type": "string",
                    "enum": list(KINDS),
                    "description": "lasting: stays true. open: still to do or waited for. passing: holds for a time.",
                },
                until=string("The date the entry stops holding, YYYY-MM-DD"),
                replaces=integer("The id of the entry on the same thing"),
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
                max=integer(f"The maximum number of entries, best matches first, 1 to {MAX_FOUND}"),
                skip=integer("The entries to pass over first"),
            ),
            knowledge_search,
        ),
        TOPIC,
    )
    reg.add(
        Tool(
            "knowledge_delete",
            "Delete saved facts.",
            params(
                ["ids"], ids={"type": "array", "items": {"type": "integer"}, "description": "The ids of the entries"}
            ),
            knowledge_delete,
        ),
        TOPIC,
    )
