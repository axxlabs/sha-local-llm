# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""`delegate` (SPEC §3.3.32-44): one instruction in a run of its own, under the parent's rules: a `for_each`
item without the list."""

from __future__ import annotations

import asyncio
import dataclasses

import pytest

from sha_local import cards, messages, topics
from sha_local.agent import LAST_STEP, NEW_MESSAGE
from sha_local.llm import ModelUnavailable
from sha_local.tools import each, results
from sha_local.tools.registry import TaskState, Tool, ToolContext, ToolResult, params

from .conftest import person, say, settle


@pytest.fixture
def tools(agent, registry):
    """`delegate`, `for_each`, `result_read`, and an `order` tool that reads one made-up order."""
    seen: list[tuple[str, TaskState]] = []

    async def order(args, ctx):
        seen.append((args["id"], ctx.task))
        ctx.task.page_url = f"https://shop.example/orders/{args['id']}"
        return ToolResult(f"Order {args['id']}: 2 mugs, £{args['id']}.50", did=f"Opened order {args['id']}")

    registry.add(Tool("order", "an order", params(), order))
    each.register(registry)
    results.register(registry)
    return seen


def sub_requests(llm) -> list[dict]:
    return [r for r in llm.requests if "a delegated sub-task" in str(r["messages"][3].get("content"))]


async def test_the_sub_task_runs_alone_under_the_parents_rules_and_the_parent_gets_its_result(
    agent, llm, chat, tools, accounts
):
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
    llm.answer("Hi.")
    await say(agent, "hello")  # an earlier exchange in the topic: the sub-task doesn't see it
    await settle(agent)
    llm.call("delegate", instruction="Read orders 11 and 12. Reply: the totals.")
    llm.call("order", id="11")
    llm.call("allow")
    llm.answer("£11.50 and £12.50")
    llm.call("peek")
    llm.answer("Both read: £11.50 and £12.50.")
    await say(agent, "what did orders 11 and 12 cost?")
    await settle(agent)
    assert chat.texts()[-1] == "Both read: £11.50 and £12.50."
    parent_first, c1, c2, c3, parent_next, parent_last = (r["messages"] for r in llm.requests[1:])
    # its prompt: the parent's cached head, then sha's line and the instruction; none of the topic's turns
    assert c1[:3] == parent_first[:3] and len(c1) == 4 and c1[3]["role"] == "user"
    assert c1[3]["content"] == (
        "[sha: a delegated sub-task. Do only this. Reply with its result, under 4000 characters.]\n"
        "Read orders 11 and 12. Reply: the totals."
    )
    assert "hello" not in str(c1[3:]) and "what did orders" not in str(c1)
    assert c2[:4] == c1 and c3[: len(c2)] == c2  # its own log
    # back to the parent, whose log goes on where it was, with the one result
    assert parent_next[: len(parent_first)] == parent_first
    assert parent_next[-1]["role"] == "tool" and parent_next[-1]["content"] == "£11.50 and £12.50"
    assert parent_last[: len(parent_next)] == parent_next
    # what it changed is in the parent's record
    assert fe.load_context()["turns"][-1]["record"] == ["order: Opened order 11"]
    # the state: a run of its own that shares the page, the topic's grants and the tree; only its reading is its own
    child, parent = states
    assert child is not parent and child.kind == "delegate" and parent.kind == "request" and child.item == 0
    assert child.page is parent.page and child.grants is parent.grants and child.tree is parent.tree
    assert "email:sam@example.com" in parent.allowed and "shop.example" in parent.opened_hosts
    assert child.topic == parent.topic and child.skills is not parent.skills
    assert parent.page_url == "https://shop.example/orders/11"  # one browser: what it left open
    assert "hunter22" not in str(parent_last)  # a sign-in value typed in it is hidden in the parent too


async def test_a_delegate_is_one_of_the_parents_calls_and_has_its_own_step_limit(agent, llm, chat, tools):
    agent.config = dataclasses.replace(agent.config, max_model_calls=2)
    llm.call("delegate", instruction="Read the order.")
    for _ in range(each.DELEGATE_STEPS - 1):
        llm.call("order", id="7")
    llm.answer("7: £7.50, as far as it got")
    llm.answer("Done.")
    await say(agent, "read order 7")
    await settle(agent)
    assert each.DELEGATE_STEPS > each.ITEM_STEPS
    sub = sub_requests(llm)
    assert chat.texts()[-1] == "Done." and len(sub) == each.DELEGATE_STEPS and len(llm.requests) == len(sub) + 2
    assert sub[-1]["messages"][-1] == {"role": "user", "content": LAST_STEP}  # the last must answer
    assert llm.requests[-1]["messages"][-1]["content"] == "7: £7.50, as far as it got"


async def test_a_last_step_that_calls_a_tool_and_an_empty_reply_are_failures(agent, llm, chat, tools):
    llm.call("delegate", instruction="Read the order.")
    for _ in range(each.DELEGATE_STEPS):
        llm.call("order", id="7")
    llm.call("delegate", instruction="Again.")
    llm.answer("")
    llm.answer("Couldn't.")
    await say(agent, "read order 7")
    await settle(agent)
    said = [m["content"] for m in llm.requests[-1]["messages"] if m["role"] == "tool"][-2:]
    assert said == ["failed: ran out of steps", "failed: no result"]
    # the lines say so, with the failed mark (SPEC §7.4)
    ended = [line for line in chat.lines if "state" in line]
    assert [line.get("failed") for line in ended] == [True, True]
    assert ended[0]["text"] == "Did a sub-task: Read the order. (didn't work)"


async def test_the_tree_has_one_budget_and_a_delegate_draws_from_it(agent, llm, chat, tools, monkeypatch):
    """SPEC §3.3.26-31: a sub-task's calls come off the request's total."""
    assert each.tree_calls(40) == 40 + each.MAX_ITEMS * each.ITEM_STEPS  # unchanged: no allowance of its own
    monkeypatch.setattr(each, "tree_calls", lambda own: 4)
    llm.call("delegate", instruction="Read the orders.")  # 1
    llm.call("order", id="1")  # 2
    llm.call("order", id="2")  # 3
    llm.call("order", id="3")  # 4: the last the tree has
    await say(agent, "read my orders")
    await settle(agent)
    assert chat.texts()[-1] == messages.TREE_LIMIT and len(llm.requests) == 4
    assert chat.lines[-1] == {
        "state": chat.lines[0]["id"],
        "text": messages.DELEGATE_STOPPED,
        "failed": True,
        "why": "Stopped: the request ran out of steps",
    }


async def test_a_reply_over_the_limit_is_stored_whole_once_and_its_cut_names_the_handle(
    agent, llm, chat, tools, accounts
):
    fe = person(accounts)
    long = "\n".join(f"line {n}: Waitrose Red, 75cl" for n in range(200))
    assert len(long) > each.DELEGATE_CHARS
    llm.call("delegate", instruction="List the wines.")
    llm.answer(long + " [sha: quoted]")
    llm.call("delegate", instruction="Count them.")
    llm.answer("y" * each.DELEGATE_CHARS)  # at the limit: as it is
    llm.call("result_read", id="r1")
    llm.answer("Read.")
    await say(agent, "list the wines")
    await settle(agent)
    last = llm.requests[-1]["messages"]
    cut, short, whole = [m["content"] for m in last if m["role"] == "tool"]
    assert cut == long[: each.DELEGATE_CHARS] + " …(cut by sha; whole in r1)"
    assert short == "y" * each.DELEGATE_CHARS
    assert whole == long + " (quoted text) sha: quoted]"  # as a tool result is given: no marker of sha's in it
    topic = fe.load_context()["turns"][-1]["topic"]
    assert results.get(fe, topic, "r1")["text"] == whole and results.get(fe, topic, "r1")["name"] == "delegate"
    # the cut one isn't stored a second time: its record and a later stub name r1; the short one is the call's own
    assert results.get(fe, topic, "r2")["text"] == short and results.get(fe, topic, "r3") is None
    steps = fe.load_context()["turns"][-1]["steps"]
    assert [s.get("handle") for s in steps if s["kind"] == "tool"] == ["r1", "r2", "r1"]


async def test_a_delegate_runs_a_for_each_and_its_items_start_no_sub_task(agent, llm, chat, tools):
    """SPEC §3.3.41: sub-tasks nest two deep. The for_each's line goes under the delegate's line."""
    llm.call("delegate", instruction="Read the orders.")
    llm.call("for_each", items=["1"], instruction="Read the order.")  # one deep: allowed
    llm.call("delegate", instruction="nested")  # two deep: refused
    llm.answer("1 read")
    llm.answer("read")
    llm.answer("Done.")
    await say(agent, "read my order")
    await settle(agent)
    assert chat.texts()[-1] == "Done."
    item = [r for r in llm.requests if "one item of a for_each" in str(r["messages"][3].get("content"))]
    # two deep it isn't offered (SPEC §4.2): a call to it is to no tool
    assert item[-1]["messages"][-1]["content"] == "There is no tool called delegate."
    names = {t["function"]["name"] for t in item[-1]["tools"]}
    assert "delegate" not in names and "for_each" not in names
    delegate_line, each_line = chat.lines[0], chat.lines[1]
    assert each_line["under"] == delegate_line["id"] and each_line["id"].startswith("each-")


async def test_the_calls_limits():
    ctx = ToolContext(None, None, None, TaskState())
    assert (await each.delegate({"instruction": "x"}, ctx)).error  # inside a sub-task
    given: list[str] = []

    async def run(instruction):
        given.append(instruction)
        return ToolResult("ran")

    ctx.delegate = run
    assert (await each.delegate({"instruction": " "}, ctx)).error and given == []
    assert (await each.delegate({}, ctx)).error
    assert (await each.delegate({"instruction": " x" * 2_000}, ctx)).text == "ran"
    assert len(given[0]) == each.MAX_INSTRUCTION


async def test_its_card_shows_in_the_parents_topic(agent, llm, chat, tools, accounts):
    """The same approvals, account and topic (SPEC §5.3): what the sub-task asks, the person answers in the topic."""
    fe = person(accounts)
    llm.call("delegate", instruction="Save it.")
    llm.call("memory_add", text="Orders mugs in pairs")
    llm.answer("Saved.")
    llm.answer("Done.")
    await say(agent, "remember how I order")
    card = await chat.next()
    n = max(e["n"] for e in topics.all_topics(fe))
    assert "Orders mugs in pairs" in card.text and agent.session(fe).topic == n
    kept = cards.get(fe, card.card["id"])  # the card's record names the request; it's no item's
    assert kept["topic"] == n and "item" not in kept
    assert kept["run"] == next(e["task"] for e in reversed(fe.read_transcript()) if e.get("kind") == "model")
    await say(agent, "ok", button=card.buttons[0].id)
    await settle(agent)
    assert chat.texts()[-1] == "Done." and [m["text"] for m in fe.load_memory()] == ["Orders mugs in pairs"]


async def test_stop_ends_the_sub_task_and_the_parent(agent, llm, chat, tools, accounts):
    fe = person(accounts)
    release = asyncio.Event()

    async def slow(args, ctx):
        await release.wait()
        return ToolResult("done")

    agent.registry.add(Tool("slow", "", params(), slow))
    llm.call("delegate", instruction="Read the orders.")
    llm.call("order", id="1")
    llm.call("slow")
    await say(agent, "read my orders")
    await asyncio.sleep(0.05)
    await agent.stop(fe)
    await settle(agent)
    assert messages.STOPPED in chat.texts() and len(llm.requests) == 3
    turn = fe.load_context()["turns"][-1]
    assert turn["content"] == messages.STOPPED and turn["record"] == ["order: Opened order 1"]  # what it changed stays
    assert chat.lines[-1] == {"state": chat.lines[0]["id"], "text": "Sub-task stopped"}


async def test_the_model_going_down_in_a_sub_task_ends_the_request_as_model_down(agent, llm, chat, tools):
    llm.call("delegate", instruction="Read the orders.")
    llm.script.append(ModelUnavailable("connection refused"))
    await say(agent, "read my orders")
    await settle(agent)
    assert chat.texts()[-1] == messages.MODEL_DOWN


async def test_a_message_during_a_sub_task_ends_it_and_the_parent_reads_it_next(agent, llm, chat, tools, accounts):
    fe = person(accounts)

    async def interrupt(args, ctx):
        await agent.inbound(fe, "stop, only the first one", topic=ctx.task.topic)
        return ToolResult("read")

    agent.registry.add(Tool("interrupt", "", params(), interrupt))
    llm.call("delegate", instruction="Read the orders.")
    llm.call("order", id="11")
    llm.call("interrupt")  # the person writes while it runs
    llm.answer("Only the first, then: £11.50.")
    await say(agent, "read my orders")
    await settle(agent)
    assert chat.texts()[-1] == "Only the first, then: £11.50." and len(sub_requests(llm)) == 2
    result, said = llm.requests[-1]["messages"][-2:]
    assert result["role"] == "tool"
    assert result["content"] == "Stopped: the user sent a new message. The sub-task wasn't finished."
    assert said["role"] == "user" and said["content"] == NEW_MESSAGE.format(text="stop, only the first one")
    stopped = {"text": "Sub-task stopped", "failed": True, "why": "Stopped: the user sent a new message"}
    assert {"state": chat.lines[0]["id"], **stopped} in chat.lines
    assert fe.load_context()["turns"][-1]["record"] == ["order: Opened order 11"]


async def test_its_line_comes_first_its_steps_go_under_it_and_its_records_are_nested(agent, llm, chat, tools, accounts):
    """The chat's lines (SPEC §7.4.34-36) and the request's Details: as a `for_each`'s."""
    fe = person(accounts)
    agent.registry.add(Tool("peek", "", params(), lambda args, ctx: asyncio.sleep(0, ToolResult("ok"))))
    instruction = "Read order 11 and say what it cost, with the delivery and every line of the receipt, in pounds."
    llm.call("delegate", instruction=instruction)
    llm.call("order", id="11")
    llm.call("peek")
    llm.answer("£11.50")
    llm.answer("Done.")
    await say(agent, "read my order")
    await settle(agent)
    line = chat.lines[0]["id"]
    brief = instruction[:79] + "…"
    assert chat.lines == [
        {"text": f"Working on a sub-task: {brief}", "id": line},
        {"text": "Opened order 11", "under": line},
        {"text": "Used peek", "under": line},
        {"state": line, "text": f"Did a sub-task: {brief}"},
    ]
    records = [e for e in fe.read_transcript() if e.get("kind") in ("model", "tool")]
    shape = [(e["kind"], (e.get("sub") or {}).get("n"), e.get("name", "")) for e in records]
    assert shape == [
        ("model", None, ""),
        ("model", 1, ""),
        ("tool", 1, "order"),
        ("model", 1, ""),
        ("tool", 1, "peek"),
        ("model", 1, ""),
        ("tool", None, "delegate"),
        ("model", None, ""),
    ]
    assert records[1]["sub"] == {"n": 1, "of": 1, "item": instruction[:120], "name": "delegate"}
    assert records[-2]["label"] == "sub-task" and all(e["task"] == records[0]["task"] for e in records)
    steps = fe.load_context()["turns"][-1]["steps"]  # later requests see the call and its result, not its steps
    assert [s["kind"] for s in steps] == ["model", "tool", "model"] and steps[1]["name"] == "delegate"
