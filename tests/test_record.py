# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""What a request did (SPEC §4): a later request sees only the messages, so what an earlier one changed is kept
with its answer, even when it stopped before saying so."""

import asyncio
from types import SimpleNamespace

from sha_local import messages
from sha_local.tools.browser import clicked_on
from sha_local.tools.registry import TaskState, Tool, ToolResult, params

from .conftest import person, say, settle


def earlier_answers(llm) -> list[str]:
    return [m["content"] for m in llm.requests[-1]["messages"] if m["role"] == "assistant" and m.get("content")]


def earlier_tool_messages(llm) -> list[str]:
    """What earlier requests' tool calls show later ones (SPEC §4 "Request details"): never their results."""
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
    assert tools[0] == f"[result not kept]\n{saved_line}"  # what it changed, with the call that changed it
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
    assert tools[0] == "[result not kept]"  # the read is there, its result ("a page") isn't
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
    await settle(agent)
    assert chat.sent[-1].text == "I'll keep an eye out."
    assert [line.split(" ", 2)[:2] for line in chat.acts] == [["Set", "topic"]]
    assert "Reply from Natalia" in chat.acts[0]


def notes_in(llm) -> list[str]:
    """The notes later requests see: the arguments of earlier requests' note calls."""
    import json

    return [
        json.loads(c["function"]["arguments"]).get("text", "")
        for m in llm.requests[-1]["messages"]
        for c in m.get("tool_calls") or []
        if c["function"]["name"] == "note"
    ]


async def test_notes_reach_the_next_request_after_the_step_limit_even_past_its_steps_budget(agent, llm, accounts):
    """A request continued after the step limit starts from its notes; the steps kept are cut at 16,000 characters,
    never its notes."""
    import dataclasses

    from sha_local import context
    from sha_local.tools import notes

    notes.register(agent.registry)

    async def look(args, ctx):
        return ToolResult("a page", kind="page")

    agent.registry.add(Tool("look", "", params(), look))
    agent.config = dataclasses.replace(agent.config, max_model_calls=14)
    long = ('Item 1: "Alder" at £12\n' * 70)[: notes.NOTE_CHARS - 1] + "."  # quotes, new lines: escaped in JSON
    llm.call("note", text=long)
    for i in range(13):
        llm.call("look", query=f"{i} " + "y" * 3_000)
    await say(agent, "gather the prices")
    await settle(agent)
    assert chat_text(agent).startswith(messages.TOO_MANY_STEPS)

    llm.answer("continuing")
    await say(agent, "continue")
    await settle(agent)
    assert notes_in(llm) == [long]  # whole, past the 16,000 characters of steps
    assert "earlier steps of this request not shown" in str(llm.requests[-1]["messages"])
    steps = sum(len(str(m)) for m in llm.requests[-1]["messages"] if m["role"] in ("assistant", "tool"))
    assert steps > context.DETAILS_CHARS


async def test_notes_reach_the_next_request_after_stop(agent, llm, accounts):
    from sha_local.tools import notes

    notes.register(agent.registry)
    release = asyncio.Event()

    async def slow(args, ctx):
        await release.wait()
        return ToolResult("done")

    agent.registry.add(Tool("slow", "", params(), slow))
    llm.call("note", text="Birch: £9")
    llm.call("slow")
    await say(agent, "gather the prices")
    await asyncio.sleep(0.05)
    await agent.stop(person(accounts))
    await settle(agent)
    llm.answer("continuing")
    await say(agent, "continue")
    await settle(agent)
    assert notes_in(llm) == ["Birch: £9"]


async def test_notes_have_caps():
    from sha_local.tools import notes

    ctx = SimpleNamespace(task=TaskState())
    assert (await notes.note({"text": "x" * notes.NOTE_CHARS}, ctx)).text == "Noted."
    too_long = await notes.note({"text": "x" * (notes.NOTE_CHARS + 1)}, ctx)
    assert too_long.error and ctx.task.notes_chars == notes.NOTE_CHARS
    for _ in range(3):
        assert (await notes.note({"text": "x" * notes.NOTE_CHARS}, ctx)).text == "Noted."
    full = await notes.note({"text": "x"}, ctx)
    assert full.error and full.text == "Notes full." and ctx.task.notes_chars == notes.TASK_NOTE_CHARS


def chat_text(agent) -> str:
    return agent.out.texts()[-1]
