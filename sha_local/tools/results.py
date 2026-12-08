# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""Stored tool results (SPEC §4.2.11-14): each result of a task, whole, under a handle (`r7`).

The prompt holds a result until a cut (context.cut) leaves a stub in its place: its handle and its first lines.
`result_read` gives a stored result back, whole or the lines that hold a word, without fetching anything again.
Results are kept per topic in the account's encrypted data (`results/<topic>.jsonl`, an append-only log like the
transcript), the newest KEPT of each topic, for as long as the topic's turns are in the context: a later request
in the topic ("continue") reads them by the handles its earlier request left.

A stored result is what the model was given: already neutralised and with sign-in values hidden (`Registry.call`).
Short results (under MIN_CHARS) aren't stored: they stay whole in the task and in the request's details.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

from ..accounts import Account
from .registry import Outside, Registry, Tool, ToolContext, ToolResult, params, string

NAME = "result_read"
MIN_CHARS = 400  # a result this long gets a handle; a shorter one costs less whole than its stub
KEPT = 100  # a topic's stored results: the newest
GIST_CHARS = 200  # of a result's first lines, in its stub
MAX_READ = 26_000  # characters result_read returns: one part of a long page is 25,600
AROUND = 2  # lines shown before and after each line that holds `find`
HANDLE = re.compile(r"r[1-9]\d{0,5}")
STUB = "[result {handle}, cut. result_read {handle} reads it again.]"
SIZED = "[result {handle}, {tokens:,} tokens, cut. result_read {handle} reads it again.]"
UNSEEN = "[result {handle}, {tokens:,} tokens, not shown. result_read {handle} reads it.]"
NO_ROOM = "[result {handle}, {tokens:,} tokens, not shown. Room: {room:,} tokens. result_read {handle} with find.]"


def path(account: Account, topic: int) -> Path:
    return account.dir / "results" / f"{int(topic)}.jsonl"


def _records(account: Account, topic: int) -> list[dict]:
    out = []
    for line in account.vault.records(path(account, topic)):
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


class Store:
    """One run's way to store results in its topic: handles count on from the topic's last. Sub-tasks (a
    `for_each`'s items, a `delegate`) share their parent's."""

    def __init__(self, account: Account, topic: int) -> None:
        self.account, self.topic = account, topic
        self._next: int | None = None  # read from the topic's log on the first result
        self.count = 0  # results this run stored (its items' included): the context bar's "kept" (SPEC §7.4)

    def put(self, name: str, args: str, text: str, outside: list[Outside] | None = None) -> str:
        """Store a result; its handle, or "" when it's too short to need one."""
        if len(text) < MIN_CHARS:
            return ""
        if self._next is None:
            last = max((int(str(r.get("h", "r0"))[1:] or 0) for r in _records(self.account, self.topic)), default=0)
            self._next = last + 1
        handle = f"r{self._next}"
        self._next += 1
        self.count += 1
        record = {"h": handle, "t": int(time.time()), "name": name, "args": args[:2000], "text": text}
        if outside:  # its outside parts, so read again it shows the same addresses and no others (SPEC 5.2.47)
            parts = [{"text": o.text, "base": o.base} | ({"origin": o.origin} if o.origin else {}) for o in outside]
            record["outside"] = parts
        self.account.vault.append(path(self.account, self.topic), json.dumps(record, ensure_ascii=False).encode())
        return handle


def get(account: Account, topic: int, handle: str) -> dict | None:
    """A stored result of the topic, by its handle."""
    return next((r for r in reversed(_records(account, topic)) if r.get("h") == handle), None)


def gist(text: str) -> str:
    """A result's first lines, on one line: what its stub says it was."""
    return " ".join(" ".join(text.split("\n")[:3]).split())[:GIST_CHARS]


def stub(handle: str, text: str, tokens: int = 0, finding: str = "") -> str:
    """What stands in the prompt for a result that was cut: its handle, its size, how to read it again, and what a
    wakeup's report found in it, else its first lines (SPEC §4.2.12)."""
    head = SIZED.format(handle=handle, tokens=tokens) if tokens else STUB.format(handle=handle)
    return f"{head}\n{finding or gist(text)}"


def unseen(handle: str, tokens: int, room: int | None = None) -> str:
    """What stands in the prompt for a result that never fit: its handle and its size; read again, the room there
    is and `find`. No first lines: the model never read it."""
    if room is None:
        return UNSEEN.format(handle=handle, tokens=tokens)
    return NO_ROOM.format(handle=handle, tokens=tokens, room=room)


def prune(account: Account, topic: int) -> None:
    """After a run: the topic keeps its newest KEPT results."""
    file = path(account, topic)
    records = account.vault.records(file)
    if len(records) > KEPT:
        account.vault.rewrite(file, records[-KEPT:])


def forget(account: Account, topic: int) -> None:
    """A topic's stored results go with it (Delete topic)."""
    account.vault.rewrite(path(account, topic), [])


def sweep(account: Account, live: set[int]) -> None:
    """Delete the stored results of every topic not in `live` (the topics with turns in the context): a handle
    is only ever seen in a topic's turns, so results outlive nothing that could name them."""
    folder = account.dir / "results"
    if not folder.is_dir():
        return
    for file in folder.glob("*.jsonl"):
        if not file.stem.isdigit() or int(file.stem) not in live:
            account.vault.rewrite(file, [])


def older(account: Account, cutoff: float) -> bool:
    """Delete the results stored before `cutoff` (the person's history length, SPEC §3.8.10-15). True if any went."""
    folder = account.dir / "results"
    changed = False
    for file in folder.glob("*.jsonl") if folder.is_dir() else []:
        records = account.vault.records(file)
        kept = [r for r in records if _stored(r) >= cutoff]
        if len(kept) < len(records):
            account.vault.rewrite(file, kept)
            changed = True
    return changed


def _stored(record: bytes) -> float:
    try:
        return float(json.loads(record).get("t", 0))
    except (ValueError, TypeError, AttributeError):
        return 0.0


def clear(account: Account) -> None:
    """Every stored result (Clear history)."""
    sweep(account, set())


def _matching(text: str, find: str) -> str:
    """The lines holding `find` (any case), each with the lines around it."""
    lines = text.split("\n")
    needle = find.lower()
    keep: set[int] = set()
    for i, line in enumerate(lines):
        if needle in line.lower():
            keep.update(range(max(0, i - AROUND), min(len(lines), i + AROUND + 1)))
    out, last = [], -1
    for i in sorted(keep):
        if last >= 0 and i > last + 1:
            out.append("…")
        out.append(lines[i])
        last = i
    return "\n".join(out)


async def result_read(args: dict, ctx: ToolContext) -> ToolResult:
    handle = str(args.get("id", "")).strip().lower().strip("[]., ")
    if not HANDLE.fullmatch(handle):
        return ToolResult("id: a result's handle, like r7.", error=True)
    record = get(ctx.account, ctx.task.topic, handle)
    if record is None:
        return ToolResult(f"{handle} isn't kept. Get it again with the tool that made it.", error=True)
    text = str(record.get("text", ""))
    parts = [p for p in record.get("outside") or [] if isinstance(p, dict)]
    outside = [Outside(str(p.get("text", "")), str(p.get("base", "")), str(p.get("origin", ""))) for p in parts]
    find = str(args.get("find", "")).strip()
    if find:
        found = _matching(text, find)
        if not found:
            return ToolResult(f"“{find}” isn't in {handle}.")
        text = found
    if len(text) > MAX_READ:
        text = text[:MAX_READ] + "\n[… cut to fit: use find]"
    # Read whole, it is that result again: cut later, its stub names the same handle
    return ToolResult(text, kind="page", handle="" if find else handle, outside=outside)


def register(reg: Registry) -> None:
    reg.add(
        Tool(
            NAME,
            "Read a cut result again by its handle.",
            params(["id"], id=string("The handle, like r7"), find=string("Only the lines with this text")),
            result_read,
        )
    )
