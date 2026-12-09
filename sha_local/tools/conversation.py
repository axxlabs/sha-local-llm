# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""topic_search over the account's own topics (SPEC §3.4.20, §3.4.126-131), the topic's name, messages to the user
and current_time."""

from __future__ import annotations

import bisect
import datetime as dt

from .. import accounts, dates, markers, search, topics
from . import results
from .registry import Registry, Tool, ToolContext, ToolResult, params, string

MAX_FOUND = 12_000  # characters topic_search returns: the newest entries first
ENTRY_CHARS = 2_000  # of one entry's lines, so one long page doesn't fill it all
LINE_CHARS = 300  # of one line, around where the text is


def _lines(text: str, pattern) -> list[str]:
    """The lines of `text` that hold the phrase (one that spans lines: each of them), a long one cut around it."""
    lines = text.split("\n")
    folded = [search.fold(line) for line in lines]
    starts, at = [], 0
    for line in folded:
        starts.append(at)
        at += len(line) + 1
    whole = "\n".join(folded)
    hits: dict[int, int] = {}  # line: where the phrase starts in it
    for m in pattern.finditer(whole):
        first = bisect.bisect_right(starts, m.start()) - 1
        last = bisect.bisect_right(starts, max(m.end() - 1, m.start())) - 1
        for i in range(first, last + 1):
            hits.setdefault(i, max(0, m.start() - starts[i]))
    out, before = [], -1
    for i in sorted(hits):
        line = lines[i]
        if len(line) > LINE_CHARS:  # the place in the folded line: near enough, folding seldom changes a length
            start = max(0, min(hits[i] - LINE_CHARS // 3, len(line) - LINE_CHARS))
            line = (
                ("…" if start else "")
                + line[start : start + LINE_CHARS]
                + ("…" if start + LINE_CHARS < len(line) else "")
            )
        if before >= 0 and i > before + 1:
            out.append("…")
        out.append(line)
        before = i
    return out


def _entries(account, wanted: set[int]):
    """(time, topic, kind, text) of each searchable entry of the topics in `wanted`: the messages, the model's
    thinking and tool calls, the tool results (whole when stored, else as the transcript keeps them)."""
    records = account.read_transcript()
    # A run's records carry its topic; older ones only its task id, whose chat items carry the topic
    of_task = {
        e["task"]: e["item"]["topic"]
        for e in records
        if e.get("kind") == "item" and e.get("task") and isinstance((e.get("item") or {}).get("topic"), int)
    }
    stored: set[tuple[int, str]] = set()
    for n in wanted:
        for r in results.records(account, n):
            stored.add((n, str(r.get("h", ""))))
            yield float(r.get("t", 0)), n, f"result {r.get('h', '')} of {r.get('name', '')}", str(r.get("text", ""))
    for e in records:
        kind = e.get("kind")
        if kind == "item":
            item = e.get("item") or {}
            n, when = item.get("topic"), item.get("ts", 0)
        else:
            n, when = e.get("topic", of_task.get(e.get("task"))), e.get("ts")
        if n not in wanted:
            continue
        when = accounts.epoch(when) or 0.0
        if kind == "item" and item.get("t") == "msg":
            yield when, n, "user message" if item.get("role") == "me" else "sha message", str(item.get("text", ""))
        elif kind == "model" and e.get("side") != "notes":
            if e.get("reasoning"):
                yield when, n, "thinking", str(e["reasoning"])
            for call in e.get("calls") or []:
                yield when, n, f"tool call {call.get('name', '')}", str(call.get("args", ""))
        elif kind == "tool" and (n, str(e.get("handle", ""))) not in stored:
            yield when, n, f"tool result {e.get('name', '')}", str(e.get("result", ""))


async def topic_search(args: dict, ctx: ToolContext) -> ToolResult:
    """The entries of a topic of the account, or of all of them, that hold a text (SPEC §3.4.126-131): compared as
    the app's filter does, the newest first. Only this account's topics; no address in it counts as shown."""
    try:
        n = int(str(args.get("number", 0) or 0).strip().lstrip("#"))
    except ValueError:
        return ToolResult("number: a topic's number, or 0 for all.", error=True)
    pattern = search.phrase_re(search.phrase_of(str(args.get("text", ""))[: search.MAX_QUERY]))
    if pattern is None:
        return ToolResult("text: what to search for.", error=True)
    live = {e["n"] for e in topics.all_topics(ctx.account)}
    if n and n not in live:
        return ToolResult(f"There's no topic {n}.", error=True)
    tz = dates.tz(ctx.config) if ctx.config else None
    found = [
        (when, t, kind, lines)
        for when, t, kind, text in _entries(ctx.account, {n} if n else live)
        if (lines := _lines(text, pattern))
    ]
    found.sort(key=lambda f: -f[0])
    out, size = [], 0
    for when, t, kind, lines in found:
        body = markers.neutralise("\n".join(lines))
        if len(body) > ENTRY_CHARS:
            body = body[:ENTRY_CHARS] + "…"
        stamp = dt.datetime.fromtimestamp(when, tz).strftime("%d/%m/%Y %H:%M") if when else "?"
        entry = f"[topic {t}, {kind}, {stamp}]\n{body}"
        if size + len(entry) > MAX_FOUND:
            out.append(f"[{len(found) - len(out)} older entries not shown]")
            break
        out.append(entry)
        size += len(entry) + 2
    if not out:
        return ToolResult(f"Nothing in {f'topic {n}' if n else 'the topics'} has that text.")
    return ToolResult("\n\n".join(out))


async def topic_rename(args: dict, ctx: ToolContext) -> ToolResult:
    """The topic this run works in, renamed as the person asked (SPEC §4.1): their name stays."""
    from ..titles import clean

    title = clean(" ".join(str(args.get("title", "")).split()))
    if not title:
        return ToolResult(f"Give a short title, at most {topics.MAX_TITLE} characters.", error=True)
    if topics.set_title(ctx.account, ctx.task.topic, title, named=True) is None:
        return ToolResult("There's no topic to rename here.", error=True)
    return ToolResult(f"Renamed the topic to “{title}”.")


async def message_user(args: dict, ctx: ToolContext) -> ToolResult:
    text = str(args.get("text", "")).strip()
    if not text:
        return ToolResult("Give the text to send.", error=True)
    if ctx.send is None:
        return ToolResult("Can't send messages right now.", error=True)
    await ctx.send(text[:1000])
    return ToolResult("Sent. Carry on with the task.")


async def current_time(args: dict, ctx: ToolContext) -> ToolResult:
    now = dates.now(ctx)
    return ToolResult(now.strftime(f"%d/%m/%Y %H:%M, a %A ({ctx.config.timezone}, UTC%z)"))


def register(reg: Registry) -> None:
    reg.add(
        Tool(
            "topic_search",
            "Search topics for a text: messages, thinking, tool calls and results.",
            params(
                ["number", "text"],
                number={"type": "integer", "description": "The topic's number; 0: all topics"},
                text=string("The text to find"),
            ),
            topic_search,
        )
    )
    reg.add(
        Tool(
            "topic_rename",
            "Rename the topic you're working in, when the user asks.",
            params(["title"], title=string("The new title")),
            topic_rename,
        )
    )
    reg.add(
        Tool(
            "message_user",
            "Send the user a short message now and keep working: a progress update when they ask how it's going, "
            "or a quick reply to something they said while you were working. Your final answer still ends the task.",
            params(["text"], text=string("The message, one or two sentences")),
            message_user,
        )
    )
    reg.add(Tool("current_time", "The current date and time in the household's timezone.", params(), current_time))
