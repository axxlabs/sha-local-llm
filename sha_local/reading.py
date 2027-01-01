# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""What the computer does around a reader call: it cuts a result into pieces, builds the reader's message, and
writes the lines of a report that no model writes (the page, what changed on it, the sources, the outline)."""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass
from typing import TYPE_CHECKING

from . import context
from .markers import neutralise
from .tools import page_view, scopes

if TYPE_CHECKING:
    from .tools.registry import Outside

PIECE_CHARS = 24_000
MAX_PIECES = 64
CHANGED_SHOWN = 20
OUTLINE_LINES = 40
LINE_SHOWN = 160
NONE = "NONE"
INJECTION = "INJECTION: "
HELD_INJECTION = "The {source} held text addressed to an AI. What held it is left out. Only the user lets it in."
QUOTE_MIN = 8
QUOTE_SHOWN = 200
UNCHANGED = "Nothing changed on the page."
NOTHING = "Nothing found for extract."
GIVEN = "The reader gave {got} of the {of} entries. filter gets an entry by its text."
TOO_LARGE = "The result has {chars:,} characters: too large for the reader. Get a smaller part of it."
ARTICLE_TOO_LARGE = "The article has {chars:,} characters: too large to return whole. Call web_page with extract."
RAN_CODE = re.compile(r"### Ran Playwright code\n```js\n.*?```\n?", re.S)
TITLE = re.compile(r"(?m)^- Page Title: (.*)$")
DATE = re.compile(r"\d{4}-\d\d-\d\d(?:[ T]\d\d:\d\d)?")
MAIL_DATE = re.compile(r"(?:[A-Z][a-z]{2}, )?\d{1,2} [A-Z][a-z]{2} \d{4} \d\d:\d\d(?::\d\d)?(?: [+-]\d{4})?")
CODE_LABEL = re.compile(
    r"(?im)^(?=\s*(?:(?:read|page|changed|did|call \d+)\s*:|the page has:|the refs in this result"
    r"|the (?:page|result) held))"
)
CHAT_SHOWN = 80
PIECE = (
    "[sha: this is part {n} of {of} of the result. When this part holds nothing of what the line asks, reply NONE.]\n"
)
RESULT = (
    "[sha: the result of the tool call starts here.]\n{result}\n[sha: the result ends here.]\n\n"
    "[sha: the next line says what to extract from the result.]\n"
    "Extract: {brief}"
)
CHANGED = "[sha: these lines are new on the page.]\n{lines}\n\n"
DONE = {
    "type": "function",
    "function": {
        "name": "done",
        "description": "The tool call ran, and its result is in the message. Call no tool.",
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


ENTRY = re.compile(r"\s*- '?(listitem|row|article)\b")
AROUND = re.compile(r"- '?(navigation|contentinfo|complementary)\b")
HEADER_ROW = "- columnheader"
LISTED_LINE = re.compile(r"\[[^\]\n]+\] |Free ")
MAIL_BLOCK = "mailbox: "
REF = re.compile(r"\b(?:f\d+)?e\d+\b")
REF_LINE = re.compile(r"(?m)^\s*- (.*\[ref=((?:f\d+)?e\d+)\].*?):?$")
STATUS = re.compile(r"(?m)^- HTTP status: (\d+)")
SHORT_PAGE_LINES = 20
FROM_ENTRIES = 3
FOUND_CHARS = 6_000
ENTRY_LINES = 25
NOT_FOUND = "No line of the page holds “{text}”."
FOUND_MORE = "({more} more entries hold the text. Give a longer text to get fewer entries.)"


def below(lines: list[str], i: int) -> int:
    indent = len(lines[i]) - len(lines[i].lstrip())
    j = i + 1
    while j < len(lines) and (not lines[j].strip() or len(lines[j]) - len(lines[j].lstrip()) > indent):
        j += 1
    return j


def without(body: str, gone) -> str:
    lines, out, i = body.splitlines(), [], 0
    while i < len(lines):
        if gone(lines, i):
            i = below(lines, i)
        else:
            out.append(lines[i])
            i += 1
    return "\n".join(out)


NO_ENTRY = "No entry of the result holds “{text}”."


HEADING = re.compile(r"\s*- '?heading\b")
LEVEL = re.compile(r"\[level=(\d)\]")


def sections(lines: list[str], wanted: str) -> set[int]:
    """The lines of each section whose heading holds `wanted`: from the heading to the next heading of its level or
    above."""
    heads = [
        (i, int(m.group(1)) if (m := LEVEL.search(line)) else 1) for i, line in enumerate(lines) if HEADING.match(line)
    ]
    under: set[int] = set()
    for n, (i, level) in enumerate(heads):
        if wanted in lines[i].lower():
            under.update(range(i, next((j for j, other in heads[n + 1 :] if other <= level), len(lines))))
    return under


def only(text: str, needle: str, most: int = 0, each_line: bool = False) -> str:
    """The result with only its entries that hold `needle`; whole when none holds it, or more than `most` do."""
    found, kept = entries(text, needle, each_line)
    return found if kept and not (most and kept > most) else text


def entries(text: str, needle: str, each_line: bool = False) -> tuple[str, int]:
    wanted = needle.strip().lower()
    if not wanted:
        return text, 0
    kept = 0

    def held(entry: str) -> bool:
        nonlocal kept
        kept += wanted in entry.lower()
        return wanted in entry.lower()

    m = page_view.YAML.search(text)
    if m:
        under = sections(m.group(1).splitlines(), wanted)

        def gone(lines: list[str], i: int) -> bool:
            entry = "\n".join(lines[i : below(lines, i)])
            return bool(ENTRY.match(lines[i])) and i not in under and HEADER_ROW not in entry and not held(entry)

        found = text[: m.start(1)] + without(m.group(1), gone) + "\n" + text[m.end(1) :]
    elif MAIL_BLOCK in text:
        head, *blocks = re.split(rf"(?m)^(?={MAIL_BLOCK})", text)
        found = head + "".join(block for block in blocks if held(block))
    else:
        listed = (lambda line: True) if each_line else LISTED_LINE.match
        found = "\n".join(line for line in text.splitlines() if not listed(line) or held(line))
    return found, kept


def indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def above(lines: list[str], i: int, wanted) -> int | None:
    """The nearest line that holds line `i` (itself first) and that `wanted` takes."""
    depth = indent(lines[i]) + 1
    for j in range(i, -1, -1):
        if lines[j].strip() and indent(lines[j]) < depth:
            depth = indent(lines[j])
            if wanted(lines[j]):
                return j
    return None


def entry(lines: list[str], i: int) -> str:
    """The entry of the page that holds line `i`, whole; outside an entry, the line after the nearest element with
    a reference."""
    start = above(lines, i, ENTRY.match)
    if start is None:
        held = above(lines, i, lambda line: "[ref=" in line)
        own = lines[i].strip()[:LINE_SHOWN]
        return own if held in (None, i) else f"{lines[held].strip()[:LINE_SHOWN]}\n  {own}"
    block = [line[indent(lines[start]) :] for line in lines[start : below(lines, start)] if line.strip()]
    left = [f"  (This entry has {len(block) - ENTRY_LINES} more lines.)"] if len(block) > ENTRY_LINES else []
    return "\n".join([*block[:ENTRY_LINES], *left])


def found(text: str, needle: str) -> str:
    """The entries of a page that hold `needle`, whole, with their element references, as the page has them."""
    lines = snapshot(text).splitlines()
    wanted = " ".join(needle.lower().split())

    def holding(test) -> list[int]:
        said = (line.strip().removeprefix("- ").partition(" ")[2] for line in lines)
        return [i for i, text in enumerate(said) if test(" ".join(text.lower().split()))]

    at = holding(lambda line: wanted in line) or holding(lambda line: all(word in line for word in wanted.split()))
    held = list(dict.fromkeys(entry(lines, i) for i in at))
    if not held:
        return "\n".join(filter(None, [NOT_FOUND.format(text=needle.strip()), outline(text)]))
    shown: list[str] = []
    for block in held:
        if shown and sum(map(len, shown)) + len(block) > FOUND_CHARS:
            break
        shown.append(block)
    more = [FOUND_MORE.format(more=len(held) - len(shown))] if len(held) > len(shown) else []
    return "\n".join([*shown, *more])


FLAG = re.compile(r"^[\s>*_#•-]*INJECTION[*_]*:[*_]*\s*(.*?)[*_]*\s*$")


def dense(text: str) -> str:
    return "".join(text.split())


def flags(reply: str, piece: str, parts: list[Outside]) -> tuple[str, dict[str, Outside], int]:
    """The reader's text without its injection lines (plain, in a list, quoted or bold), each verified quote with the
    outside part that holds it, and how many quotes were not verified: not in the piece, or only in words of the
    computer."""
    lines = reply.splitlines()
    quotes = [m.group(1).strip("\"“”'` ") for line in lines if (m := FLAG.match(line))]
    held, real, dropped = dense(piece), {}, 0
    for q in quotes:
        w = dense(q)
        part = next((p for p in parts if w in dense(neutralise(p.text))), None) if len(w) >= QUOTE_MIN else None
        if part is not None and w in held:
            real.setdefault(q[:QUOTE_SHOWN], part)
        else:
            dropped += 1
    said = "\n".join(line for line in lines if not FLAG.match(line)).strip()
    return (said or NONE if quotes else said), real, dropped


ASIDE = re.compile(r"[\s\"'“”‘’`*_]")
LIST_MARK = re.compile(r"^\s*(?:[-•>]|\d+[.)])\s+")
REPLY_TOKENS_FLOOR = 256
REPLY_BYTES_PER_TOKEN = 2


def is_none(reply: str) -> bool:
    return reply.strip().strip(".*`").upper() == NONE


def on_piece(reply: str, piece: str) -> tuple[str, int]:
    """The reply with only its lines that the piece holds, spaces, quotes and emphasis marks aside, each at most as
    many times as the piece holds it; and how many lines were left out. NONE when no line is left."""
    if is_none(reply):
        return NONE, 0
    held, taken, kept, lines = ASIDE.sub("", piece), Counter(), [], [x for x in reply.splitlines() if x.strip()]
    for line in lines:
        forms = (ASIDE.sub("", line), ASIDE.sub("", LIST_MARK.sub("", line)))
        found = next((form for form in forms if form and form in held), "")
        if found and taken[found] < held.count(found):
            taken[found] += 1
            kept.append(line)
    return "\n".join(kept) or NONE, len(lines) - len(kept)


def still(said: str, text: str, parts: list[Outside]) -> str:
    """The lines of `said` that the text holds outside the parts left out, each looked for after the line before it,
    compared as `on_piece` compares."""
    whole = ASIDE.sub("", text)
    gone = {ASIDE.sub("", neutralise(p.text)) for p in parts} - {""}
    cuts = [m.span() for words in gone for m in re.finditer(re.escape(words), whole)]
    kept, at = [], 0
    for line in said.splitlines():
        forms = [f for f in (ASIDE.sub("", line), ASIDE.sub("", LIST_MARK.sub("", line))) if f]
        found = next(((i, f) for f in forms for i in (whole.find(f, at), whole.find(f)) if i >= 0), None)
        if found is None:
            continue
        start, at = found[0], found[0] + len(found[1])
        if not any(start < end and begin < at for begin, end in cuts):
            kept.append(line)
    return "\n".join(kept)


def given(said: str, listing: str) -> str:
    """The line that counts the entries of a listing that the reader's text gives, when it leaves one out: an entry
    is given when it holds a line of the text, compared as `on_piece` compares."""
    forms = {ASIDE.sub("", form) for line in said.splitlines() for form in (line, LIST_MARK.sub("", line))} - {""}
    listed = [ASIDE.sub("", line) for line in listing.splitlines() if line.strip()]
    got = sum(any(form in entry for form in forms) for entry in listed)
    return GIVEN.format(got=got, of=len(listed)) if got < len(listed) else ""


def reply_tokens(piece: str, most: int) -> int:
    """A reply copies lines of its piece, so it is never longer than the piece."""
    return min(most, max(REPLY_TOKENS_FLOOR, len(piece.encode()) // REPLY_BYTES_PER_TOKEN))


def echoes(reply: str, brief: str) -> bool:
    said, asked = (" ".join(re.sub(r"[`*\"']", "", t).lower().split()) for t in (reply, brief))
    return bool(asked) and asked in said and not re.search(r"\w", said.replace(asked, "").replace("report", ""))


def narrowed(body: str) -> str:
    return without(body, lambda lines, i: bool(AROUND.match(lines[i].lstrip())))


def checked(said: str, text: str) -> str:
    known = {ref: line.strip() for line, ref in REF_LINE.findall(text)}
    named = list(dict.fromkeys(REF.findall(said)))
    if not named or not known:
        return ""
    lines = (f"{ref}: {known.get(ref, 'not on the page')}" for ref in named)
    return "\n".join(["The refs in this result, as the page has them:", *lines])


def pieces(text: str) -> list[str]:
    m = page_view.YAML.search(text)
    if m:
        text = RAN_CODE.sub("", text)
        m = page_view.YAML.search(text)
        head, tail = text[: m.start()], text[m.end() :]
        parts = page_view.split(m.group(1), PIECE_CHARS)
        parts = page_view.split(narrowed(m.group(1)), PIECE_CHARS) if len(parts) > 1 else parts
        found = [f"{head}```yaml\n{part}\n```{tail}" for part in parts]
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
        return UNCHANGED
    shown = new[:CHANGED_SHOWN]
    more = [f"({len(new) - len(shown)} more new lines.)"] if len(new) > len(shown) else []
    return "\n".join([*shown, *more, f"({gone} lines are gone.)"] if gone else [*shown, *more])


def unlabelled(text: str) -> str:
    """Outside text with each line that starts like a line the computer writes quoted, so it never reads as one."""
    return CODE_LABEL.sub("> ", text)


def page_lines(address: str, text: str, changes: str) -> str:
    title = TITLE.search(text)
    status = STATUS.search(text)
    head = f"Page: {address or 'none open'}" + (f" “{title.group(1).strip()[:LINE_SHOWN]}”" if title else "")
    head += f", HTTP status {status.group(1)}" if status else ""
    return head + (f"\nChanged:\n{unlabelled(changes)}" if changes else "")


def outline(text: str) -> str:
    found: list[str] = []
    short = len(snapshot(text).splitlines()) <= SHORT_PAGE_LINES

    def walk(nodes: list[page_view.Node]) -> None:
        for node in nodes:
            p = node.parsed()
            if p is not None:
                role, name, attrs, _, said = p
                if (short or role in ("alert", "status")) and said and role not in page_view.ACTIONABLE | {"heading"}:
                    found.append(f"{role}: {said}"[:LINE_SHOWN])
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
    return "\n".join(["The page has:", *map(unlabelled, found[:OUTLINE_LINES]), *left])


def sources(name: str, arguments: str, read: list[tuple[str, str]], address: str) -> list[str]:
    """The Read lines of a report: from the address or the ids the tool itself read, never from the text it got."""
    if address:
        return [f"Read: {address}"]
    if name.startswith("whatsapp_"):
        try:
            chat = " ".join(str(json.loads(arguments or "{}").get("chat", "")).split())[:CHAT_SHOWN]
        except (json.JSONDecodeError, AttributeError):
            chat = ""
        read = [(f"conversation {chat}", "")] if chat else []
    found = []
    for what, when in read:
        dated = DATE.search(when) or MAIL_DATE.search(when)
        found.append(what + (f", {dated.group(0)}" if dated else ""))
    return [f"Read: {s}" for s in dict.fromkeys(found)]


def message(piece: str, n: int, of: int, brief: str, changes: str, date: str) -> list[dict]:
    numbered = PIECE.format(n=n, of=of) if of > 1 else ""
    asked = (CHANGED.format(lines=changes) if changes else "") + numbered
    asked += scopes.brief(RESULT, result=piece, brief=brief)
    return [{"role": "system", "content": context.reader_prompt()}, {"role": "user", "content": date + asked}]


def joined(replies: list[str]) -> str:
    said = [r.strip() for r in replies if r.strip() and not is_none(r)]
    return "\n\n".join(said) or NOTHING
