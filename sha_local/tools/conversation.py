# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""topic_search and topic_read over the account's own topics, the topic's name and its compression, messages to the
user and current_time."""

from __future__ import annotations

import asyncio
import bisect
import datetime as dt

from .. import accounts, context, dates, markers, search, topics
from .registry import CHAT_TOPIC, TOPIC, Registry, Tool, ToolContext, ToolResult, bounded, integer, params, string

MAX_FOUND = 100
ENTRY_CHARS = 2_000  # of one entry's lines, so one long page doesn't fill it all
LINE_CHARS = 300  # of one line, around where the text is
MESSAGE_CHARS = 4_000  # a message up to this is found whole
FOUND_CHARS = 16_000  # of one topic_search result
MAX_READ = 50
READ_CHARS = 24_000  # of one topic_read result, whole messages only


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
    """(time, topic, kind, text, position) of each searchable entry of the topics in `wanted`: the messages, the
    model's thinking and tool calls, the tool results as the transcript keeps them. None of a sub-task's: only its
    result. A message's position counts the messages of its topic from 1; the other entries have 0. It reads the
    transcript: call it in another thread."""
    records = account.transcript_records(wanted)
    not_sent = {
        e["item"].get("msg")
        for e in records
        if e.get("kind") == "item"
        and (e.get("item") or {}).get("t") == "msg_state"
        and e["item"].get("state") == "not_sent"
    }
    said: dict[int, int] = {}
    for e in records:
        kind, n = e.get("kind"), accounts.topic_of(e)
        item = (e.get("item") or {}) if kind == "item" else {}
        when = item.get("ts", 0) if kind == "item" else e.get("ts")
        if not n or e.get("sub"):
            continue
        when = accounts.epoch(when) or 0.0
        if kind == "item" and item.get("t") == "msg" and item.get("seq") not in not_sent:
            said[n] = said.get(n, 0) + 1
            who = "user message" if item.get("role") == "me" else "sha message"
            yield when, n, who, str(item.get("text", "")), said[n]
        elif kind == "model" and e.get("side") != "notes":
            if e.get("reasoning"):
                yield when, n, "thinking", str(e["reasoning"]), 0
            for call in e.get("calls") or []:
                yield when, n, f"tool call {call.get('name', '')}", str(call.get("args", "")), 0
        elif kind == "tool":
            yield when, n, f"tool result {e.get('name', '')}", str(e.get("result", "")), 0


def _number(args: dict, ctx: ToolContext, every: str = "") -> tuple[int, set[int]] | ToolResult:
    """The topic a call names and the account's topics: only these are read. `every`: what 0 is for, when the tool
    takes it."""
    try:
        n = int(str(args.get("number", 0) or 0).strip().lstrip("#"))
    except ValueError:
        n = -1
    live = {e["n"] for e in topics.all_topics(ctx.account)}
    if n < 0 or (n == 0 and not every):
        return ToolResult(f"The argument `number` is not valid. Give the number of a topic{every}.", error=True)
    if n and n not in live:
        return ToolResult(f"No topic has the number {n}. Give the number of a topic{every}.", error=True)
    return n, live


def _named(account, n: int) -> str:
    title = markers.neutralise(str((topics.get(account, n) or {}).get("title", "")), markers.STORED)
    return f"topic {n} “{title}”" if title else f"topic {n}"


def _stamp(when: float, ctx: ToolContext) -> str:
    tz = dates.tz(ctx.config) if ctx.config else None
    return dt.datetime.fromtimestamp(when, tz).strftime("%d/%m/%Y %H:%M") if when else "?"


def _search(account, wanted: set[int], pattern) -> tuple[dict[int, int], list[tuple]]:
    """The number of messages of each topic, and the entries that hold the text with their lines, the newest first."""
    messages: dict[int, int] = {}
    found = []
    for entry in _entries(account, wanted):
        messages[entry[1]] = max(messages.get(entry[1], 0), entry[4])
        if lines := _lines(entry[3], pattern):
            found.append((*entry, lines))
    found.sort(key=lambda f: -f[0])
    return messages, found


async def topic_search(args: dict, ctx: ToolContext) -> ToolResult:
    """The entries of a topic of the account, or of all of them, that hold a text: compared as
    the app's filter does, the newest first. Only this account's topics; no address in it counts as shown."""
    named = _number(args, ctx, ", or 0 for all topics")
    if isinstance(named, ToolResult):
        return named
    n, live = named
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
    messages, found = await asyncio.to_thread(_search, ctx.account, {n} if n else live, pattern)
    if not found:
        return ToolResult(f"No entry of {f'topic {n}' if n else 'the topics'} holds the text.", empty=True)
    out, size = [], 0
    for when, t, kind, text, position, lines in found[skip : skip + count]:
        if position and len(text) <= MESSAGE_CHARS:
            body = markers.neutralise(text, markers.STORED)
        else:
            body = markers.neutralise("\n".join(lines), markers.STORED)
            if len(body) > ENTRY_CHARS:
                body = body[:ENTRY_CHARS] + "…"
            if position:
                body += (
                    f"\n(The lines with the text, of a message of {len(text):,} characters. "
                    f"topic_read with first {position} and count 1 gives the message.)"
                )
        what = f"{kind} {position} of {messages[t]}" if position else kind
        entry = f"[{_named(ctx.account, t)}, {what}, {_stamp(when, ctx)}]\n{body}"
        if out and size + len(entry) > FOUND_CHARS:
            break
        out.append(entry)
        size += len(entry)
    if not out:
        return ToolResult(f"The argument `skip` is past the last entry. Give 0 to {len(found) - 1}.", error=True)
    if skip + len(out) < len(found):
        out.append(
            f"(The result holds entries {skip + 1} to {skip + len(out)} of {len(found)}. "
            f"Call again with skip {skip + len(out)} for the next entries.)"
        )
    return ToolResult("\n\n".join(out))


async def topic_read(args: dict, ctx: ToolContext) -> ToolResult:
    """The messages of one topic of the account by position, whole: the person's and sha's, nothing of the steps
    between them. Only this account's topics, as topic_search."""
    named = _number(args, ctx)
    if isinstance(named, ToolResult):
        return named
    n, _ = named
    count = bounded(args, "count", 1, MAX_READ, 10)
    if isinstance(count, ToolResult):
        return count
    said = await asyncio.to_thread(lambda: [e for e in _entries(ctx.account, {n}) if e[4]])
    if not said:
        return ToolResult(f"Topic {n} has no messages.", empty=True)
    first = args.get("first")
    if first is None:
        first = max(1, len(said) - count + 1)
    elif isinstance(first, bool) or not isinstance(first, int) or not 1 <= abs(first) <= len(said):
        return ToolResult(
            f"first: a whole number, 1-{len(said):,}, or -{len(said):,} to -1 from the last message.", error=True
        )
    elif first < 0:
        first += len(said) + 1
    out, size = [], 0
    for when, _, kind, text, position in said[first - 1 : first - 1 + count]:
        entry = f"[{kind} {position}, {_stamp(when, ctx)}]\n{markers.neutralise(text, markers.STORED)}"
        if out and size + len(entry) > READ_CHARS:
            break
        out.append(entry)
        size += len(entry)
    last = first + len(out) - 1
    head = f"[{_named(ctx.account, n)}, messages {first} to {last} of {len(said)}]"
    if len(out) < min(count, len(said) - first + 1):
        out.append(
            f"(The result holds messages {first} to {last}. Call again with first {last + 1} for the next messages.)"
        )
    return ToolResult("\n\n".join([head, *out]))


async def topic_rename(args: dict, ctx: ToolContext) -> ToolResult:
    """The topic this run works in, renamed as the person asked: their name stays."""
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


async def topic_compress(args: dict, ctx: ToolContext) -> ToolResult:
    """The topic this run works in, from its next request on: the gist and its last messages in place of the older
    ones. Only in a request of the person; the topic's messages stay for topic_read and topic_search."""
    gist = str(args.get("gist", "")).strip()
    if not gist:
        return ToolResult("The argument `gist` is empty. Give the gist of the topic.", error=True)
    if ctx.compress is None or not ctx.task.attended or not ctx.task.topic:
        return ToolResult("Only a request of the user compresses its topic.", error=True)
    try:
        await ctx.compress(gist)
    except OSError:
        return ToolResult("The topic is not compressed, because the computer could not write the gist.", error=True)
    return ToolResult(
        f"The topic is compressed. From the next request, the prompt has the gist and the last "
        f"{context.KEPT_MESSAGES} messages. topic_read gives the older messages."
    )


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
            f"results. A message of a maximum of {MESSAGE_CHARS:,} characters comes whole, with its position.",
            params(
                ["number", "text"],
                number={"type": "integer", "description": "The number of the topic, or 0 for all topics"},
                text=string("The text to find"),
                max=integer(f"The maximum number of entries, newest first, 1 to {MAX_FOUND}. The default is 10"),
                skip=integer("The entries to pass over first"),
            ),
            topic_search,
        ),
        TOPIC,
    )
    reg.add(
        Tool(
            "topic_read",
            "Read the messages of a topic of the user by position: whole messages of the user and of sha.",
            params(
                ["number"],
                number={"type": "integer", "description": "The number of the topic"},
                first=integer(
                    "The position of the first message, from 1. A negative value counts from the last message. "
                    "The default is the last `count` messages"
                ),
                count=integer(f"The number of messages, 1 to {MAX_READ}. The default is 10"),
            ),
            topic_read,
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
            "topic_compress",
            "Compress the topic of this request: from the next request, the prompt has the gist and the last "
            f"{context.KEPT_MESSAGES} messages in place of the older messages. Call only when the user asks to "
            "compress or shorten the topic.",
            params(
                ["gist"],
                gist=string(
                    "What the user wants, the decisions, the open tasks and the schedules. "
                    "Each text in work, word for word"
                ),
            ),
            topic_compress,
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
        CHAT_TOPIC,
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
