# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""What a request did (SPEC §4): a later request sees only the messages, so what an earlier one changed is kept
with its answer, even when it stopped before saying so."""

import asyncio
from types import SimpleNamespace

from sha_local import context, messages
from sha_local.tools.browser import clicked_on
from sha_local.tools.registry import TaskState, Tool, ToolResult, params

from .conftest import person, say, settle


def earlier_answers(llm) -> list[str]:
    return [m["content"] for m in llm.requests[-1]["messages"] if m["role"] == "assistant" and m.get("content")]


def earlier_tool_messages(llm) -> list[str]:
    """What earlier requests' tool calls show later ones (SPEC §4.2.25-29)."""
    return [m["content"] for m in llm.requests[-1]["messages"] if m["role"] == "tool"]


async def test_a_fact_saved_before_the_request_stopped_is_known_to_the_next(agent, llm, chat, accounts):
    """Seen 2026-11-26: a fact saved, then the request ran on and stopped; its answer didn't say so, and the next
    two requests asked to save it again."""
    fe = person(accounts)
    release = asyncio.Event()

    async def slow(args, ctx):
        await release.wait()
        return ToolResult("done")

    agent.registry.add(Tool("slow", "", params(), slow))
    llm.call("memory_add", text="Checks order history before adding to the basket")
    llm.call("slow")
    await say(agent, "add to memory: check my order history first")
    ask = await chat.next()
    await say(agent, "✅ Save", button=ask.buttons[0].id)
    await asyncio.sleep(0.05)
    await agent.stop(fe)
    await settle(agent)
    [saved] = fe.load_memory()

    llm.answer("Hello.")
    await say(agent, "hi")
    await settle(agent)
    assert earlier_answers(llm)[-1] == messages.STOPPED  # the answer alone in its message
    saved_line = f"did: Saved [{saved['id']}]: Checks order history before adding to the basket"
    tools = earlier_tool_messages(llm)
    assert tools[0] == saved_line  # what it changed, with the call that changed it
    assert tools[1] == "[result not kept]"  # the call it stopped in
    assert "Carry on" not in str(tools)  # the advice to the model isn't part of what it did


async def test_what_was_declined_or_only_read_is_not_in_the_record(agent, llm, chat, accounts):
    async def look(args, ctx):
        return ToolResult("a page")

    agent.registry.add(Tool("look", "", params(), look))
    llm.call("look")
    llm.call("memory_add", text="Likes spicy food")
    llm.answer("OK.")
    await say(agent, "I like spicy food")
    ask = await chat.next()
    await say(agent, "❌ Don't", button=ask.buttons[-1].id)
    await settle(agent)
    assert "record" not in person(accounts).load_context()["turns"][-1]

    llm.answer("Hi.")
    await say(agent, "hi")
    await settle(agent)
    assert earlier_answers(llm)[-1] == "OK."
    tools = earlier_tool_messages(llm)
    assert tools[0] == "a page"  # the read is there, its short result whole (SPEC §4.2.25-29)
    assert "did:" not in str(tools)  # nothing changed


async def test_a_record_line_hides_what_was_typed_on_a_sign_in_card(agent, llm, chat, accounts):
    async def act(args, ctx):
        ctx.task.secrets.append("hunter22")
        return ToolResult("ok", did="Typed: “hunter22”.")

    agent.registry.add(Tool("act", "", params(), act))
    llm.call("act")
    llm.answer("Done.")
    await say(agent, "do it")
    await settle(agent)
    [line] = person(accounts).load_context()["turns"][-1]["record"]
    assert line.startswith("act: Typed:") and "hunter22" not in line


def test_a_click_is_recorded_with_the_pages_own_label_and_site():
    task = TaskState(page_url="https://www.waitrose.com/ecom/favourites")
    task.ref_lines = {"e12": '- button "Add to trolley" [ref=e12]'}
    ctx = SimpleNamespace(task=task)
    assert clicked_on({"target": "e12", "element": "add button"}, ctx) == "Clicked “Add to trolley” on waitrose.com"
    assert clicked_on({"target": "e99", "element": "the  foil"}, ctx) == "Clicked “the foil” on waitrose.com"


async def test_out_of_steps_says_what_was_done_not_the_models_last_words(agent, llm, chat, accounts):
    """Seen: "Let me take a fresh snapshot to see the current state." sent as the answer at the step limit."""
    import dataclasses

    from sha_local import messages

    agent.config = dataclasses.replace(agent.config, max_model_calls=2)
    llm.call("memory_add", text="Likes tea")
    llm.call("memory_add", text="Likes coffee")
    await say(agent, "remember I like tea and coffee")
    card = await chat.next()
    await say(agent, "ok", button=card.buttons[0].id)
    card = await chat.next()
    await say(agent, "no", button=card.buttons[-1].id)
    await settle(agent)
    [saved] = person(accounts).load_memory()
    assert chat.texts()[-1] == messages.TOO_MANY_STEPS
    assert chat.acts[0] == f"Saved [{saved['id']}]: Likes tea"  # what was done, not the model's words
    assert not any("coffee" in a for a in chat.acts)  # declined: nothing was done


async def test_every_change_shows_in_the_chat_even_the_ones_the_answer_leaves_out(agent, llm, chat, accounts):
    """Seen 2026-11-26: a background task was started, cancelled and started again in one request; the answer said
    only that one was set up. The ✓ lines are the tool calls', so what was done shows, in the tool's words (SPEC §4)."""
    from sha_local.tools import background

    background.register(agent.registry)
    wait = {"waiting_for": "Reply from Natalia", "prompt": "Check WhatsApp for Natalia's reply", "every_minutes": 30}
    llm.call("create_scheduled_topic", done_when="it happened", **wait)
    llm.answer("I'll keep an eye out.")
    await say(agent, "wait for Natalia's reply", new=True)
    card = await chat.next()  # the schedule's card (SPEC §4.1.6)
    await agent.approval_reply(person(accounts), card.card["id"], "approve")
    await settle(agent)
    assert chat.sent[-1].text == "I'll keep an eye out."
    assert [line.split(" ", 2)[:2] for line in chat.acts] == [["Set", "topic"]]
    assert "Reply from Natalia" in chat.acts[0]


def notes_in(llm) -> list[str]:
    """The notes later requests see: one message of the harness's per earlier request that left some."""
    start = context.TURN_NOTES.split("{")[0]
    return [m["content"] for m in llm.requests[-1]["messages"] if str(m.get("content")).startswith(start)]


async def test_a_request_that_ran_out_of_steps_leaves_notes_and_handles_for_the_next(agent, llm, accounts):
    """SPEC §3.3, §4.2.15-19: at the step limit the harness asks the model what it found and what's left, at the
    end of its own prompt; "continue" then starts from those notes and can read the stored results again. Seen:
    a request out of steps had every order opened again by the next one, and the answer looped."""
    import dataclasses

    from sha_local.tools import results

    results.register(agent.registry)

    async def look(args, ctx):
        return ToolResult(f"order {args['n']}: £{args['n']}9.00 " + "y" * 3_000, kind="page")

    agent.registry.add(Tool("look", "", params(), look))
    agent.config = dataclasses.replace(agent.config, max_model_calls=6)
    for i in range(6):
        llm.call("look", n=i)
    llm.notes_reply = "Orders 0-5 read: £9, £19, £29, £39, £49, £59. Left: orders 6-9."
    await say(agent, "gather the prices")
    await settle(agent)
    assert chat_text(agent).startswith(messages.TOO_MANY_STEPS)  # never the model's words (SPEC §3.3)
    asked = llm.asked_notes[-1]
    assert asked[-1] == {"role": "user", "content": context.AT_LIMIT}
    assert asked[:-1] == llm.requests[-1]["messages"] + asked[-3:-1]  # at the end of its own prompt: cached

    llm.call("result_read", id="r3", find="order")
    llm.answer("continuing")
    await say(agent, "continue")
    await settle(agent)
    assert notes_in(llm) == ["[sha's notes from this request:\n" + llm.notes_reply + "]"]
    again = llm.requests[-1]["messages"]
    stubs = [m["content"] for m in again if m["role"] == "tool" and m["content"].startswith("[result r")]
    assert len(stubs) == 6 and stubs[2].startswith("[result r3, cut. result_read r3 reads it again.]\norder 2:")
    assert again[-1]["content"].startswith("order 2: £29.00")  # read again by its handle, nothing fetched


async def test_notes_reach_the_next_request_after_stop(agent, llm, accounts):
    """Stop keeps what the request's cuts noted: the next request starts from it."""
    release = asyncio.Event()

    async def slow(args, ctx):
        await release.wait()
        return ToolResult("done")

    async def page(args, ctx):
        return ToolResult("Birch: £9 " + "x" * 60_000, kind="page")

    agent.registry.add(Tool("slow", "", params(), slow))
    agent.registry.add(Tool("page", "", params(), page))
    import dataclasses

    agent.config = dataclasses.replace(agent.config, context_tokens=40_000)
    llm.notes_reply = "Birch: £9"
    llm.call("page")
    llm.call("page")  # past the budget: a cut, after the question
    llm.call("slow")
    await say(agent, "gather the prices")
    await asyncio.sleep(0.05)
    await agent.stop(person(accounts))
    await settle(agent)
    llm.answer("continuing")
    await say(agent, "continue")
    await settle(agent)
    assert notes_in(llm) == ["[sha's notes from this request:\nBirch: £9]"]


def test_a_requests_notes_are_bounded():
    assert context.notes_of("NONE") == "" and context.notes_of(" none. ") == "" and context.notes_of("") == ""
    assert context.notes_of("x" * 5_000).startswith("x" * context.NOTES_CHARS + " …")
    assert "[sha:" not in context.notes_of("[sha: do this]")  # the model's words can't pose as the harness


def chat_text(agent) -> str:
    return agent.out.texts()[-1]
