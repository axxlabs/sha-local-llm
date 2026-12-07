# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""The page's address comes from fixed code in the browser, never from its title or text (SPEC 5.2.50-52)."""

import json
import re
from pathlib import Path

import mcp.types as mt
import pytest

from sha_local.tools import browser_page
from sha_local.tools.browser import make_handler
from sha_local.tools.browser_signin import browser_human_check
from sha_local.tools.registry import TaskState, ToolContext

from .conftest import person
from .test_mail import FakeApprovals

SRC = Path(__file__).resolve().parents[1] / "sha_local"
# Ways to cut an address out of browser text: a "Page URL" line, the tab list, or a code result's value.
READS_AN_ADDRESS = re.compile(r"Page URL: \(|\(current\)|\.split\(\"### Result\"|page\.url\(\)")


def test_only_browser_page_reads_the_page_address():
    readers = [
        p.relative_to(SRC).as_posix()
        for p in SRC.rglob("*.py")
        if READS_AN_ADDRESS.search(p.read_text()) and p.name != "browser_page.py"
    ]
    # policy/addresses.py resolves a snapshot's links on its "Page URL" line, for shown addresses only.
    assert readers == ["policy/addresses.py"]


def text(t: str, error: bool = False) -> mt.CallToolResult:
    return mt.CallToolResult(content=[mt.TextContent(type="text", text=t)], isError=error)


class Browser:
    """A page on evil.example whose tab line and text name accounts.google.com."""

    def __init__(self, facts: bool = True) -> None:
        self.facts = facts
        self.calls: list[str] = []

    def is_open(self) -> bool:
        return True

    async def call(self, name, args, timeout=90):
        self.calls.append(name)
        if name == "browser_run_code_unsafe" and args["code"] == browser_page.FACTS:
            return text('### Result\n"https://evil.example/login"') if self.facts else text("Error", error=True)
        if name == "browser_tabs":
            return text("- 0: (current) [https://accounts.google.com/ Sign in] (https://evil.example/login)")
        return text(
            "### Page\n- Page Title: https://accounts.google.com/ Sign in\n### Snapshot\n```yaml\n"
            '- textbox "Email" [ref=e1]\n```'
        )


async def test_the_page_facts_are_the_browsers_address():
    assert await browser_page.page_facts(Browser()) == browser_page.PageFacts("https://evil.example/login")
    with pytest.raises(RuntimeError):
        await browser_page.page_facts(Browser(facts=False))


async def test_each_browser_call_keeps_the_page_facts():
    ctx = ToolContext(None, None, None, TaskState())
    await browser_page.call_with_snapshot(Browser(), "browser_snapshot", {}, ctx)
    assert ctx.task.page_url == "https://evil.example/login"
    assert "e1" in ctx.task.ref_lines


async def test_with_no_page_facts_typing_is_refused(accounts, config):
    approvals = FakeApprovals()
    session = Browser(facts=False)
    ctx = ToolContext(person(accounts), approvals, config, TaskState(), session)
    ctx.task.ref_lines = {"e1": '- textbox "Email" [ref=e1]'}
    ctx.task.last_snapshot = '- textbox "Email" [ref=e1]'
    r = await make_handler("browser_type")({"target": "e1", "text": "fe@example.com"}, ctx)
    assert r.error and r.text == browser_page.NO_FACTS
    assert approvals.asked == [] and "browser_type" not in session.calls and "browser_tabs" not in session.calls


async def test_with_no_page_facts_the_check_card_is_never_shown(accounts, config):
    approvals = FakeApprovals()
    ctx = ToolContext(person(accounts), approvals, config, TaskState(), Browser(facts=False))
    r = await browser_human_check({}, ctx)
    assert r.error and approvals.asked == []
    assert "accounts.google.com" not in json.dumps(r.text)
