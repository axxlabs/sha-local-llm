# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""The state model (SPEC §3.3.21-25): every field has an owner and says what each kind of run
gets of it."""

from __future__ import annotations

import dataclasses
import re
import typing
from pathlib import Path

import pytest

from sha_local.tools import scopes
from sha_local.tools.scopes import COPIED, FRESH, KINDS, SCOPES, SHARED, TABLE, TaskState, spawn

SRC = Path(scopes.__file__).parent.parent
PLAIN = (str, int, bool, float)  # a value, not an object: two holders can't share one


def fields():
    return [(scope, f) for scope, cls in SCOPES.items() for f in dataclasses.fields(cls)]


def test_every_field_has_a_row_and_every_row_a_field():
    """A new field of any scope must say what children get of it: no row, no build."""
    names = [f.name for _, f in fields()]
    assert len(names) == len(set(names)), "a field name is in two scopes"
    assert set(names) == set(TABLE), set(names) ^ set(TABLE)
    for name, row in TABLE.items():
        assert tuple(row) == KINDS, name
        assert set(row.values()) <= {SHARED, COPIED, FRESH}, name


def test_a_field_without_a_row_fails(monkeypatch):
    @dataclasses.dataclass
    class Wider(scopes.Tree):
        forgotten: bool = False

    monkeypatch.setitem(SCOPES, "tree", Wider)
    with pytest.raises(AssertionError):
        test_every_field_has_a_row_and_every_row_a_field()


def test_task_state_holds_nothing_outside_the_scopes():
    """`ctx.task.x = …` on a name no scope has is an error, not a loose attribute nothing declared."""
    task = TaskState()
    with pytest.raises(AttributeError):
        task.forgotten = True
    with pytest.raises(AttributeError):
        _ = task.forgotten


def test_a_shared_cell_is_really_shared():
    """Shared means one object. A plain value (a word, a flag, a number) is only shared when the run joins the
    whole scope; elsewhere the cell must say copied or fresh."""
    for kind in KINDS:
        for scope, cls in SCOPES.items():
            hints = typing.get_type_hints(cls)
            cells = {f.name: TABLE[f.name][kind] for f in dataclasses.fields(cls)}
            if all(c == SHARED for c in cells.values()):
                continue
            for name, cell in cells.items():
                assert not (cell == SHARED and hints[name] in PLAIN), f"{scope}.{name} for {kind}"
                assert not (cell == COPIED and hints[name] not in PLAIN), f"{scope}.{name} for {kind}"


def test_a_delegate_and_a_wakeup_get_what_an_item_gets():
    """One column for every sub-task: `delegate` and a wakeup have no state-handoff path of their own."""
    assert KINDS == ("request", "scheduled", "item", "delegate", "wakeup")
    assert scopes.CHILDREN == ("item", "delegate", "wakeup") and set(scopes.CHILDREN) <= set(KINDS)
    for name, row in TABLE.items():
        assert row["delegate"] == row["item"] == row["wakeup"], name


@pytest.mark.parametrize("kind", ["item", "delegate", "wakeup"])
def test_spawn_follows_the_table(kind):
    parent = spawn("scheduled", topic=7, root="scheduled")
    child = spawn(kind, parent)
    for _, f in fields():
        cell, mine, theirs = TABLE[f.name][kind], getattr(child, f.name), getattr(parent, f.name)
        if f.name == "kind":
            assert mine == kind
        elif cell == SHARED:
            assert mine is theirs, f.name
        elif cell == COPIED:
            assert mine == theirs, f.name
        elif not isinstance(mine, PLAIN) and mine is not None and not callable(mine):
            assert mine is not theirs, f.name


def test_a_child_cant_be_given_what_is_its_parents():
    parent = spawn("request", topic=3)
    with pytest.raises(AssertionError):
        spawn("item", parent, topic=4)


def test_one_spawn():
    """A run's state and its tools' context are built in one place each (like "no tool calls approvals.ask")."""
    agent = (SRC / "agent.py").read_text()
    assert len(re.findall(r"\bToolContext\(", agent)) == 1
    assert "dataclasses.replace(" not in agent
    built = [
        p.relative_to(SRC).as_posix()
        for p in SRC.rglob("*.py")
        if re.search(r"\bTaskState\(", p.read_text()) and p.name != "scopes.py"
    ]
    assert built == []


# ---- the page is the browser's


def snapshot(url: str, *lines: str) -> str:
    return f"- Page URL: {url}\n```yaml\n" + "\n".join(lines) + "\n```"


class OnPage:
    """A browser on `url`: it answers the page facts."""

    def __init__(self, url: str) -> None:
        self.url = url

    async def call(self, name, args, timeout=90):
        import mcp.types as mt

        return mt.CallToolResult(content=[mt.TextContent(type="text", text=f'### Result\n"{self.url}"')])


def show(ctx, url: str, *lines: str) -> None:
    """The browser shows `url`: the harness reads its facts, then its snapshot."""
    import asyncio

    from sha_local.tools.browser_page import annotate, read_page
    from sha_local.tools.registry import ToolResult

    asyncio.run(read_page(OnPage(url), ctx))
    annotate(ctx, ToolResult(snapshot(url, *lines)))


def test_the_page_is_one_object_for_a_parent_and_its_items_and_a_stale_click_is_labelled_from_the_open_page():
    """After a for_each the browser is on the last item's page: the parent's next click is labelled, and asks or
    not, from that page, never from the one it had before the call."""
    from sha_local.policy.browser import classify
    from sha_local.tools import browser
    from sha_local.tools.registry import ToolContext

    parent = ToolContext(None, None, None, spawn("request", topic=1))
    show(parent, "https://shop.example/orders", '- link "Order 11" [ref=e58]')
    assert browser.labels_of("browser_click", {"target": "e58"}, parent) == ["Order 11"]

    item = ToolContext(None, None, None, spawn("item", parent.task, item=1))
    assert item.task.page is parent.task.page
    show(item, "https://shop.example/basket", '- button "Pay now" [ref=e58]')

    # the parent, after its items: the same reference is now the page's "Pay now", a commit, so it asks
    assert parent.task.page_url == "https://shop.example/basket"
    labels = browser.labels_of("browser_click", {"target": "e58"}, parent)
    assert labels == ["Pay now"]
    assert classify("browser_click", {"target": "e58"}, "shop.example", labels).what == "commit"
    assert browser.clicked_on({"target": "e58"}, parent) == "Clicked “Pay now” on shop.example"


def test_a_click_on_an_element_the_open_page_never_showed_is_refused():
    """A reference from another page (before a for_each, an earlier request, a restart) has no label: it doesn't
    run as a read."""
    from sha_local.tools import browser
    from sha_local.tools.registry import ToolContext

    ctx = ToolContext(None, None, None, spawn("request"))
    refused = browser.check_targets("browser_click", {"target": "e7"}, ctx)  # no snapshot in this run
    assert refused is not None and refused.error and "isn't in the latest snapshot" in refused.text
    show(ctx, "https://a.example/", '- button "Next" [ref=e7]')
    assert browser.check_targets("browser_click", {"target": "e7"}, ctx) is None
    show(ctx, "https://b.example/", '- link "Home" [ref=e2]')  # the page changed
    assert browser.check_targets("browser_click", {"target": "e7"}, ctx) is not None


def test_the_page_lasts_as_long_as_the_browsers_connection():
    from sha_local.tools.browser_pool import BrowserPool

    pool = BrowserPool("http://sha-browser:8930")
    one, other = pool.for_account("a"), pool.for_account("b")
    assert one.page is pool.for_account("a").page and one.page is not other.page  # per person, across runs
    one.page.page_url = "https://a.example/"
    pool._pages.pop("a")  # what `close` does with the connection
    assert pool.for_account("a").page.page_url == ""


def test_a_page_left_open_by_an_earlier_request_isnt_this_ones():
    """The page is shared, so the end-of-run checks and the site's skill speak of it only in a tree that read it."""
    from sha_local import checks, skills
    from sha_local.tools.scopes import Page

    page = Page(page_url="https://web.whatsapp.com/", sign_in_page="whatsapp.com", challenge_page="whatsapp.com")
    task = spawn("request", page=page)
    assert not any(c.failed(checks.Draft(task, True)) for c in checks.CLAIM_CHECKS)
    assert skills.due(task, "memory_save") == []
    task.browsed = True
    assert all(c.failed(checks.Draft(task, True)) for c in checks.CLAIM_CHECKS)
    assert [s.name for s in skills.due(task, "memory_save")] == ["whatsapp"]
