# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""The page as the model reads it (SPEC §3.4.70-71): Playwright's snapshot, its YAML as it is
less the lines that say nothing, in parts when it's long.

The snapshot is the format models working through Playwright MCP were trained on: roles, names, references,
`/url:` lines, nesting. sha's own view (words and `[label](ref)`, 2026-11 to 2026-12-04) was a quarter of the size
but a format no model had seen, and it lost what nesting says (Google's result titles came apart from their
links, and the model wrote addresses instead). A long page comes in parts it reads on with browser_read_more,
never cut. The harness keeps the whole snapshot for its own checks (refs, labels, sign-in forms, cookie banners)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urljoin

from ..context import CHARS_PER_TOKEN
from .registry import Outside, ToolContext, ToolResult

PART_TOKENS = 8_000  # one part of a long page
PART_CHARS = int(PART_TOKENS * CHARS_PER_TOKEN)
YAML = re.compile(r"```yaml\n(.*?)(?:```|\Z)", re.S)
# Containers with no name, no text and nothing to click: their line says nothing, their children say it all
WRAPPERS = {"generic", "group", "none", "presentation"}
# Leaves that say nothing without a name or a text
EMPTY_LEAVES = WRAPPERS | {"img", "separator"}
# Roles that are clicked or typed into: their reference is how the model acts on them, and [cursor=pointer] on
# them says nothing new
ACTIONABLE = {
    "link", "button", "tab", "option", "menuitem", "menuitemcheckbox", "menuitemradio", "treeitem", "checkbox",
    "radio", "switch", "textbox", "searchbox", "combobox", "spinbutton", "slider", "listbox",
}  # fmt: skip
POINTER = " [cursor=pointer]"
REF_ATTR = re.compile(r" \[ref=[^\]]+\]")
ROLE = re.compile(r'^(\w+)( "(?:[^"\\]|\\.)*")?((?: \[[^\]]*\])*)(:?)(.*)$')
URL_LINE = re.compile(r'^/url: (["\']?)(.*)\1$')
LONG_URL = 80  # an address longer than this is shortened
SHORT_VALUE = 24  # a query value up to this long stays


@dataclass
class Node:
    """One line of the snapshot (without its indent and "- "), and the lines indented under it."""

    line: str
    children: list[Node] = field(default_factory=list)

    def parsed(self):
        """(role, name, attrs, has_children, text), or None for a line that isn't an element (`/url: …`)."""
        body = self.line
        if body.startswith("'") and body.endswith("':"):  # a YAML-quoted key: 'heading "a: b" [ref=e3]':
            body = body[1:-2].replace("''", "'") + ":"
        r = ROLE.match(body)
        if not r or body.startswith("/"):
            return None
        name = r.group(2)[2:-1].replace('\\"', '"') if r.group(2) else ""
        text = r.group(5).strip()
        if text.startswith(" ") or text.startswith(":"):
            text = text[1:].strip()
        return r.group(1), name, r.group(3), r.group(4) == ":", unquote(text)


def unquote(text: str) -> str:
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return text[1:-1].replace("''", "'") if text[0] == "'" else text[1:-1].replace('\\"', '"')
    return text


def tree(snapshot: str) -> list[Node]:
    """The snapshot's lines as a tree, by indentation (Playwright's YAML nests by indent only)."""
    roots: list[Node] = []
    stack: list[tuple[int, Node]] = []
    for raw in snapshot.splitlines():
        if not raw.strip():
            continue
        indent = len(raw) - len(raw.lstrip())
        node = Node(raw.strip().removeprefix("- ") if raw.strip().startswith("- ") else raw.strip())
        while stack and stack[-1][0] >= indent:
            stack.pop()
        (stack[-1][1].children if stack else roots).append(node)
        stack.append((indent, node))
    return roots


def emit(nodes: list[Node], depth: int = 0) -> list[str]:
    out = []
    for node in nodes:
        out.append("  " * depth + "- " + node.line)
        out += emit(node.children, depth + 1)
    return out


def shorten(url: str) -> str:
    """An address as the model reads it: past LONG_URL characters, the query keeps its short values and the rest
    is "…" (Google's tracking, its /goto tokens: 39% of a results page, 2026-12-04); a long fragment is "#…"."""
    if len(url) <= LONG_URL:
        return url
    base, _, fragment = url.partition("#")
    path, q, query = base.partition("?")
    kept = [p for p in query.split("&") if p and len(p.partition("=")[2]) <= SHORT_VALUE] if q else []
    cut = q and len(kept) < len([p for p in query.split("&") if p])
    out = path + ("?" + "&".join(kept) if kept else "?" if cut else "") + ("…" if cut and kept else "…" if cut else "")
    if fragment:
        out += "#" + fragment if len(fragment) <= SHORT_VALUE else "#…"
    return out if out != url else url


def prune(snapshot: str, short: dict[str, str] | None = None) -> str:
    """Playwright's snapshot as it is (its YAML: roles, names, references, `/url:` lines, nesting), less what says
    nothing (2026-12-04, the owner: "YAML consistency must be kept… compress by removing useless lines"; a view of
    sha's own, words and `[label](ref)`, was a format no model had seen, and lost which title a link had):
    - a container with no name, no text and nothing to click (`- generic [ref=e12]:`) goes, its children up a level;
    - a leaf with no name and no text (`- generic [ref=e3]`, `- img`) goes;
    - a text that an enclosing element's name already says goes (a result's title under its link);
    - `[ref=…]` stays only where it's acted on: what is clicked or typed into, or marked `[cursor=pointer]`;
    - `[cursor=pointer]` goes where the role already says it's clicked (a link, a button);
    - a long `/url:` keeps its path and short query values, the rest "…" (`short`: each shortened address → the
      page's own, so one copied from the view still opens the link the page had).
    Every line kept is Playwright's, those attributes aside; only indentation changes."""
    return "\n".join(emit(_prune(tree(snapshot), [], short)))


def _prune(nodes: list[Node], names: list[str], short: dict[str, str] | None) -> list[Node]:
    out: list[Node] = []
    for node in nodes:
        p = node.parsed()
        if p is None:
            if m := URL_LINE.match(node.line):
                quote, url = m.group(1), m.group(2)
                cut = shorten(url)
                if cut != url:
                    if short is not None:
                        short[cut] = url
                    node = Node(f"/url: {quote}{cut}{quote}", node.children)
            out.append(node)
            continue
        role, name, attrs, _, text = p
        pointer = POINTER in attrs
        if not name and not text and not pointer:
            if role in WRAPPERS and node.children:
                out += _prune(node.children, names, short)
                continue
            if role in EMPTY_LEAVES and not node.children:
                continue
        if text and not name and not node.children and any(text in n for n in names):
            continue  # said already by an element it's in
        line = node.line
        if role not in ACTIONABLE and not pointer:
            line = REF_ATTR.sub("", line, count=1)
        if role in ACTIONABLE and pointer:
            line = line.replace(POINTER, "", 1)
        out.append(Node(line, _prune(node.children, [*names, name] if name else names, short)))
    return out


def view(text: str, short: dict[str, str] | None = None) -> tuple[str, list[str]]:
    """A browser result for the model: its snapshot pruned, and the parts of a long page after the first."""
    m = YAML.search(text)
    if not m:
        if len(text) > PART_CHARS:  # not a page (a find, a script's output): only the start
            return text[:PART_CHARS] + "\n[… cut to fit]", []
        return text, []
    head, tail = text[: m.start()], text[m.end() :]
    parts = split(prune(m.group(1), short), PART_CHARS)
    first = head + "```yaml\n" + parts[0] + "\n```" + tail
    if len(parts) > 1:
        first += more(1, len(parts))
    return first, parts


def split(body: str, size: int) -> list[str]:
    """Whole lines, about `size` characters a part (cut before a shallow item when one comes within a fifth more),
    each part valid YAML: a part that starts inside a block starts with that block's parent lines, as the part
    before had them."""
    parts: list[list[str]] = [[]]
    parents: list[tuple[int, str]] = []  # the lines above the current one, by indent
    n = 0
    for line in body.splitlines():
        indent = len(line) - len(line.lstrip())
        while parents and parents[-1][0] >= indent:
            parents.pop()
        if parts[-1] and n + len(line) + 1 > size and (indent <= 4 or n > size * 1.2):
            parts.append([p for _, p in parents])
            n = sum(len(p) + 1 for p in parts[-1])
        parts[-1].append(line[:size])
        n += len(line) + 1
        if line.rstrip().endswith(":"):
            parents.append((indent, line))
    return ["\n".join(part) for part in parts]


def more(shown: int, total: int) -> str:
    return (
        f"\n[Part {shown} of {total} of this page. The rest isn't shown yet: read it with browser_read_more "
        f"(part {shown + 1}) before you say something isn't on the page.]"
    )


def for_model(ctx: ToolContext, result: ToolResult) -> None:
    """After the harness read the whole page (refs, sign-in forms, banners): what the model gets of it."""
    short: dict[str, str] = {}
    text, parts = view(result.text, short)
    result.text = text
    base = ctx.task.page_url  # the page facts (browser_page.read_page)
    for cut, url in short.items():  # an address copied from the view opens the page's own (guard.open_address)
        ctx.task.short_urls[urljoin(base, cut)] = urljoin(base, url)
    if parts:  # a page with no snapshot (a tab list, a find) leaves the parts of the last page as they were
        ctx.task.page_parts, ctx.task.parts_url, ctx.task.parts_fence = parts, ctx.task.page_url, "yaml"


async def browser_read_more(args: dict, ctx: ToolContext) -> ToolResult:
    parts = ctx.task.page_parts
    try:
        n = int(args.get("part", 2))
    except (TypeError, ValueError):
        n = 2
    if len(parts) < 2:
        return ToolResult("The latest page was shown whole: there's no more of it.", error=True)
    if not 2 <= n <= len(parts):
        return ToolResult(f"The latest page has parts 1 to {len(parts)}.", error=True)
    tail = more(n, len(parts)) if n < len(parts) else f"\n[Part {n} of {n}: the end of this page.]"
    url, fence = ctx.task.parts_url or ctx.task.page_url, ctx.task.parts_fence
    return ToolResult(
        f"- Page URL: {url}\n```{fence}\n{parts[n - 1]}\n```{tail}",
        kind="page",
        outside=[Outside(parts[n - 1], base=url)],
    )
