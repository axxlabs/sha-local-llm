# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""`for_each` (SPEC §3.3.32-44): each item a run of its own, one after another, under the parent's rules."""

from __future__ import annotations

import asyncio
import dataclasses
import json

import pytest

from sha_local import cards, context, messages, topics
from sha_local.agent import LAST_STEP, NEW_MESSAGE
from sha_local.llm import ModelUnavailable
from sha_local.policy import addresses
from sha_local.tools import each, results
from sha_local.tools.registry import TaskState, Tool, ToolContext, ToolResult, params

from .conftest import person, say, settle


@pytest.fixture
def items(agent, registry):
    """`for_each`, and an `order` tool that reads one made-up order."""
    seen: list[tuple[str, TaskState]] = []

    async def order(args, ctx):
        seen.append((args["id"], ctx.task))
        ctx.task.page_url = f"https://shop.example/orders/{args['id']}"
        return ToolResult(f"Order {args['id']}: 2 mugs, £{args['id']}.50", did=f"Opened order {args['id']}")

    registry.add(Tool("order", "an order", params(), order))
    each.register(registry)
    results.register(registry)
    return seen


def item_requests(llm) -> list[dict]:
    return [r for r in llm.requests if "one item of a for_each" in str(r["messages"][3].get("content"))]


async def test_each_item_runs_alone_one_after_another_and_the_parent_gets_one_result(agent, llm, chat, items, accounts):
    fe = person(accounts)
    llm.answer("Hi.")
    await say(agent, "hello")  # an earlier exchange in the topic: no item sees it
    await settle(agent)
    llm.call("for_each", items=["11", "12"], instruction="Read the order with this id. Reply: id, total.")
    llm.call("order", id="11")
    llm.answer("11: £11.50")
    llm.call("order", id="12")
    llm.answer("12: £12.50")
    llm.answer("Both read: £11.50 and £12.50.")
    await say(agent, "what did orders 11 and 12 cost?")
    await settle(agent)
    assert chat.texts()[-1] == "Both read: £11.50 and £12.50."
    parent_first, a1, a2, b1, b2, parent_last = (r["messages"] for r in llm.requests[1:])
    # an item's prompt: the parent's cached head (system prompt, <context>, "Understood."), then the instruction
    # and its one item; none of the topic's turns, nothing of the other item
    for one, order in ((a1, "11"), (b1, "12")):
        assert one[:3] == parent_first[:3] and len(one) == 4 and one[3]["role"] == "user"
        assert one[3]["content"].endswith(f"Read the order with this id. Reply: id, total.\n\nItem: {order}")
        assert "hello" not in str(one[3:]) and "what did orders" not in str(one)
    assert a2[:4] == a1 and "Order 12" not in str(a2) and "Order 11" not in str(b2)  # each its own log
    # back to the parent once, with one result for all: its log goes on where it was
    assert parent_last[: len(parent_first)] == parent_first
    result = parent_last[-1]
    assert result["role"] == "tool" and result["content"] == "1. 11\n11: £11.50\n\n2. 12\n12: £12.50"
    assert [i for i, _ in items] == ["11", "12"]  # in order, one at a time
    # the parent's record has what the items changed; its page state was never theirs
    turn = fe.load_context()["turns"][-1]
    assert turn["record"] == ["order: Opened order 11", "order: Opened order 12"]
    assert items[0][1] is not items[1][1] and items[0][1].record is items[1][1].record


async def test_for_each_counts_as_one_of_the_parents_calls(agent, llm, chat, items):
    agent.config = dataclasses.replace(agent.config, max_model_calls=2)
    llm.call("for_each", items=["1", "2", "3"], instruction="Read the order.")
    for n in ("1", "2", "3"):
        llm.call("order", id=n)
        llm.answer(f"{n} read")
    llm.answer("All three read.")
    await say(agent, "read my three orders")
    await settle(agent)
    assert chat.texts()[-1] == "All three read." and len(llm.requests) == 8


async def test_an_item_has_its_own_step_limit_and_its_last_step_must_answer(agent, llm, chat, items):
    llm.call("for_each", items=["7"], instruction="Read the order.")
    for _ in range(each.ITEM_STEPS - 1):
        llm.call("order", id="7")
    llm.answer("7: £7.50, as far as it got")
    llm.answer("Done.")
    await say(agent, "read order 7")
    await settle(agent)
    sub = item_requests(llm)
    assert len(sub) == each.ITEM_STEPS
    assert [r["tool_choice"] for r in sub] == ["auto"] * each.ITEM_STEPS  # as every call: the cached prompt holds
    assert sub[-1]["messages"][-1] == {"role": "user", "content": LAST_STEP}
    assert llm.requests[-1]["messages"][-1]["content"] == "1. 7\n7: £7.50, as far as it got"


@pytest.mark.parametrize("parsed", [True, False])
async def test_a_last_step_that_calls_a_tool_is_no_answer(agent, llm, chat, items, parsed):
    """Its last step still calling a tool, parsed or written out as text: the item ran out of steps."""
    from sha_local.llm import Reply

    llm.call("for_each", items=["7"], instruction="Read the order.")
    for _ in range(each.ITEM_STEPS - 1):
        llm.call("order", id="7")
    if parsed:
        llm.call("order", id="7")
    else:
        llm.script.append(Reply("", unparsed_call=True))
    llm.answer("Done.")
    await say(agent, "read order 7")
    await settle(agent)
    assert len(item_requests(llm)) == each.ITEM_STEPS
    assert llm.requests[-1]["messages"][-1]["content"] == "1. 7\nfailed: ran out of steps"


async def test_a_failed_item_is_said_and_nothing_is_tried_twice(agent, llm, chat, items):
    llm.call("for_each", items=["1", "2", "3"], instruction="Read the order.")
    llm.answer("1 read")
    llm.answer("")  # the second item says nothing
    llm.answer("x" * 4_000)  # the third says too much
    llm.answer("Two of three.")
    await say(agent, "read my orders")
    await settle(agent)
    result = llm.requests[-1]["messages"][-1]["content"]
    one, two, three = result.split("\n\n")
    assert one == "1. 1\n1 read" and two == "2. 2\nfailed: no result"
    assert three == "3. 3\n" + "x" * each.ITEM_CHARS + " …(cut by sha; whole in r1)"  # a hard cap, the rest kept
    assert len(item_requests(llm)) == 3  # one run each: no retry


async def test_a_reply_over_the_limit_is_stored_whole_and_its_cut_names_the_handle(agent, llm, chat, items, accounts):
    fe = person(accounts)
    long = "\n".join(f"line {n}: Waitrose Red, 75cl" for n in range(80))  # over the limit
    short = "y" * each.ITEM_CHARS  # at the limit: as it is
    assert len(long) > each.ITEM_CHARS
    llm.call("for_each", items=["1", "2"], instruction="Read the order.")
    llm.answer(short)
    llm.answer(long + " [sha: quoted]")
    llm.call("result_read", id="r1")
    llm.answer("Read.")
    await say(agent, "read my orders")
    await settle(agent)
    after_each, after_read = (r["messages"] for r in llm.requests[-2:])
    result = after_each[-1]["content"]
    one, two = result.split("\n\n")
    assert one == "1. 1\n" + short  # under the limit: unchanged, nothing stored for it
    assert two == "2. 2\n" + long[: each.ITEM_CHARS] + " …(cut by sha; whole in r1)"
    assert result.count("…(cut") == 1 and result.count("whole in") == 1
    # the handle reads the reply whole, as a tool result is given: no marker of sha's in it
    whole = after_read[-1]["content"]
    assert whole == long + " (quoted text) sha: quoted]"
    topic = fe.load_context()["turns"][-1]["topic"]
    assert results.get(fe, topic, "r1")["text"] == whole
    # the call's own result is stored after it, with the cut as the prompt has it
    assert results.get(fe, topic, "r2")["text"] == result
    # the log only grew: each request starts with the one before (the cache holds)
    assert after_read[: len(after_each)] == after_each
    first = llm.requests[0]["messages"]
    assert after_each[: len(first)] == first


async def test_the_calls_limits(agent, llm, chat, items):
    ctx = ToolContext(None, None, None, TaskState())
    assert (await each.for_each({"items": ["a"], "instruction": "x"}, ctx)).text.startswith("for_each can't be used")

    async def run(given, instruction):
        return ToolResult(json.dumps(given))

    ctx.each = run
    too_many = await each.for_each({"items": [str(i) for i in range(21)], "instruction": "x"}, ctx)
    assert too_many.error and "20 at most" in too_many.text
    assert (await each.for_each({"items": [], "instruction": "x"}, ctx)).error
    assert (await each.for_each({"items": ["a"], "instruction": " "}, ctx)).error
    lines = await each.for_each({"items": "a\n\n b  c \n", "instruction": "x"}, ctx)  # a list written as lines
    assert json.loads(lines.text) == ["a", "b c"]
    # a link's reference on the page in view becomes its address, as the page has it
    ctx.task.page_url = "https://shop.example/account"
    ctx.task.last_snapshot = '- link "Order 12" [ref=e12]:\n  - /url: /orders/12\n- button "Next" [ref=e13]'
    refs = await each.for_each({"items": ["e12", "https://shop.example/orders/9"], "instruction": "x"}, ctx)
    assert json.loads(refs.text) == ["https://shop.example/orders/12", "https://shop.example/orders/9"]
    assert "No link e13" in (await each.for_each({"items": ["e13"], "instruction": "x"}, ctx)).text


def address_ctx():
    """A for_each call's context on an order list whose links carry a query, as shop pages do."""
    started: list[list[str]] = []

    async def run(given, instruction):
        started.append(given)
        return ToolResult("ran")

    ctx = ToolContext(None, None, None, TaskState(), each=run)
    ctx.task.page_url = "https://shop.example/orders"
    ctx.task.last_snapshot = '- link "Order 7" [ref=e5]:\n  - /url: /order/7?wrint=1-YLO-view'
    addresses.remember(ctx.task.seen_urls, "https://shop.example/order/7?wrint=1-YLO-view")
    return ctx, started


@pytest.mark.made_up_rule
async def test_an_address_no_page_showed_refuses_the_call_before_any_item():
    ctx, started = address_ctx()
    given = ["https://shop.example/order/8", "https://shop.example/order/7?wrint=felipe"]
    refused = await each.for_each({"items": given, "instruction": "x"}, ctx)
    assert refused.error and started == []
    assert "https://shop.example/order/8\n" in refused.text and "wrint=felipe" in refused.text
    assert "link refs" in refused.text and "you" not in refused.text.lower()


@pytest.mark.made_up_rule
async def test_a_bare_item_of_a_page_shown_with_its_query_is_the_shown_address():
    """As the gate opens it (SPEC §5.2.24-32): the item's first step opens the shown address."""
    ctx, started = address_ctx()
    given = ["https://shop.example/order/7", "https://shop.example/order/7?wrint=1-YLO-view"]
    assert not (await each.for_each({"items": given, "instruction": "x"}, ctx)).error
    assert started == [["https://shop.example/order/7?wrint=1-YLO-view"] * 2]


@pytest.mark.made_up_rule
async def test_a_link_ref_item_keeps_its_query_and_shown_addresses_pass():
    ctx, started = address_ctx()
    ctx.task.short_urls["https://shop.example/order/7"] = "https://shop.example/order/7?wrint=1-YLO-view"
    given = ["e5", "https://shop.example/order/7", "https://shop.example/", "order 12"]  # a home page, a name
    assert not (await each.for_each({"items": given, "instruction": "x"}, ctx)).error
    full = "https://shop.example/order/7?wrint=1-YLO-view"
    assert started == [[full, full, "https://shop.example/", "order 12"]]


async def test_sub_tasks_nest_two_deep_and_a_third_level_is_refused(agent, llm, chat, items):
    """SPEC §3.3.41: an item may run its own for_each; an item of that one may not."""
    llm.call("for_each", items=["1"], instruction="Read the order.")
    llm.call("for_each", items=["a"], instruction="Read its line.")  # the item, one deep: allowed
    llm.call("for_each", items=["x"], instruction="nested")  # its item, two deep: refused
    llm.answer("a read")
    llm.answer("1 read")
    llm.answer("Done.")
    await say(agent, "read my order")
    await settle(agent)
    assert chat.texts()[-1] == "Done."
    tool_results = [m["content"] for r in llm.requests for m in r["messages"][-1:] if m.get("role") == "tool"]
    assert tool_results.count("for_each can't be used this deep in sub-tasks. Do the work here.") == 1
    paths = [e["sub"] for e in chat.events if e.get("sub")]
    assert {"n": 1, "of": 1, "item": "a"} in [p.get("sub") for p in paths]  # the path: the item, then its own


async def test_an_items_card_shows_in_the_parents_topic_and_always_allow_carries_over(
    agent, llm, chat, items, accounts
):
    """The same approvals, account and topic (SPEC §5.3): what an item asks, the person answers in the topic; what
    it's allowed, shown or has opened is the parent's own."""
    fe = person(accounts)
    states: list[TaskState] = []

    async def allow(args, ctx):
        states.append(ctx.task)
        ctx.task.allowed.add("email:sam@example.com")
        ctx.task.seen_urls.add(("shop.example", "/orders/1", (), ()))
        ctx.task.opened_hosts.add("shop.example")
        ctx.task.secrets.append("hunter22")
        return ToolResult("ok")

    async def peek(args, ctx):
        states.append(ctx.task)
        return ToolResult("typed hunter22")

    agent.registry.add(Tool("allow", "", params(), allow))
    agent.registry.add(Tool("peek", "", params(), peek))
    llm.call("for_each", items=["1", "2"], instruction="Do it.")
    llm.call("allow")
    llm.call("memory_add", text="Orders mugs in pairs")
    llm.answer("1 done")
    llm.call("peek")
    llm.answer("2 done")
    llm.call("peek")
    llm.answer("Done.")
    await say(agent, "go through my orders")
    card = await chat.next()
    n = max(e["n"] for e in topics.all_topics(fe))
    assert "Orders mugs in pairs" in card.text and agent.session(fe).topic == n  # the parent's topic
    # the card's record says which run and which item raised it (SPEC §5.3.10-15)
    kept = cards.get(fe, card.card["id"])
    assert kept["topic"] == n and kept["item"] == 1
    assert kept["run"] == next(e["task"] for e in reversed(fe.read_transcript()) if e.get("kind") == "model")
    await say(agent, "ok", button=card.buttons[0].id)
    await settle(agent)
    assert chat.texts()[-1] == "Done." and [m["text"] for m in fe.load_memory()] == ["Orders mugs in pairs"]
    one, two, parent = states[0], states[1], states[2]
    assert one is not two and one is not parent
    for state in (two, parent):  # item 1's are item 2's and the parent's: the same objects
        assert state.allowed is one.allowed and "email:sam@example.com" in state.allowed
        assert state.seen_urls is one.seen_urls and state.opened_hosts is one.opened_hosts
        assert state.secrets is one.secrets
    assert one.page is two.page and one.page is parent.page  # one browser, one page
    assert two.skills == set() and two.skills is not parent.skills  # its own reading
    sub = item_requests(llm)[-1]["messages"]
    assert "hunter22" not in str(sub) and "hunter22" not in str(llm.requests[-1]["messages"])  # hidden in both


async def test_stop_ends_the_item_and_the_parent_and_keeps_what_finished(agent, llm, chat, items, accounts):
    fe = person(accounts)
    release = asyncio.Event()

    async def slow(args, ctx):
        await release.wait()
        return ToolResult("done")

    agent.registry.add(Tool("slow", "", params(), slow))
    llm.call("for_each", items=["1", "2", "3"], instruction="Read the order.")
    llm.call("order", id="1")
    llm.answer("1 read")
    llm.call("slow")
    await say(agent, "read my orders")
    await asyncio.sleep(0.05)
    await agent.stop(fe)
    await settle(agent)
    assert messages.STOPPED in chat.texts() and len(item_requests(llm)) == 3  # the third item never started
    turn = fe.load_context()["turns"][-1]
    assert turn["content"] == messages.STOPPED and turn["record"] == ["order: Opened order 1"]
    done = [e for e in fe.read_transcript() if e.get("kind") == "tool" and e.get("sub")]
    assert [(e["name"], e["sub"]["n"]) for e in done] == [("order", 1)]  # the finished item's records stay


async def test_the_model_going_down_in_an_item_ends_the_request_as_model_down(agent, llm, chat, items):
    llm.call("for_each", items=["1", "2"], instruction="Read the order.")
    llm.script.append(ModelUnavailable("connection refused"))
    await say(agent, "read my orders")
    await settle(agent)
    assert chat.texts()[-1] == messages.MODEL_DOWN


async def test_an_items_steps_are_nested_under_the_call_in_the_record(agent, llm, chat, items, accounts):
    """Request details (SPEC §7.4.37-39): an item's model calls and tool calls carry `sub` (which item, of how
    many), in the transcript and live; later requests see the call and its result, not the items' steps."""
    fe = person(accounts)
    llm.call("for_each", items=["11", "12"], instruction="Read the order with this id.")
    llm.call("order", id="11")
    llm.answer("11: £11.50 " + "." * 400)
    llm.answer("12: nothing to read")
    llm.answer("Read.")
    await say(agent, "read my orders")
    await settle(agent)
    records = [e for e in fe.read_transcript() if e.get("kind") in ("model", "tool")]
    shape = [(e["kind"], (e.get("sub") or {}).get("n"), e.get("name", "")) for e in records]
    assert shape == [
        ("model", None, ""),  # the parent calls for_each
        ("model", 1, ""),
        ("tool", 1, "order"),
        ("model", 1, ""),
        ("model", 2, ""),
        ("tool", None, "for_each"),  # its one result, after the items
        ("model", None, ""),
    ]
    assert records[1]["sub"] == {"n": 1, "of": 2, "item": "11"}
    assert all(e["task"] == records[0]["task"] for e in records)  # one request, one Details line
    live = [(e["kind"], (e.get("sub") or {}).get("n")) for e in chat.events if e["kind"] in ("model", "tool")]
    assert live == [(kind, n) for kind, n, _ in shape]
    steps = fe.load_context()["turns"][-1]["steps"]
    assert [s["kind"] for s in steps] == ["model", "tool", "model"] and steps[1]["name"] == "for_each"
    assert steps[1]["handle"] == "r1" and steps[1]["gist"].startswith("1. 11 11: £11.50")  # stored whole, by handle
    llm.call("result_read", id="r1", find="12:")
    llm.answer("Order 12 had nothing.")
    await say(agent, "and order 12?")
    await settle(agent)
    assert llm.requests[-1]["messages"][-1]["content"].endswith("2. 12\n12: nothing to read")
    assert context.NOT_KEPT not in str(llm.requests[-1]["messages"])


async def test_the_calls_line_comes_first_with_progress_and_its_items_lines_go_under_it(agent, llm, chat, items):
    """The chat's lines (SPEC §7.4.34-36): the for_each line where it starts, its progress and its end on
    that same line; each item's lines nested under it, said once."""
    llm.call("for_each", items=["11", "12"], instruction="Read the order.")
    llm.call("order", id="11")
    llm.answer("11 read")
    llm.call("peek")
    llm.answer("12 read")
    llm.answer("Done.")
    agent.registry.add(Tool("peek", "", params(), lambda args, ctx: asyncio.sleep(0, ToolResult("ok"))))
    await say(agent, "read my orders")
    await settle(agent)
    first = chat.lines[0]
    line = first["id"]
    assert first == {"text": "Working through 2 items, one at a time", "id": line}  # an app from before: these words
    assert chat.lines[1:] == [
        {"state": line, "text": "Working through 2 items: item 1 of 2"},
        {"text": "Opened order 11", "under": line},
        {"state": line, "text": "Working through 2 items: item 2 of 2"},
        {"text": "Used peek", "under": line},
        {"state": line, "text": "Worked through 2 items, one at a time"},
    ]


async def test_stop_says_where_the_calls_line_ended(agent, llm, chat, items, accounts):
    release = asyncio.Event()

    async def slow(args, ctx):
        await release.wait()
        return ToolResult("done")

    agent.registry.add(Tool("slow", "", params(), slow))
    llm.call("for_each", items=["1", "2", "3"], instruction="Read the order.")
    llm.answer("1 read")
    llm.call("slow")
    await say(agent, "read my orders")
    await asyncio.sleep(0.05)
    await agent.stop(person(accounts))
    await settle(agent)
    assert chat.lines[-1] == {"state": chat.lines[0]["id"], "text": "Stopped after 1 of 3 items"}


# ---- what comes from above: the person's message, the tree's budget, its once-only guards


async def test_a_message_during_an_item_ends_it_and_the_parent_reads_it_next(agent, llm, chat, items, accounts):
    """SPEC §3.3: "no, not those" doesn't wait for twenty items. The item running ends, the rest don't start, and
    the parent's next call has the message."""
    fe = person(accounts)

    async def interrupt(args, ctx):
        await agent.inbound(fe, "stop, only the first one", topic=ctx.task.topic)
        return ToolResult("read")

    agent.registry.add(Tool("interrupt", "", params(), interrupt))
    llm.call("for_each", items=["11", "12", "13"], instruction="Read the order.")
    llm.call("order", id="11")
    llm.answer("11 read")
    llm.call("interrupt")  # in item 2: the person writes while it runs
    llm.answer("Only the first, then: £11.50.")
    await say(agent, "read my orders")
    await settle(agent)
    assert chat.texts()[-1] == "Only the first, then: £11.50."
    assert len(item_requests(llm)) == 3  # item 1's two calls, item 2's one; item 3 never started
    last = llm.requests[-1]["messages"]
    result, said = last[-2], last[-1]
    assert result["role"] == "tool" and result["content"] == (
        "1. 11\n11 read\n\nStopped at item 2 of 3: the user sent a new message. Items 2 to 3 weren't done."
    )
    assert said["role"] == "user" and said["content"] == NEW_MESSAGE.format(text="stop, only the first one")
    assert {"state": chat.lines[0]["id"], "text": messages.each_stopped(1, 3)} in chat.lines
    assert fe.load_context()["turns"][-1]["record"] == ["order: Opened order 11"]


async def test_a_message_that_cancels_an_items_card_ends_the_item_too(agent, llm, chat, items, accounts):
    """The card's result tells the item a message follows; the item can't read it, so it ends and its parent does."""
    fe = person(accounts)
    llm.call("for_each", items=["1", "2"], instruction="Save it.")
    llm.call("memory_add", text="Orders mugs in pairs")
    llm.answer("Left the orders alone.")
    await say(agent, "go through my orders")
    card = await chat.next()
    assert "Orders mugs in pairs" in card.text
    await agent.inbound(fe, "no, leave them", topic=agent.session(fe).topic)
    await settle(agent)
    assert chat.states[-1][1] == "cancelled" and not fe.load_memory()
    assert len(item_requests(llm)) == 1  # the item never went on; item 2 never started
    last = llm.requests[-1]["messages"]
    assert last[-2]["content"] == "Stopped at item 1 of 2: the user sent a new message. Items 1 to 2 weren't done."
    assert last[-1]["content"] == NEW_MESSAGE.format(text="no, leave them")
    assert chat.texts()[-1] == "Left the orders alone."


async def test_one_budget_for_the_tree(agent, llm, chat, items, monkeypatch):
    """SPEC §3.3.26-31: an item's calls come off the request's total, and a second for_each has what the
    first left."""
    monkeypatch.setattr(each, "tree_calls", lambda own: 7)
    llm.call("for_each", items=["1", "2"], instruction="Read the order.")  # 1
    for n in ("1", "2"):
        llm.call("order", id=n)  # 2, 4
        llm.answer(f"{n} read")  # 3, 5
    llm.call("for_each", items=["3", "4"], instruction="Read the order.")  # 6
    llm.call("order", id="3")  # 7: the last the tree has
    await say(agent, "read my orders")
    await settle(agent)
    assert chat.texts()[-1] == messages.TREE_LIMIT and len(llm.requests) == 7  # said as the tree's limit
    assert chat.lines[-1]["text"] == messages.each_stopped(0, 2)


async def test_once_per_run_guards_and_end_checks_are_the_trees(agent, llm, chat, items, accounts):
    """SPEC §3.5.13-18: an item that ends on an "are you human?" page is sent back like a request is; the next items,
    and the parent, aren't asked again."""
    fe = person(accounts)

    async def blocked(args, ctx):
        ctx.task.page_url, ctx.task.challenge_page, ctx.task.browsed = "https://shop.example/", "shop.example", True
        return ToolResult("Verify you are human")

    async def none(args, ctx):
        return ToolResult("")

    agent.registry.add(Tool("blocked", "", params(), blocked))
    agent.registry.add(Tool("browser_login", "", params(), none))  # the browser is there
    llm.call("for_each", items=["1", "2"], instruction="Read the order.")
    llm.call("blocked")
    llm.answer("1: couldn't read it")
    llm.answer("1: the site wants a human check")  # after the check sent its draft back
    llm.call("blocked")
    llm.answer("2: the same")
    llm.answer("Neither could be read.")
    await say(agent, "read my orders")
    await settle(agent)
    assert chat.texts()[-1] == "Neither could be read."
    sent_back = [e for e in fe.read_transcript() if e.get("kind") == "check"]
    assert [(e["name"], (e.get("sub") or {}).get("n")) for e in sent_back] == [("challenge", 1)]
    assert "browser_human_check" in item_requests(llm)[2]["messages"][-1]["content"]
