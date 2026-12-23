# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""What the computer does around a reader call: it cuts a result into pieces, builds the reader's message, and
writes the lines of a report that no model writes (the page, what changed on it, the sources, the outline)."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from . import context
from .tools import page_view, scopes

PIECE_CHARS = 6_000
MAX_PIECES = 64
CHANGED_SHOWN = 20
OUTLINE_LINES = 40
LINE_SHOWN = 160
NONE = "NONE"
NOTHING = "Nothing for the brief."
TOO_LARGE = "The result has {chars:,} characters: too large to read. Ask for less with the arguments."
RAN_CODE = re.compile(r"### Ran Playwright code\n```js\n.*?```\n?", re.S)
TITLE = re.compile(r"(?m)^- Page Title: (.*)$")
MAIL = re.compile(r"(?m)^\s*id: (\S+)\n(?:.*\n){0,6}?\s*Date: (.+)$")
LISTED = re.compile(r"(?m)^(?:File )?\[([^\]\n]+)\]\s*(.*)$")
DATE = re.compile(r"\d{4}-\d\d-\d\d(?:[ T]\d\d:\d\d)?")
SOURCE_KINDS = {"email": "email", "calendar": "event", "drive": "file", "whatsapp": "conversation"}
PIECE = "[sha: piece {n} of {of} of the result. A piece that holds nothing of the brief: NONE.]\n"
RESULT = (
    "[sha: the result of the tool call.]\n{result}\n\n"
    "[sha: the brief of that call. An action in it is done. The report holds what the brief asks, from the result.]\n"
    "{brief}"
)
CHANGED = "[sha: the action is done. The result is the page after it. These lines are new on the page.]\n{lines}\n\n"
IMAGE = "[sha: the result is the image.]\n\n[sha: the brief.]\n{brief}"
DONE = {
    "type": "function",
    "function": {
        "name": "done",
        "description": "The tool call of the brief is done already: its result is in the message. Nothing to call.",
        "parameters": {"type": "object", "properties": {}},
    },
}


class TooLarge(Exception):
    pass


@dataclass
class Tab:
    address: str = ""
    lines: tuple[str, ...] | None = None


def snapshot(text: str) -> str:
    m = page_view.YAML.search(text)
    return m.group(1).strip("\n") if m else ""


def cut(text: str, size: int = PIECE_CHARS) -> list[str]:
    parts: list[list[str]] = [[]]
    n = 0
    for line in page_view._pieces(text, size):
        if parts[-1] and n + len(line) + 1 > size:
            last = parts[-1]
            starts = [i for i in range(1, len(last)) if last[i][:1].strip() and not last[i - 1].strip()]
            starts = starts or [i for i in range(1, len(last)) if last[i][:1].strip()]
            at = starts[-1] if starts and sum(len(x) + 1 for x in last[: starts[-1]]) > size // 2 else len(last)
            parts[-1], moved = last[:at], last[at:]
            parts.append(moved)
            n = sum(len(x) + 1 for x in moved)
        parts[-1].append(line)
        n += len(line) + 1
    return ["\n".join(part).strip("\n") for part in parts if "".join(part).strip()]


def pieces(text: str) -> list[str]:
    m = page_view.YAML.search(text)
    if m:
        text = RAN_CODE.sub("", text)
        m = page_view.YAML.search(text)
        head, tail = text[: m.start()], text[m.end() :]
        found = [f"{head}```yaml\n{part}\n```{tail}" for part in page_view.split(m.group(1), PIECE_CHARS * 5 // 6)]
    else:
        found = cut(text) or [text]
    if len(found) > MAX_PIECES:
        raise TooLarge(TOO_LARGE.format(chars=len(text)))
    return found


def changed(tab: Tab, address: str, text: str) -> str:
    if not page_view.YAML.search(text):
        return ""
    lines = tuple(line.strip() for line in snapshot(text).splitlines() if line.strip())
    before, tab.lines = (tab.lines if tab.address == address else None), lines
    tab.address = address
    if before is None:
        return ""
    old, now = set(before), set(lines)
    new = [line for line in lines if line not in old]
    gone = sum(line not in now for line in before)
    if not new and not gone:
        return "Nothing changed on the page."
    shown = new[:CHANGED_SHOWN]
    more = [f"({len(new) - len(shown)} more new lines.)"] if len(new) > len(shown) else []
    return "\n".join([*shown, *more, f"({gone} lines are gone.)"] if gone else [*shown, *more])


def page_lines(address: str, text: str, changes: str) -> str:
    title = TITLE.search(text)
    head = f"Page: {address or 'none open'}" + (f" “{title.group(1).strip()}”" if title else "")
    return head + (f"\nChanged:\n{changes}" if changes else "")


def outline(text: str) -> str:
    found: list[str] = []

    def walk(nodes: list[page_view.Node]) -> None:
        for node in nodes:
            p = node.parsed()
            if p is not None:
                role, name, attrs, _, said = p
                ref = re.search(r"\[ref=[^\]]+\]", attrs)
                address = next((c.line[6:].strip() for c in node.children if c.line.startswith("/url:")), "")
                if role == "heading" and (name or said):
                    found.append(f'heading "{name or said}"')
                elif role in page_view.ACTIONABLE and (ref or address):
                    where = " ".join(filter(None, [ref.group(0) if ref else "", address]))
                    found.append(f'{role} "{name}" {where}'.replace('""', "").replace("  ", " "))
            walk(node.children)

    if page_view.YAML.search(text):
        walk(page_view.tree(snapshot(text)))
    else:
        found = [line.strip()[:LINE_SHOWN] for line in text.splitlines() if line.strip()]
    if not found:
        return ""
    left = [f"({len(found) - OUTLINE_LINES} more lines left out.)"] if len(found) > OUTLINE_LINES else []
    return "\n".join(["The page has:", *found[:OUTLINE_LINES], *left])


def sources(name: str, arguments: str, text: str, address: str) -> list[str]:
    if address:
        return [f"Read: {address}"]
    kind = SOURCE_KINDS.get(name.split("_", 1)[0], "")
    if kind == "email":
        found = [f"email {i}, {when.strip()}" for i, when in MAIL.findall(text)]
    elif kind == "conversation":
        try:
            chat = json.loads(arguments or "{}").get("chat", "")
        except json.JSONDecodeError:
            chat = ""
        found = [f"conversation {chat}"] if chat else []
    else:
        found = []
        for i, rest in LISTED.findall(text) if kind else []:
            when = DATE.search(rest)
            found.append(f"{kind} {i}" + (f", {when.group(0)}" if when else ""))
    return [f"Read: {s}" for s in dict.fromkeys(found)]


def message(piece: str, n: int, of: int, brief: str, changes: str, date: str) -> list[dict]:
    numbered = PIECE.format(n=n, of=of) if of > 1 else ""
    asked = (CHANGED.format(lines=changes) if changes else "") + numbered
    asked += scopes.brief(RESULT, result=piece, brief=brief)
    return [{"role": "system", "content": context.reader_prompt()}, {"role": "user", "content": date + asked}]


def joined(replies: list[str]) -> str:
    said = [r.strip() for r in replies if r.strip() and r.strip().strip(".*`").upper() != NONE]
    return "\n\n".join(said) or NOTHING
