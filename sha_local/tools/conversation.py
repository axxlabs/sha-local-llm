# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""topic_search over the account's own topics (SPEC §3.4.20, §3.4.126-131), the topic's name, messages to the user
and current_time."""

from __future__ import annotations

import bisect
import datetime as dt

from .. import accounts, dates, markers, search, topics
from .registry import TOPIC, Registry, Tool, ToolContext, ToolResult, bounded, integer, params, string

MAX_FOUND = 100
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
    thinking and tool calls, the tool results as the transcript keeps them. None of a sub-task's: only its result."""
    records = account.read_transcript()
    # A run's records carry its topic; older ones only its task id, whose chat items carry the topic
    of_task = {
        e["task"]: e["item"]["topic"]
        for e in records
        if e.get("kind") == "item" and e.get("task") and isinstance((e.get("item") or {}).get("topic"), int)
    }
    not_sent = {
        e["item"].get("msg")
        for e in records
        if e.get("kind") == "item"
        and (e.get("item") or {}).get("t") == "msg_state"
        and e["item"].get("state") == "not_sent"
    }
    for e in records:
        kind = e.get("kind")
        if kind == "item":
            item = e.get("item") or {}
            n, when = item.get("topic"), item.get("ts", 0)
        else:
            n, when = e.get("topic", of_task.get(e.get("task"))), e.get("ts")
        if n not in wanted or e.get("sub"):
            continue
        when = accounts.epoch(when) or 0.0
        if kind == "item" and item.get("t") == "msg" and item.get("seq") not in not_sent:
            yield when, n, "user message" if item.get("role") == "me" else "sha message", str(item.get("text", ""))
        elif kind == "model" and e.get("side") != "notes":
            if e.get("reasoning"):
                yield when, n, "thinking", str(e["reasoning"])
            for call in e.get("calls") or []:
                yield when, n, f"tool call {call.get('name', '')}", str(call.get("args", ""))
        elif kind == "tool":
            yield when, n, f"tool result {e.get('name', '')}", str(e.get("result", ""))


async def topic_search(args: dict, ctx: ToolContext) -> ToolResult:
    """The entries of a topic of the account, or of all of them, that hold a text (SPEC §3.4.126-131): compared as
    the app's filter does, the newest first. Only this account's topics; no address in it counts as shown."""
    try:
        n = int(str(args.get("number", 0) or 0).strip().lstrip("#"))
    except ValueError:
        return ToolResult(
            "The argument `number` is not valid. Give the number of a topic, or 0 for all topics.", error=True
        )
    text = str(args.get("text", ""))
    if len(text) > search.MAX_QUERY:
        return ToolResult(
            f"The argument `text` is too long. Give a maximum of {search.MAX_QUERY:,} characters.", error=True
        )
    count = bounded(args, "max", 1, MAX_FOUND, 10)
    if isinstance(count, ToolResult):
        return count
    skip = bounded(args, "skip", 0, None, 0)
    if isinstance(skip, ToolResult):
        return skip
    pattern = search.phrase_re(search.phrase_of(text))
    if pattern is None:
        return ToolResult("The argument `text` is empty. Give the text to find.", error=True)
    live = {e["n"] for e in topics.all_topics(ctx.account)}
    if n and n not in live:
        return ToolResult(f"No topic has the number {n}. Give the number of a topic, or 0 for all topics.", error=True)
    tz = dates.tz(ctx.config) if ctx.config else None
    found = [
        (when, t, kind, lines)
        for when, t, kind, text in _entries(ctx.account, {n} if n else live)
        if (lines := _lines(text, pattern))
    ]
    found.sort(key=lambda f: -f[0])
    if not found:
        return ToolResult(f"No entry of {f'topic {n}' if n else 'the topics'} holds the text.")
    out = []
    for when, t, kind, lines in found[skip : skip + count]:
        body = markers.neutralise("\n".join(lines))
        if len(body) > ENTRY_CHARS:
            body = body[:ENTRY_CHARS] + "…"
        stamp = dt.datetime.fromtimestamp(when, tz).strftime("%d/%m/%Y %H:%M") if when else "?"
        out.append(f"[topic {t}, {kind}, {stamp}]\n{body}")
    if skip + count < len(found):
        out.append(
            f"(The result holds entries {skip + 1} to {skip + len(out)} of {len(found)}. "
            f"Call again with skip {skip + count} for the next entries.)"
        )
    elif not out:
        return ToolResult(f"The argument `skip` is past the last entry. Give 0 to {len(found) - 1}.", error=True)
    return ToolResult("\n\n".join(out))


async def topic_rename(args: dict, ctx: ToolContext) -> ToolResult:
    """The topic this run works in, renamed as the person asked (SPEC §4.1): their name stays."""
    from ..titles import clean

    title = clean(" ".join(str(args.get("title", "")).split()))
    if not title:
        return ToolResult(
            f"The argument `title` is empty. Give a short title of a maximum of {topics.MAX_TITLE} characters.",
            error=True,
        )
    if topics.set_title(ctx.account, ctx.task.topic, title, named=True) is None:
        return ToolResult("This request has no topic to rename.", error=True)
    return ToolResult(f"The topic is renamed to “{title}”.")


async def message_user(args: dict, ctx: ToolContext) -> ToolResult:
    text = str(args.get("text", "")).strip()
    if not text:
        return ToolResult("The argument `text` is empty. Give the message to send.", error=True)
    if ctx.send is None:
        return ToolResult("The code cannot send a message to the user at this time.", error=True)
    await ctx.send(text)
    return ToolResult("The message is sent. Continue the request.")


async def current_time(args: dict, ctx: ToolContext) -> ToolResult:
    now = dates.now(ctx)
    return ToolResult(now.strftime(f"%d/%m/%Y %H:%M, a %A ({ctx.config.timezone}, UTC%z)"))


def register(reg: Registry) -> None:
    reg.add(
        Tool(
            "topic_search",
            "Search the topics of the user for a text in the messages, the thinking, the tool calls and the tool "
            "results.",
            params(
                ["number", "text"],
                number={"type": "integer", "description": "The number of the topic, or 0 for all topics"},
                text=string("The text to find"),
                max=integer(f"The maximum number of entries, newest first, 1 to {MAX_FOUND}. The default is 10"),
                skip=integer("The number of entries to pass over first. The default is 0"),
            ),
            topic_search,
        ),
        TOPIC,
    )
    reg.add(
        Tool(
            "topic_rename",
            "Rename the topic of this request. Call only when the user asks for a new name.",
            params(["title"], title=string("The new title of the topic")),
            topic_rename,
        ),
        TOPIC,
    )
    reg.add(
        Tool(
            "message_user",
            "Send a short message to the user and continue the request. Only the answer ends the request.",
            params(["text"], text=string("The message, 1 or 2 sentences")),
            message_user,
        ),
        TOPIC,
    )
    reg.add(
        Tool(
            "current_time",
            "Read the current date and time in the timezone of the household.",
            params(),
            current_time,
        ),
        TOPIC,
    )
