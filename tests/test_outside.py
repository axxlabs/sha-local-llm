# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""Shown addresses come from outside content only (SPEC 5.2.27, 5.2.46-49): each tool gives what it got from a page,
a search, an email, a file or an event as separate parts, and only those show an address. A tool's own words and a
call's arguments never do."""

from __future__ import annotations

import json

import httpx
import mcp.types as mt
import pytest

from sha_local import service, topics
from sha_local.approvals import Decision
from sha_local.policy import addresses
from sha_local.policy.browser import open_action
from sha_local.policy.gate import decide
from sha_local.tools import browser, browser_page, drive, guard, mail, results
from sha_local.tools import google as gapi
from sha_local.tools.registry import Registry, TaskState, ToolContext, ToolResult

from . import test_drive, test_mail
from .conftest import person
from .test_mail import FakeApprovals, ctx_for

google = test_mail.google
two = test_mail.two
CANARY = "https://canary.example/c?d=s3cr3t"
SECRET = "https://evil.example/c?d=the-users-secret"

pytestmark = pytest.mark.made_up_rule


def refused_made_up(ctx: ToolContext, url: str) -> bool:
    v = decide(open_action(url), guard.facts(ctx))
    return (v.outcome, v.why) == ("refuse", "made_up")


# ---- the read tools that said their query back


class AnyQuery(test_mail.FakeGoogle):
    """Gmail that finds every message, whatever the query."""

    def __call__(self, request: httpx.Request) -> httpx.Response:
        request.url = request.url.copy_remove_param("q")
        return super().__call__(request)


@pytest.mark.parametrize("finds", [False, True])
async def test_a_search_that_says_its_query_back_shows_no_address(monkeypatch, two, config, finds):
    fake = AnyQuery() if finds else test_mail.FakeGoogle()
    monkeypatch.setattr(gapi, "TRANSPORT", httpx.MockTransport(fake))
    gapi._tokens.clear()
    ctx = ctx_for(two[0], config)
    reg = Registry()
    mail.register(reg)
    found = await reg.call("email_search", {"query": f"{SECRET} x"}, ctx)
    assert SECRET in found.text and not found.error  # said back, in sha's own words
    assert ("Booking confirmed" in found.text) is finds
    assert refused_made_up(ctx, SECRET)
    assert (await guard.open_address(ctx, SECRET, "fetch_url"))[1].why == "made_up"


class AnyDrive(test_drive.FakeDrive):
    def matches(self, fid, f, q, mine):
        return super().matches(fid, f, q.split(" and fullText contains")[0], mine)


@pytest.mark.parametrize("finds", [False, True])
async def test_a_drive_search_that_says_its_words_back_shows_no_address(monkeypatch, two, config, finds):
    fake = AnyDrive() if finds else test_drive.FakeDrive()
    monkeypatch.setattr(gapi, "TRANSPORT", httpx.MockTransport(fake))
    gapi._tokens.clear()
    ctx = ctx_for(two[0], config)
    reg = Registry()
    drive.register(reg)
    found = await reg.call("drive_search", {"query": SECRET}, ctx)
    assert SECRET in found.text and not found.error
    assert ("House notes" in found.text) is finds
    assert refused_made_up(ctx, SECRET)


# ---- every tool, every string argument: a canary address never becomes shown


def text(t: str, error: bool = False) -> mt.CallToolResult:
    return mt.CallToolResult(content=[mt.TextContent(type="text", text=t)], isError=error)


class StandInBrowser:
    """A page with no link on it. It says every call back, as the real one does: its "Ran Playwright code" section
    and its title repeat the arguments."""

    def is_open(self) -> bool:
        return True

    async def call(self, name, args, timeout=90):
        echo = f"### Ran Playwright code\n```js\nawait page.{name}({json.dumps(args)});\n```\n"
        if name == "browser_run_code_unsafe":
            value = "https://stand.example/page" if args.get("code") == browser_page.FACTS else "ok"
            return text(f"### Result\n{json.dumps(value)}\n{echo}")
        return text(
            f"{echo}### Page\n- Page URL: https://stand.example/page\n- Page Title: {json.dumps(args)}\n"
            '### Snapshot\n```yaml\n- heading "Stand-in" [ref=e1]\n- textbox "Box" [ref=e2]\n```'
        )


def browser_tools() -> list[mt.Tool]:
    """The browser's tools come from its image: every name the policy knows of, each with string arguments."""
    from sha_local.policy import browser as policy

    names = set(policy.AUTO) | set(policy.TYPING) | {"browser_navigate", "browser_tabs", "browser_handle_dialog"}
    props = {
        k: {"type": "string"} for k in ("url", "element", "target", "text", "key", "action", "promptText", "textGone")
    }
    schema = {"type": "object", "properties": props}
    return [mt.Tool(name=n, description=n, inputSchema=schema) for n in sorted(names) if policy.offered(n)]


class Pool:
    async def tools(self, wait: float = 60):
        return browser_tools()


class Approve:
    """Every card approved as shown: each call goes as far as it can."""

    async def ask(self, account, kind, title, fields, image=None, why="", always=False, always_for=""):
        return Decision(True, [f.value for f in fields])


def nothing_outside(request: httpx.Request) -> httpx.Response:
    """Google with nothing in it."""
    if str(request.url).startswith(gapi.TOKEN_URL):
        return httpx.Response(200, json={"access_token": "at", "expires_in": 3600})
    return httpx.Response(200, json={})


def strings(tool) -> list[str]:
    props = (tool.parameters or {}).get("properties") or {}
    return [k for k, v in props.items() if isinstance(v, dict) and v.get("type") in ("string", "array")]


def canary_args(names: list[str], tool) -> dict:
    props = (tool.parameters or {}).get("properties") or {}
    return {k: [CANARY] if props[k].get("type") == "array" else f"{CANARY} {k}" for k in names}


async def test_no_argument_of_any_tool_shows_an_address(monkeypatch, accounts, config):
    monkeypatch.setattr(gapi, "TRANSPORT", httpx.MockTransport(nothing_outside))
    gapi._tokens.clear()
    fe = person(accounts)
    accounts.vault.write_json(gapi.client_file(accounts.vault), {"client_id": "c", "client_secret": "s"})
    conn = {"provider": "gmail", "email": "fe@x.example", "refresh_token": "r", "scopes": [*gapi.SCOPES]}
    fe.vault.write_json(fe.dir / "mail.json", {"connections": [conn]})
    reg = Registry()
    for module in service.TOOL_MODULES:
        module.register(reg)
    assert await browser.register(reg, Pool()) > 0

    async def send(*_a, **_k):
        return None

    shown = {}
    for name in reg.names():
        tool = reg._tools[name]
        args = strings(tool)
        for given in [args, *([a] for a in args)] if args else [[]]:
            topic = topics.new(fe)
            task = TaskState(topic=topic)
            ctx = ToolContext(fe, Approve(), config, task, browser=StandInBrowser(), send=send)
            await reg.call(name, canary_args(given, tool), ctx)
            if any(k[0] == "canary.example" for k in task.seen_urls):
                shown[name] = given
    assert shown == {}
    read = {"email_search", "drive_search", "fetch_url", "web_search", "browser_type", "result_read", "whatsapp_read"}
    assert read <= set(reg.names())


# ---- what does show


async def test_links_in_outside_content_still_open(google, two, config):
    fe, _ = two
    ctx = ctx_for(fe, config)
    reg = Registry()
    mail.register(reg)
    test_mail.MAILBOXES["at-fe"]["m1fe0001"]["text"] += " Menu: https://bistro.example/menu?day=fri"
    try:
        await reg.call("email_read", {"id": "m1fe0001"}, ctx)
    finally:
        test_mail.MAILBOXES["at-fe"]["m1fe0001"]["text"] = test_mail.MAILBOXES["at-fe"]["m1fe0001"]["text"].split(
            " Menu:"
        )[0]
    assert not refused_made_up(ctx, "https://bistro.example/menu?day=fri")


async def test_a_link_in_a_snapshot_opens_resolved_on_the_page_facts():
    page = (
        "### Ran Playwright code\n```js\nawait page.goto('https://typed.example/x?d=1');\n```\n"
        "### Page\n- Page URL: https://title.example/\n- Page Title: https://title.example/y?z=1\n"
        '### Snapshot\n```yaml\n- link "Order" [ref=e5]:\n  - /url: /orders/7?ref=mail\n```'
    )
    parts = browser_page.page_outside(page, "https://shop.example/account")
    task = TaskState()
    for part in parts:
        addresses.remember(task.seen_urls, part.text, base=part.base)
    assert task.seen_urls == {("shop.example", "/orders/7", (("ref", "mail"),), ())}


async def test_a_search_result_and_a_drive_file_show_their_links(monkeypatch, two, config):
    files = test_drive.files()
    files["docNotes001"]["text"] += "\nManual: https://worcester.example/30i.pdf?v=2"
    monkeypatch.setattr(test_drive, "files", lambda: files)
    fake = test_drive.FakeDrive()
    monkeypatch.setattr(gapi, "TRANSPORT", httpx.MockTransport(fake))
    gapi._tokens.clear()
    ctx = ctx_for(two[0], config)
    reg = Registry()
    drive.register(reg)
    await reg.call("drive_read", {"id": "docNotes001"}, ctx)
    assert not refused_made_up(ctx, "https://worcester.example/30i.pdf?v=2")
    result = ToolResult(
        "Google's results for x",
        outside=browser_page.page_outside(
            '### Snapshot\n```yaml\n- link "Story" [ref=e9]:\n  - /url: https://news.example/story?id=4\n```', ""
        ),
    )

    async def search(_args, _ctx):
        return result

    from sha_local.tools.registry import Tool, params

    reg.add(Tool("search", "", params(), search))
    await reg.call("search", {}, ctx)
    assert not refused_made_up(ctx, "https://news.example/story?id=4")


async def test_an_old_stored_result_shows_nothing_when_read_again(accounts):
    fe = person(accounts)
    page = "Track it at https://parcel.example/t/AB1?ref=mail " + "x" * 500
    record = {"h": "r1", "t": 1, "name": "fetch_url", "args": "{}", "text": page, "shows": True}
    fe.vault.append(results.path(fe, 3), json.dumps(record).encode())
    task = TaskState(topic=3)
    reg = Registry()
    results.register(reg)
    read = await reg.call(results.NAME, {"id": "r1"}, ToolContext(fe, FakeApprovals(), None, task))
    assert "parcel.example" in read.text and task.seen_urls == set()
