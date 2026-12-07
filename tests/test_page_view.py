# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""The page the model reads (SPEC §3.4): Playwright's snapshot less the lines that say nothing, valid YAML, a long
page in parts, the whole one for the harness."""

import mcp.types as mt
import yaml

from sha_local.policy import addresses
from sha_local.tools.browser_page import call_with_snapshot, normalise_targets
from sha_local.tools.page_view import PART_CHARS, browser_read_more, prune, shorten, split, view
from sha_local.tools.registry import TaskState, ToolContext

from .conftest import person

PRODUCT = """- listitem [ref=e20]:
  - link "view product details for Kitchen Foil 30m" [ref=e21] [cursor=pointer]:
    - /url: /ecom/products/kitchen-foil/123
    - img "Kitchen Foil 30m" [ref=e22]
  - heading "Kitchen Foil 30m" [level=2] [ref=e23]
  - generic [ref=e24]: 30Metre
  - text: Item price
  - generic [ref=e25]: £5.30
  - button "Add Kitchen Foil 30m to trolley" [ref=e26] [cursor=pointer]: Add
  - checkbox "Add Kitchen Foil 30m to favourites" [checked] [ref=e27]
  - textbox "Quantity" [ref=e28]: "1"
  - 'link "Help: delivery" [ref=e29] [cursor=pointer]':
    - /url: /help"""


def page(yaml: str, url: str = "https://shop.example/foil") -> str:
    return f"### Page\n- Page URL: {url}\n### Snapshot\n```yaml\n{yaml}\n```"


def test_the_page_is_playwrights_yaml_less_the_lines_that_say_nothing():
    """2026-12-04, the owner: YAML consistency must be kept; compress by removing useless lines."""
    wrapped = (
        "- generic [ref=e1]:\n"
        "  - generic [ref=e2]:\n"
        '    - link "Kitchen Foil 30m" [ref=e3] [cursor=pointer]:\n'
        "      - /url: /foil\n"
        "      - generic [ref=e4]\n"
        "      - generic [ref=e8]: Kitchen Foil 30m\n"
        "  - generic [ref=e5]: £5.30\n"
        "- img [ref=e6]\n"
        '- generic "Archived" [ref=e7] [cursor=pointer]'
    )
    assert prune(wrapped).splitlines() == [
        '- link "Kitchen Foil 30m" [ref=e3]:',  # its nameless boxes gone; [cursor=pointer] says nothing on a link
        "  - /url: /foil",  # the title under it, said by its name already, gone
        "- generic: £5.30",  # a text stays; no reference: it can't be clicked
        '- generic "Archived" [ref=e7] [cursor=pointer]',  # clickable by its pointer: both stay
    ]
    shown = prune(PRODUCT)
    assert "- listitem:" in shown and '- heading "Kitchen Foil 30m" [level=2]' in shown  # no refs on these
    assert '- button "Add Kitchen Foil 30m to trolley" [ref=e26]: Add' in shown
    assert 'textbox "Quantity" [ref=e28]: "1"' in shown and "'link \"Help: delivery\" [ref=e29]':" in shown
    clickable = "- generic [ref=e1] [cursor=pointer]:\n  - generic [ref=e2]: Natalia"
    assert prune(clickable) == "- generic [ref=e1] [cursor=pointer]:\n  - generic: Natalia"  # WhatsApp's rows
    for snapshot in (wrapped, PRODUCT, clickable):
        yaml.safe_load(prune(snapshot))


def test_a_long_address_keeps_its_path_and_short_values_and_still_opens():
    """Google's tracking and /goto tokens were 39% of a results page (2026-12-04)."""
    goto = "/goto?url=" + "C" * 120
    search = "/search?q=foil&sxsrf=" + "A" * 60 + "&udm=2&ved=" + "x" * 40
    assert shorten(goto) == "/goto?…"
    assert shorten(search) == "/search?q=foil&udm=2…"
    assert shorten("/a?b=1") == "/a?b=1" and shorten("https://x.example/" + "p" * 90) == "https://x.example/" + "p" * 90
    short: dict = {}
    shown = prune(f'- link "Result" [ref=e1]:\n  - /url: {goto}', short)
    assert shown.endswith("/url: /goto?…") and short == {"/goto?…": goto}
    yaml.safe_load(shown)


def test_each_part_of_a_long_page_is_valid_yaml_with_its_parents():
    rows = "\n".join(f'    - listitem [ref=e{i}]:\n      - text: "Item {i} {"x" * 60}"' for i in range(200))
    body = "- main [ref=m]:\n  - list [ref=l]:\n" + rows
    parts = split(body, 2000)
    assert len(parts) > 3
    for part in parts[1:]:
        assert part.startswith("- main [ref=m]:\n  - list [ref=l]:\n    - listitem")  # where it is, as before


def test_a_long_page_comes_in_parts_and_the_model_reads_on():
    items = "\n".join(f'- text: "Item {i}: £{i}.00 {"x" * 80}"' for i in range(PART_CHARS // 40))
    first, parts = view(page(items))
    assert len(parts) >= 2 and "Part 1 of" in first and "browser_read_more" in first
    assert "Item 0:" in first and f"Item {PART_CHARS // 40 - 1}:" not in first
    ctx = ToolContext(None, None, None, TaskState(page_url="https://shop.example/foil", page_parts=parts))
    import asyncio

    last = asyncio.run(browser_read_more({"part": len(parts)}, ctx))
    assert f"Item {PART_CHARS // 40 - 1}:" in last.text and "the end of this page" in last.text
    assert asyncio.run(browser_read_more({"part": len(parts) + 1}, ctx)).error


class Session:
    def __init__(self, text: str) -> None:
        self.text = text

    async def call(self, name: str, args: dict, timeout: float = 90) -> mt.CallToolResult:
        if name == "browser_run_code_unsafe":  # the page facts
            return mt.CallToolResult(
                content=[mt.TextContent(type="text", text='### Result\n"https://shop.example/foil"')]
            )
        return mt.CallToolResult(content=[mt.TextContent(type="text", text=self.text)])


async def test_the_harness_reads_the_whole_snapshot_and_the_model_the_pruned_one(accounts):
    ctx = ToolContext(person(accounts), None, None, TaskState())
    result = await call_with_snapshot(
        Session(page("- generic [ref=e1]:\n" + PRODUCT.replace("\n", "\n  "))), "browser_snapshot", {}, ctx
    )
    assert "```yaml\n- listitem:" in result.text and "generic [ref=e1]" not in result.text
    assert "[ref=e26]" in ctx.task.ref_lines["e26"]  # the card checks and labels use the page's own lines
    assert "/ecom/products/kitchen-foil/123" in ctx.task.last_snapshot
    assert ctx.task.page_url == "https://shop.example/foil"
    seen: set = set()
    addresses.remember(seen, result.full or result.text)  # as the agent does: the links the page had
    assert not addresses.made_up("https://shop.example/ecom/products/kitchen-foil/123", seen)


def test_the_model_may_give_a_reference_as_the_view_writes_it():
    assert normalise_targets({"target": "(e26)"})["target"] == "e26"
    # The element's whole line, as the view or a snapshot shows it (seen: a WhatsApp message box, refused 3 times)
    for line, ref in (
        ('textbox "Type a message to Meta AI" (f146e910)', "f146e910"),
        ("Meta AI (f146e65)", "f146e65"),
        ("[Meta AI](f146e65)", "f146e65"),
        ('checkbox "Gift wrap" (e27) [checked]', "e27"),
        ('textbox "Email" (e1): typed', "e1"),
        ('- button "Send" [ref=e5]', "e5"),
    ):
        assert normalise_targets({"target": line})["target"] == ref, line
    assert normalise_targets({"fields": [{"target": 'textbox "Name" (e3)'}]})["fields"][0]["target"] == "e3"
    css = "getByRole('button', { name: 'Submit' })"
    assert normalise_targets({"target": css})["target"] == css  # not a page line: left as it is
