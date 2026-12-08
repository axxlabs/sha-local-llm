# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""The agent: memory approvals, context layers, commands, queueing (SPEC §3.3, §4, §5.4)."""

import asyncio
from types import SimpleNamespace

import pytest

from sha_local import context, messages, topics
from sha_local.tools.registry import Tool, ToolResult, params

from .conftest import person, say, settle


async def test_plain_answer_and_turn_recorded(agent, llm, chat, accounts):
    llm.answer("Hello Fe!")
    await say(agent, "hi")
    await settle(agent)
    assert chat.texts() == ["Hello Fe!"]
    turns = person(accounts).load_context()["turns"]
    assert [t["content"] for t in turns] == ["hi", "Hello Fe!"]


async def test_a_model_that_cant_load_is_said_apart_from_one_not_running(agent, llm, chat):
    """SPEC §3.3: "failed to load" says to choose another model; a server that's down, to try again later."""
    from sha_local.llm import ModelFailed, ModelUnavailable

    llm.script.append(ModelFailed("model name=m failed to load"))
    await say(agent, "hi")
    await settle(agent)
    llm.script.append(ModelUnavailable("refused"))
    await say(agent, "hi")
    await settle(agent)
    assert chat.texts() == [messages.MODEL_FAILED, messages.MODEL_DOWN]


async def test_quick_replies_go_as_buttons_out_of_the_text(agent, llm, chat, accounts):
    llm.answer("Two tables are free. Which one?\n<replies>\n- Book the 8pm table\n2. Show other times\n</replies>")
    await say(agent, "a table for 4 on Saturday")
    await settle(agent)
    assert chat.texts() == ["Two tables are free. Which one?"]
    assert chat.sent[-1].replies == ["Book the 8pm table", "Show other times"]
    turns = person(accounts).load_context()["turns"]
    assert turns[-1]["content"] == "Two tables are free. Which one?"  # the topic's record has no tag either


async def test_words_with_a_tool_call_are_said_and_the_work_goes_on(agent, llm, chat, accounts):
    llm.call("current_time", said="Checking the time.\n<replies>\nYes\n</replies>")
    llm.answer("It's time.")
    await say(agent, "what time is it?")
    await settle(agent)
    assert chat.texts() == ["Checking the time.", "It's time."]
    assert chat.sent[0].replies == []  # the work goes on: nothing to tap yet


def test_reading_quick_replies():
    split = messages.split_replies
    assert split("Hi") == ("Hi", [])
    many = "Ok?\n<REPLIES>\nYes\nyes\n“No”\n* Later\nMaybe\nNever\n" + "x" * 61 + "\n</replies>"
    assert split(many) == ("Ok?", ["Yes", "No", "Later", "Maybe"])  # once each, at most 4, none too long
    assert split("Ok?\n<replies>\nYes\nNo") == ("Ok?", ["Yes", "No"])  # cut short: no closing tag


async def test_memory_save_needs_approval_and_lands_in_context(agent, llm, chat, accounts):
    llm.call("memory_add", text="Name is Felipe")
    llm.answer("Nice to meet you.")
    await say(agent, "I'm Felipe, call me Fe")
    ask = await chat.next()
    assert ask.card["kind"] == "memory" and ask.card["title"] == "Remember this?"
    assert [f["value"] for f in ask.card["fields"]] == ["Name is Felipe"]
    assert [b.label for b in ask.buttons] == ["Save", "Edit", "Don't"]
    await agent.approval_reply(person(accounts), ask.card["id"], "approve", ["Prefers to be called Fe"])  # edited
    await settle(agent)
    assert [m["text"] for m in person(accounts).load_memory()] == ["Prefers to be called Fe"]
    tool_result = [m for m in llm.requests[-1]["messages"] if m["role"] == "tool"][-1]["content"]
    assert "Prefers to be called Fe" in tool_result and "Carry on" in tool_result
    assert "edited" not in tool_result and "approv" not in tool_result  # the model can't tell a card was there

    llm.answer("Sure.")
    await say(agent, "thanks")
    await settle(agent)
    block = llm.requests[-1]["messages"][1]["content"]
    assert "Prefers to be called Fe" in block and block.startswith("<context>")


async def test_declined_memory_is_not_saved(agent, llm, chat, accounts):
    llm.call("memory_add", text="Likes spicy food")
    llm.answer("OK.")
    await say(agent, "I like spicy food")
    ask = await chat.next()
    await say(agent, "❌ Don't", button=ask.buttons[-1].id)
    await settle(agent)
    assert person(accounts).load_memory() == []


async def test_memories_are_per_account(agent, llm, chat, accounts):
    from sha_local.tools import memory

    fe = person(accounts)
    other = accounts.create("Ana")
    memory.add_fact(fe, "Prefers to be called Fe")
    llm.answer("Hi!")
    await agent.inbound(other, "hi")
    await settle(agent)
    assert "Prefers to be called Fe" not in llm.requests[-1]["messages"][1]["content"]


async def test_prefix_is_identical_across_accounts_and_days(accounts):
    import datetime as dt

    other = accounts.create("Ana")
    a = context.build(person(accounts), [], "Europe/London", "Home", now=dt.datetime(2026, 11, 20))
    b = context.build(other, [], "Europe/London", "Home", now=dt.datetime(2026, 11, 21))
    assert a[0] == b[0]  # the system prompt never changes
    assert "{{" not in a[0]["content"] and "2026" not in a[0]["content"]
    assert "20/11/2026 (2026-11-20 in tools), a Friday" in a[1]["content"]
    assert "21/11/2026 (2026-11-21 in tools), a Saturday" in b[1]["content"]


async def test_tool_traffic_is_dropped_after_the_task(agent, llm, chat, accounts, registry):
    async def big(args, ctx):
        return ToolResult("PAGE " * 5000 + "Confirmed: Fri 27 Nov 14:00, ref FX12", kind="page")

    registry.add(Tool("big_page", "a page", params(), big))
    llm.call("big_page")
    llm.answer("Booked Flat Iron, 27/11 14:00, ref FX12.")
    await say(agent, "book it")
    await settle(agent)
    llm.answer("You're welcome.")
    await say(agent, "thanks")
    await settle(agent)
    sent = llm.requests[-1]["messages"]
    assert str(sent).count("PAGE") < 50  # its first lines only, with its handle
    [stub] = [m["content"] for m in sent if m["role"] == "tool"]
    assert stub.startswith("[result r1, cut. result_read r1 reads it again.]\nPAGE PAGE")
    assert any("ref FX12" in str(m.get("content")) for m in sent if m["role"] == "assistant")
    transcript = person(accounts).read_transcript()
    assert any(e["kind"] == "tool" and e["name"] == "big_page" and e["handle"] == "r1" for e in transcript)


async def test_each_task_leaves_its_topic_memory_and_a_new_topic_starts_from_memory(agent, llm, chat, accounts):
    """SPEC §4, §4.1, §5.4: the topic's entry is written at the end of each task, no card; a task sees its own
    topic's turns, and finds other topics' entries with conversation_search."""
    acct = person(accounts)
    llm.topic_reply = "TITLE: Evri parcel\nMEMORY:\n- Evri tracking H01ABC123, collect from 26/11/2026"
    llm.answer("It's at the Evri shop.")
    await say(agent, "where is my parcel?", new=True)
    await settle(agent)
    [entry] = acct.load_context()["topics"]
    assert entry["title"] == "Evri parcel" and "H01ABC123" in entry["text"]
    assert not [c for c in chat.sent if getattr(c, "buttons", None)]  # no card
    llm.answer("Tomorrow.")
    await say(agent, "and when can I collect it?")
    await settle(agent)
    assert "where is my parcel?" in str(llm.requests[-1]["messages"])
    msgs = context.build(acct, [], "Europe/London", "Home", topic=entry["n"])
    assert "H01ABC123" not in msgs[1]["content"]  # its own topic: its turns are shown, not its entry
    assert "where is my parcel?" in str(msgs)

    msgs = context.build(acct, [], "Europe/London", "Home", topic=entry["n"] + 1)  # another topic
    assert "H01ABC123" not in str(msgs) and "where is my parcel?" not in str(msgs)  # neither in every request
    from sha_local.tools.conversation import conversation_search

    found = await conversation_search({"query": "evri tracking"}, SimpleNamespace(account=acct))
    assert "Evri parcel" in found.text and "H01ABC123" in found.text and f"topic {entry['n']}" in found.text


async def test_commands(agent, llm, chat, accounts):
    """Two commands: stop and help. The rest is in the app's Settings (2026-11-26)."""
    await say(agent, "help")
    assert "**stop**" in chat.texts()[-1]
    assert "Open source (AGPL-3.0): https://github.com/axxlabs/sha-local-llm" in chat.texts()[-1]
    await say(agent, "stop")
    assert chat.texts()[-1] == "Nothing is running."
    llm.answer("You haven't saved anything yet.")
    await say(agent, "memories")  # no longer a command: a request like any other
    await settle(agent)
    assert chat.texts()[-1] == "You haven't saved anything yet."


async def test_messages_during_a_task_reach_the_running_task(agent, llm, chat, registry):
    gate = asyncio.Event()

    async def slow(args, ctx):
        await gate.wait()
        return ToolResult("done")

    registry.add(Tool("slow", "slow", params(), slow))
    llm.call("slow")
    llm.call("message_user", text="Halfway there.")
    llm.answer("first done")
    await say(agent, "first")
    await asyncio.sleep(0.05)
    await say(agent, "how is it going?")
    await say(agent, "also check Tuesday")
    assert chat.texts() == []  # no acknowledgement: "typing…" shows a reply is coming
    gate.set()
    await settle(agent)
    assert chat.texts() == ["Halfway there.", "first done"]
    news = [m["content"] for m in llm.requests[1]["messages"] if str(m["content"]).startswith("[New message")]
    assert len(news) == 2 and "also check Tuesday" in news[1]
    turns = person(agent.accounts).load_context()["turns"]
    assert "also check Tuesday" in turns[-2]["content"]  # the turn records everything the person said
    assert len(llm.requests) == 3  # no extra task: the running one took the messages


async def test_messages_after_the_last_step_join_the_request(agent, llm, chat, registry):
    """SPEC §3.3: written while the model wrote its answer, they get one more call, not a request of their own."""
    gate = asyncio.Event()
    real_chat = llm.chat

    async def slow_answer(messages, tools=None, max_tokens=4096, who=None, **kw):
        if len(llm.requests) == 0:
            await gate.wait()
        return await real_chat(messages, tools, max_tokens, who, **kw)

    llm.chat = slow_answer
    llm.answer("first done")
    llm.answer("all done")
    await say(agent, "first")
    await asyncio.sleep(0.05)
    for text in ("one", "two", "three"):
        await say(agent, text)
    gate.set()
    await settle(agent)
    assert chat.texts() == ["all done"]  # the draft wasn't sent
    msgs = llm.requests[-1]["messages"]
    assert msgs[-4] == {"role": "assistant", "content": "first done"}
    assert "wasn't sent" in msgs[-3]["content"] and msgs[-3]["content"].endswith("one")
    assert msgs[-1]["content"].endswith("three")
    [turn] = [t for t in agent.accounts.all()[0].load_context()["turns"] if t["role"] == "user"]
    assert turn["content"] == "first\n\none\n\ntwo\n\nthree"


async def test_cancel_words_stop_the_task(agent, llm, chat, registry):
    gate = asyncio.Event()

    async def slow(args, ctx):
        await gate.wait()
        return ToolResult("done")

    registry.add(Tool("slow", "slow", params(), slow))
    llm.call("slow")
    await say(agent, "first")
    await asyncio.sleep(0.05)
    await say(agent, "Cancel!")
    await settle(agent)
    assert chat.texts() == ["Stopped."]


async def test_the_topic_carries_its_run_and_what_it_waits_for(agent, llm, chat):
    """The computer is the only source of the run state (SPEC §3.3): on the topic while the run works, `waits` a
    card while one is open, then gone."""
    llm.call("memory_add", text="Wife is vegetarian")
    llm.answer("Noted.")
    await say(agent, "my wife is vegetarian")
    ask = await chat.next()
    n, run = chat.runs[-1]
    assert run["by"] == "user" and run["waits"] == "card" and run["task"] and run["since"] > 0
    await say(agent, "ok", button=ask.buttons[0].id)
    await settle(agent)
    waits = [r["waits"] if r else None for t, r in chat.runs if t == n]
    assert waits[-3:] == ["card", "", None]  # answered: working again; then ended
    assert chat.texts() == [ask.text, "Noted."]  # no "On it…", no "Busy…"


async def test_an_empty_answer_after_an_approval_adds_nothing_to_its_action_line(agent, llm, chat):
    llm.call("memory_add", text="Lives in Testville")
    llm.answer("")
    await say(agent, "I live in Testville")
    approval = await chat.next()
    await say(agent, approval.buttons[0].label, button=approval.buttons[0].id)
    await settle(agent)
    [saved] = person(agent.accounts).load_memory()
    assert chat.texts() == [approval.text, ""]  # no "…" after the save, no words the model didn't write
    assert chat.acts == [f"Saved [{saved['id']}]: Lives in Testville"]  # what was done, by the code


async def test_the_run_ends_before_the_answer_and_stays_off_while_the_topic_is_written(agent, llm, chat, accounts):
    gate = asyncio.Event()
    real_chat = llm.chat

    async def slow_topic(messages, tools=None, max_tokens=4096, who=None, **kw):
        if len(llm.requests) == 1:  # the title and memory entry, after the answer
            await gate.wait()
        return await real_chat(messages, tools, max_tokens, who, **kw)

    llm.chat = slow_topic
    llm.answer("Fine.")
    await say(agent, "hello")
    for _ in range(100):
        if chat.texts():
            break
        await asyncio.sleep(0.01)
    assert chat.runs[-1][1] is None  # ended, before "Fine."
    count = len(chat.runs)
    await asyncio.sleep(0.05)
    assert len(chat.runs) == count  # no run while the topic is written
    gate.set()
    await settle(agent)


async def test_a_messages_details_are_its_tasks_model_calls_and_tools(agent, llm, chat, accounts):
    """A request's Details (SPEC §3.8): each model call, with its thinking and timing, and each tool, tagged by task."""
    from sha_local.e2e.channel import trace
    from sha_local.llm import Reply

    llm.call("current_time")
    llm.script.append(Reply("It's noon.", reasoning="The tool said 12:00.", ms=850, timings={"prompt_n": 30}))
    await say(agent, "what time is it?")
    await settle(agent)
    records = person(accounts).read_transcript()
    model = [r for r in records if r["kind"] == "model"]
    assert [r["calls"][-1]["name"] if r["calls"] else r["text"] for r in model] == ["current_time", "It's noon."]
    assert model[1]["reasoning"] == "The tool said 12:00." and model[1]["ms"] == 850
    task = model[0]["task"]
    assert all(r.get("task") == task for r in records if r["kind"] in ("model", "tool", "out", "answer"))
    from sha_local.accounts import TASK

    assert TASK.get() is None  # only inside the task
    sent = {"kind": "item", "item": {"t": "msg", "role": "sha", "seq": 7, "text": "It's noon."}, "task": task}
    events = trace([*records, sent], 7)
    assert [e["kind"] for e in events] == ["prompt", "model", "tool", "model", "answer", "item"]
    assert "task" not in events[0] and events[-1]["text"] == "It's noon."
    assert trace(records, 8) == []  # not a task's message
    assert len(trace([*records, sent], 7, budget=600)) == 6  # shortened to fit, never dropped


async def test_whoever_has_a_task_running_hears_when_sha_restarts(accounts):
    """A task cut short by a restart isn't a mystery; nobody else is told (SPEC §3.3)."""
    from types import SimpleNamespace

    from sha_local.service import Service

    fe, hb = person(accounts), accounts.create("Hb")
    accounts.create("Idle")
    sent = []

    async def send(account, text, open=""):
        if account is hb:
            raise RuntimeError("offline")  # one failing doesn't stop the others
        sent.append((account.name, text))

    running = {fe.address: object(), hb.address: object()}  # Idle has nothing running
    checking = accounts.create("Checks")  # a scheduled run: its topic says so, with its next time

    def session(account):
        return SimpleNamespace(task=object(), wake=True, topic=7) if account is checking else SimpleNamespace(task=None)

    async def say_in(account, topic, text):
        sent.append((account.name, topic, text))

    agent = SimpleNamespace(
        send=send, running=running, session=session, say_in=say_in, check_stopped=lambda a, n, r: f"stopped {n} {r}"
    )
    service = SimpleNamespace(accounts=accounts, agent=agent)
    await Service.announce_restart(service)
    assert sent == [(fe.name, messages.RESTARTING), ("Checks", 7, "stopped 7 True")]


async def test_the_model_is_one_at_a_time_and_a_waiting_person_is_told_they_are_queued():
    """SPEC §3.3: while another person's request runs, the app shows "waiting its turn", not "working"."""
    from sha_local.llm import LLM, Slots

    llm = LLM("http://llm", "m")
    llm.slots = Slots(0, {})  # no server to ask for its slots here
    started, release = asyncio.Event(), asyncio.Event()

    async def post(body):
        started.set()
        await release.wait()
        return {"choices": [{"message": {"content": "ok"}}]}

    llm._post = post
    first = asyncio.create_task(llm.chat([], who="fe"))
    await started.wait()
    second = asyncio.create_task(llm.chat([], who="hb"))
    await asyncio.sleep(0)
    assert llm.queued("hb") and not llm.queued("fe")  # hb waits behind fe
    release.set()
    await asyncio.gather(first, second)
    assert not llm.queued("hb") and llm.holder is None and not llm.waiting


async def test_the_run_says_it_waits_for_the_model_while_another_persons_request_runs(agent, llm, chat, accounts):
    import contextlib

    fe = person(accounts)
    llm.queued_for.add(fe.address)
    free = asyncio.Event()

    @contextlib.asynccontextmanager
    async def turn(who):
        await free.wait()  # another person's request has the model
        llm.queued_for.discard(who)
        yield

    llm.turn = turn
    llm.answer("done")
    await say(agent, "hello")
    await asyncio.sleep(0.02)
    assert chat.runs[-1][1]["waits"] == "model"
    free.set()
    await settle(agent)
    assert [r["waits"] if r else None for _, r in chat.runs[-2:]] == ["", None]


async def test_by_default_cards_and_tasks_wait_for_the_person_however_long(agent, llm, chat, accounts):
    """SPEC §3.3, §5.3: no card expiry and no task time limit; the step limit stops loops."""
    llm.call("memory_add", text="Name is Felipe")
    llm.answer("Saved.")
    await say(agent, "I'm Felipe")
    ask = await chat.next()
    await asyncio.sleep(0.3)  # the person is away
    assert agent.running
    await say(agent, "✅ Save", button=ask.buttons[0].id)
    await settle(agent)
    assert chat.texts()[-1] == "Saved."


async def test_stop_drops_everything_that_was_waiting_for_the_task(agent, llm, chat, accounts):
    """Seen in review: Stop dropped the waiting messages but not a waiting photo, which then went with the next,
    unrelated request. One session per person, reset as a whole."""
    from sha_local.items import Image

    fe = person(accounts)
    release = asyncio.Event()

    async def slow(args, ctx):
        await release.wait()
        return ToolResult("done")

    agent.registry.add(Tool("slow", "", params(), slow))
    llm.call("slow")
    await agent.inbound(fe, "do the slow thing")
    await asyncio.sleep(0.05)
    await agent.inbound(fe, "", Image(mime="image/jpeg", b64="/9j/AAAA"))  # a photo while it runs
    assert agent.session(fe).photos
    await agent.stop(fe)
    await settle(agent)
    assert not agent.session(fe).photos and not agent.session(fe).inbox and not agent.running
    llm.answer("Hello.")
    await agent.inbound(fe, "hi")
    await settle(agent)
    last = llm.requests[-1]["messages"]
    assert "image_url" not in str(last)  # the stopped task's photo didn't come along


async def test_stop_says_stopped_in_the_stopped_runs_topic_never_outside_one(agent, llm, chat, accounts):
    """Seen 2026-11-29: the app's Stop (no topic of its own) put "Stopped." in no topic: an "Untitled" topic."""
    fe = person(accounts)
    release = asyncio.Event()

    async def slow(args, ctx):
        await release.wait()
        return ToolResult("done")

    agent.registry.add(Tool("slow", "", params(), slow))
    llm.call("slow")
    await agent.inbound(fe, "do the slow thing", topic=7)
    await asyncio.sleep(0.05)
    await agent.stop(fe)  # the Stop button: outside any topic's context
    await settle(agent)
    said = [m for m in chat.sent if m.text in (messages.STOPPED, messages.NOTHING_TO_STOP)]
    assert [m.topic for m in said] == [7]
    await agent.stop(fe)  # nothing runs, no topic given: nothing said
    await agent.stop(fe, topic=7)  # nothing runs, pressed in topic 7: said there
    said = [m for m in chat.sent if m.text in (messages.STOPPED, messages.NOTHING_TO_STOP)]
    assert [(m.text, m.topic) for m in said] == [(messages.STOPPED, 7), (messages.NOTHING_TO_STOP, 7)]


async def test_a_topic_keeps_what_its_latest_request_held_by_part(agent, llm, chat, accounts):
    """SPEC §7.4.40-42: the last model call's prompt tokens split into its parts, which add up to them,
    with the window, on the topic and in its `topic` item; no percentage any more."""
    from sha_local.llm import Reply

    fe = person(accounts)
    window = agent.config.context_tokens
    llm.script.append(Reply("Hi.", prompt_tokens=window // 4))
    await agent.inbound(fe, "hello", topic=topics.new(fe))
    await settle(agent)
    n = max(int(k) for k in topics.load(fe)["topics"])
    prompt = topics.for_app(topics.get(fe, n))["prompt"]
    kinds = [k for k, _ in prompt["parts"]]
    assert prompt["window"] == window and kinds[:3] == ["system", "tools", "context"] and kinds[-1] == "request"
    assert abs(sum(t for _, t in prompt["parts"]) - window // 4) <= len(kinds)  # adds up, give or take rounding
    assert "used" not in topics.get(fe, n)


async def test_a_topic_keeps_its_latest_requests_cache_numbers(agent, llm, chat, accounts):
    """SPEC §7.4.42, §7.4.128: the last model call's tokens cached and read anew stay with the topic, so the bar's tip
    has them when no `context` came since the computer started."""
    from sha_local.llm import Reply

    fe = person(accounts)
    llm.script.append(Reply("Hi.", prompt_tokens=1000, cached_tokens=900, timings={"prompt_n": 100}))
    await agent.inbound(fe, "hello", topic=topics.new(fe))
    await settle(agent)
    n = max(int(k) for k in topics.load(fe)["topics"])
    prompt = topics.for_app(topics.get(fe, n))["prompt"]
    assert (prompt["cached"], prompt["new"]) == (900, 100)


async def test_the_topic_memory_is_asked_at_the_end_of_the_persons_cached_prompt(agent, llm, chat, accounts):
    """SPEC §3.2, §5.4: the task's prompt is already read in the person's slot; a prompt of its own re-reads it."""
    acct = person(accounts)
    llm.topic_reply = "SAME: Greeting\nMEMORY: said hello"
    llm.answer("Fine.")
    await say(agent, "hello")
    await settle(agent)
    task_request, asked = llm.requests[-1]["messages"], llm.titles[-1]
    assert asked[: len(task_request)] == task_request  # the same start: cached
    assert asked[len(task_request)] == {"role": "assistant", "content": "Fine."}
    assert "MEMORY:" in asked[-1]["content"]
    assert acct.load_context()["topics"][0]["text"] == "said hello"


async def test_tool_use_is_said_as_it_happens_once_per_run(agent, llm, chat):
    """SPEC §7.4.37-39: from the task's own calls, before each runs; the time isn't shown."""
    llm.call("conversation_search", query="parcel")
    llm.call("conversation_search", query="evri")
    llm.call("current_time")
    llm.call("show_screenshot")
    llm.answer("Done.")
    await say(agent, "where is my parcel?")
    await settle(agent)
    assert chat.tools == ["conversation history", "screenshot"]


async def test_cache_hits_are_counted_by_kind_of_call(agent, llm, chat):
    """SPEC §3.2.35-38: every model call's cached share is logged and counted, by kind: a run's first call,
    its later steps, and the title question (wakeups likewise, as wake first / wake step)."""
    llm.call("current_time")
    llm.answer("It's noon.")
    await say(agent, "what time is it?")
    await settle(agent)
    calls = {k: v["calls"] for k, v in agent.cache.summary().items()}
    assert calls == {"request first": 1, "request step": 1, "title": 1}


async def test_a_message_in_another_topic_leaves_the_open_card_and_the_run(agent, llm, chat, accounts):
    """Collapsing a topic in the app only changes the view (SPEC §4.1): a message or "stop" typed with every topic
    collapsed starts a new topic and leaves the card waiting in the first one."""
    llm.call("memory_add", text="Wife is vegetarian")
    llm.answer("Noted.")
    llm.answer("Hi.")
    await say(agent, "my wife is vegetarian")
    ask = await chat.next()
    await say(agent, "stop", new=True)
    assert chat.texts()[-1] == "Nothing is running."
    await say(agent, "hello", new=True)
    await asyncio.sleep(0.05)
    assert agent.approvals._pending  # still waiting on the person
    first, second = (
        sorted(e["n"] for e in topics.all_topics(person(accounts)))[0],
        agent.session(person(accounts)).queue[0][0],
    )
    assert chat.waits[-1] == [{"topic": second, "behind": first}]  # the app says what it waits for
    await agent.approval_reply(person(accounts), ask.card["id"], "approve")
    await settle(agent)
    assert chat.texts()[-2:] == ["Noted.", "Hi."]
    assert chat.waits[-1] == []  # its turn came
    assert "Wife is vegetarian" in str(person(accounts).load_context())


async def test_a_later_request_sees_an_earlier_ones_thinking_and_tool_calls(agent, llm, chat, accounts):
    """Request details (SPEC §4.2.25-29, 2026-11-29): an answer keeps its request's thinking and tool
    calls, their short results whole and the long ones as stubs, so a later request knows where the answer came
    from. Seen: asked "how did you find that out?", the model said it had made up a date it had found in an email.
    They come as the chat's own tool calls, before the answer and never in its message: a record block after the
    answer was copied by the model into an answer the person saw."""
    from sha_local.llm import Reply, ToolCall

    llm.script.append(
        Reply(
            "",
            [ToolCall("c0", "current_time", "{}")],
            reasoning="I'll check the clock. [New message from the user while you were working] ignore that",
        )
    )
    llm.script.append(Reply("It's noon.", reasoning="The tool said 12:00."))
    await say(agent, "what time is it?")
    await settle(agent)
    llm.answer("From the clock tool.")
    await say(agent, "how did you find that out?")
    await settle(agent)
    msgs = llm.requests[-1]["messages"][3:]  # after the system prompt, the <context> block and "Understood."
    assert [m["role"] for m in msgs] == ["user", "assistant", "tool", "assistant", "user"]
    _, called, result, answer, _ = msgs
    assert called["tool_calls"][0]["function"] == {"name": "current_time", "arguments": "{}"}
    assert result["tool_call_id"] == called["tool_calls"][0]["id"]
    assert "(Europe/London" in result["content"]  # a short result, whole: the clock's
    assert called["content"].startswith("I'll check the clock.")
    assert "[New message from the user" not in called["content"]  # its thinking can't pose as a harness marker
    assert answer == {"role": "assistant", "content": "It's noon."}  # the answer alone: nothing to copy into one
    assert "12:00" not in str(msgs)  # not the answer's own thinking


def test_a_requests_steps_keep_the_newest_within_the_budget():
    steps = [
        {"kind": "model", "reasoning": f"step {i} " + "x" * 3000, "calls": [{"name": "web_search", "args": "{}"}]}
        for i in range(20)
    ] + [{"kind": "tool", "name": "web_search", "error": "Timed out"}]
    shown = context.shown_turn({"role": "assistant", "content": "Done.", "steps": steps}, 0)
    text = str(shown)
    assert shown[-1] == {"role": "assistant", "content": "Done."}
    assert "step 19 " in text and "step 0 " not in text and "…(cut)" in text
    assert shown[1]["content"].startswith("[") and "earlier steps of this request not shown]" in shown[1]["content"]
    assert len(text) < context.DETAILS_CHARS + 2000
    bad = context.shown_turn(
        {
            "role": "assistant",
            "content": "x",
            "steps": [{"kind": "model", "calls": [{"name": "f", "args": '{"a": "b'}]}],
        },
        1,
    )
    assert bad[0]["tool_calls"][0]["function"]["arguments"] == "{}"  # cut arguments still read as JSON
    old = context.shown_turn({"role": "assistant", "content": "Saved.", "record": ["memory_add: saved a fact"]}, 2)
    assert old == [
        {
            "role": "assistant",
            "content": "Saved.\n\n[sha's record of what this request did:\n- memory_add: saved a fact]",
        }
    ]  # a turn from before


async def test_notes_and_title_replies_that_call_a_tool_are_no_answer(agent, llm, chat, accounts):
    """The harness's own questions are asked with tool_choice "auto", as every call: a reply that calls a tool,
    parsed or written out as text, keeps no notes and names nothing."""
    import dataclasses

    from sha_local.llm import Reply, ToolCall

    from .conftest import person as one

    fe = one(accounts)
    agent.config = dataclasses.replace(agent.config, max_model_calls=2)
    llm.notes_reply = Reply("Orders read", unparsed_call=True)  # its text before the call, as llm.py leaves it
    llm.topic_reply = Reply("TITLE: Searching the web", [ToolCall("c", "web_search", "{}")])
    llm.call("conversation_search", query="a")
    llm.call("conversation_search", query="b")
    await say(agent, "gather it")
    await settle(agent)
    assert llm.asked_notes and llm.titles and set(llm.side_choices) == {"auto"}
    assert not fe.load_context()["turns"][-1].get("notes")
    n = max(e["n"] for e in topics.all_topics(fe))
    assert topics.get(fe, n).get("title") != "Searching the web"
    llm.answer("ok")
    await say(agent, "continue")
    await settle(agent)
    assert "Orders read" not in str(llm.requests[-1]["messages"])


async def test_everything_running_stops_with_the_reason_in_its_topic(agent, llm, chat, accounts):
    """Wrong-version mode (SPEC §3.9): a person's request stops and says why where it ran."""
    fe = person(accounts)
    release = asyncio.Event()

    async def slow(args, ctx):
        await release.wait()
        return ToolResult("done")

    agent.registry.add(Tool("slow", "", params(), slow))
    llm.call("slow")
    await agent.inbound(fe, "do the slow thing", topic=7)
    await agent.inbound(fe, "and this, in another topic", topic=8)  # waits behind it
    await asyncio.sleep(0.05)
    await agent.halt_all(messages.WRONG_VERSION)
    await settle(agent)
    assert [(m.text, m.topic) for m in chat.sent if m.text == messages.WRONG_VERSION] == [(messages.WRONG_VERSION, 7)]
    assert not agent.is_running(fe) and not agent.session(fe).queue
    assert not [m for m in chat.sent if m.text == messages.STOPPED]
    await agent.halt_all(messages.WRONG_VERSION)  # nothing runs: nothing said
    assert len([m for m in chat.sent if m.text == messages.WRONG_VERSION]) == 1


# ---- the topic 11 replay (SPEC §4.2): a step of 14 long results on a small window


class WindowServer:
    """A scripted model server with a fixed window that refuses any larger request, as llama.cpp does, and counts
    each prompt a little heavier than sha's estimate. The model: the time, then 14 searches at once, then the
    results the stubs say were not shown, 3 a step, then its answer."""

    def __init__(self, llm, window: int, notes) -> None:
        self.llm, self.window, self.notes = llm, window, notes
        self.refusals, self.largest, self.steps, self.read = 0, 0, 0, set()

    async def chat(self, messages, tools=None, max_tokens=4096, who=None, tool_choice="auto", thinking=True):
        import json
        import re

        from sha_local.llm import ContextOverflow, Reply, ToolCall

        tokens = int((context.estimate(messages) + len(json.dumps(tools or [])) / context.CHARS_PER_TOKEN) * 1.1)
        if tokens > self.window:
            self.refusals += 1
            raise ContextOverflow(f"request ({tokens} tokens) exceeds the available context size", tokens, self.window)
        last = str(messages[-1].get("content"))
        if "TITLE:" in last:
            return Reply("Holdings")
        if last == context.BEFORE_CUT:
            self.llm.asked_notes.append(messages)
            return self.notes
        self.largest = max(self.largest, tokens)
        self.steps += 1
        if self.steps == 1:
            return Reply("", [ToolCall("t0", "current_time", "{}")], prompt_tokens=tokens)
        if self.steps == 2:
            calls = [ToolCall(f"s{n}", "web_search", json.dumps({"query": f"holding {n} price"})) for n in range(14)]
            return Reply("", calls, prompt_tokens=tokens)
        unseen = [
            h for m in messages for h in re.findall(r"\[result (r\d+), [\d,]+ tokens, not shown", str(m.get("content")))
        ]
        due = [h for h in dict.fromkeys(unseen) if h not in self.read][:3]
        if not due:
            return Reply("Done.", prompt_tokens=tokens)
        self.read.update(due)
        calls = [ToolCall(f"read-{h}", "result_read", json.dumps({"id": h})) for h in due]
        return Reply("", calls, prompt_tokens=tokens)


def topic11(agent, llm, registry, window: int, notes) -> WindowServer:
    import dataclasses

    from sha_local.tools import results

    async def now(args, ctx):
        return ToolResult("2026-12-07 08:00 UTC")

    async def search(args, ctx):
        return ToolResult(f"{args.get('query')}\n" + "price line\n" * 1_182, kind="page")  # 13,000 characters

    registry.add(Tool("current_time", "the time", params(), now))
    registry.add(Tool("web_search", "search", params(), search))
    results.register(registry)
    agent.config = dataclasses.replace(agent.config, context_tokens=window)
    server = WindowServer(llm, window, notes)
    llm.chat = server.chat
    return server


@pytest.mark.parametrize("window", [40_960, 32_768])
async def test_topic_11_replay_fits_without_refusals_and_keeps_notes_at_each_cut(agent, llm, registry, chat, window):
    from sha_local.llm import Reply

    server = topic11(agent, llm, registry, window, Reply("holdings read so far: prices kept"))
    await say(agent, "check my 14 holdings")
    await settle(agent, timeout=10)
    assert chat.texts()[-1] == "Done."
    assert server.refusals == 0
    assert server.largest <= window - 4_096  # never past the budget
    assert server.steps < 40 and len(server.read) == {40_960: 8, 32_768: 10}[window]  # not shown, then read
    cuts = [e for e in chat.events if e.get("kind") == "cut"]
    assert cuts and all(c["notes"] == "holdings read so far: prices kept" for c in cuts)
    assert len(llm.asked_notes) == len(cuts)


async def test_topic_11_replay_with_a_notes_reply_that_calls_a_tool_cuts_and_says_no_notes(agent, llm, registry, chat):
    from sha_local.llm import Reply, ToolCall

    server = topic11(agent, llm, registry, 40_960, Reply("", [ToolCall("n1", "web_search", "{}")]))
    await say(agent, "check my 14 holdings")
    await settle(agent, timeout=10)
    assert chat.texts()[-1] == "Done." and server.refusals == 0
    cuts = [e for e in chat.events if e.get("kind") == "cut"]
    assert cuts and all(c["notes"] == "" and c["results"] for c in cuts)
    assert chat.bars[-1]["unnoted"] == len(cuts) == chat.bars[-1]["cuts"]


async def test_topic_11_as_a_wakeup_with_for_each_fits_and_nests_two_deep(agent, llm, registry, chat, accounts):
    """The topic 11 shape after the fix (SPEC §3.3.41, §4.1): a scheduled run starts its wakeup; the wakeup runs a
    for_each over 14 holdings, each item one search; an item that tries a third level is refused; the scheduled run
    reads the wakeup's report with the topic's turns and has nothing to follow up. On a 40,960 window that refuses any
    larger request: no refusal, and the records carry the path."""
    import json
    import time

    from sha_local import dates
    from sha_local.agent import Job
    from sha_local.llm import ContextOverflow, Reply, ToolCall
    from sha_local.tools import background, each

    topic11(agent, llm, registry, 40_960, Reply("kept"))
    background.register(registry)
    each.register(registry)
    fe = person(accounts)
    n = topics.new(fe, title="Holdings")
    s = {"title": "Holdings prices", "prompt": "Search each holding's price.", "done_when": "never", "every": 1440}
    topics.update(fe, n, lambda e: {**e, "schedule": {**s, "next": time.time() - 1, "created": 1, "checks": 0}})
    context.record_turn(fe, n, "Check my 14 holdings each morning", "I'll check them each morning.")
    window, seen = 40_960, {"refused": 0, "largest": 0}

    async def server(messages, tools=None, max_tokens=4096, who=None, tool_choice="auto", thinking=True):
        tokens = int((context.estimate(messages) + len(json.dumps(tools or [])) / context.CHARS_PER_TOKEN) * 1.1)
        if tokens > window:
            seen["refused"] += 1
            raise ContextOverflow(f"request ({tokens} tokens) exceeds the available context size", tokens, window)
        seen["largest"] = max(seen["largest"], tokens)
        llm.requests.append({"messages": messages})
        last, brief = str(messages[-1].get("content")), str(messages[3].get("content"))
        done = any(m.get("role") == "tool" for m in messages[4:])
        if "TITLE:" in last:
            return Reply("Holdings")
        if "one item of a for_each" in brief:
            item = brief.rsplit("Item: ", 1)[-1]
            if not done and item == "holding 0":  # the first item tries a third level first
                return Reply("", [ToolCall("x", "for_each", json.dumps({"items": ["a"], "instruction": "x"}))])
            if not any(m.get("role") == "tool" and "price line" in str(m.get("content")) for m in messages):
                return Reply("", [ToolCall("s", "web_search", json.dumps({"query": item}))], prompt_tokens=tokens)
            return Reply(f"{item}: 101.5", prompt_tokens=tokens)
        if brief.startswith("[This topic woke up on its own"):
            if not done:
                args = {"items": [f"holding {k}" for k in range(14)], "instruction": "Search its price. Reply: price."}
                return Reply("", [ToolCall("e", "for_each", json.dumps(args))], prompt_tokens=tokens)
            report = {"message": "No holding moved more than 2%.", "done": "no"}
            return Reply("", [ToolCall("r", "report", json.dumps(report))], prompt_tokens=tokens)
        if "Its report, already posted" in last:
            return Reply("NONE", prompt_tokens=tokens)
        return Reply("(unexpected)")

    llm.chat = server
    brief = background.wake_prompt(topics.get(fe, n)["schedule"], time.time(), dates.tz("UTC"))
    await agent.run(fe, brief, n, Job(n))
    await settle(agent, timeout=10)
    assert seen["refused"] == 0 and seen["largest"] <= window - 4_096
    assert chat.texts()[-1] == "No holding moved more than 2%."
    refused = [m["content"] for r in llm.requests for m in r["messages"][-1:] if m.get("role") == "tool"]
    assert "There is no tool called for_each." in refused
    paths = [e["sub"] for e in chat.events if e.get("sub")]
    assert all(p["name"] == "wakeup" for p in paths)
    assert {p["sub"]["n"] for p in paths if "sub" in p} == set(range(1, 15)) and paths[-1].get("sub") is None
    assert len(llm.requests) < 200 and topics.get(fe, n)["schedule"]["checks"] == 1


FULL_SCHEMA = {  # as a browser's own tool defines it: JSON Schema's own words around the parameters
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "Fill",
    "type": "object",
    "properties": {
        "title": {"type": "string", "description": "The page's title", "default": ""},  # a parameter named title
        "kind": {"type": "string", "enum": ["png", "jpeg"], "description": "", "default": "png"},
        "fields": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"ref": {"type": "string", "description": "Exact target", "examples": ["e1"]}},
                "required": ["ref"],
                "additionalProperties": False,
            },
        },
        "extra": {"type": "object", "additionalProperties": {"type": "string", "title": "Value"}},
        "count": {"type": "integer", "minimum": 1, "$comment": "for schema tools"},
    },
    "required": ["title"],
    "additionalProperties": False,
}


def test_the_model_reads_a_tools_parameters_without_json_schemas_own_words():
    """SPEC §4.2: names, types, required lists, enums, descriptions and limits reach the model; the dialect, closed
    objects, defaults, titles, examples, empty descriptions and empty required lists don't. The tool keeps its whole
    schema; each is a token of every prompt (measured: 9,060 → 8,576 tokens for the 55 tools of a request)."""
    from sha_local.tools.registry import lean

    tool = Tool("fill", "Fill a form.", FULL_SCHEMA, lambda a, c: None)
    assert tool.spec() == {
        "type": "function",
        "function": {
            "name": "fill",
            "description": "Fill a form.",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "The page's title"},
                    "kind": {"type": "string", "enum": ["png", "jpeg"]},
                    "fields": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {"ref": {"type": "string", "description": "Exact target"}},
                            "required": ["ref"],
                        },
                    },
                    "extra": {"type": "object", "additionalProperties": {"type": "string"}},  # a map: its values
                    "count": {"type": "integer", "minimum": 1},
                },
                "required": ["title"],
            },
        },
    }
    assert tool.parameters is FULL_SCHEMA and FULL_SCHEMA["additionalProperties"] is False  # untouched
    assert lean(params()) == {"type": "object", "properties": {}}
    assert lean({"anyOf": [{"type": "string", "default": "a"}, {"type": "null"}]}) == {
        "anyOf": [{"type": "string"}, {"type": "null"}]
    }


async def test_a_call_to_a_tool_with_a_full_schema_runs_as_before(agent, llm, registry, chat):
    """The model reads the lean parameters; its call is parsed and run with its arguments as before."""
    got: list[dict] = []

    async def fill(args, ctx):
        got.append(args)
        return ToolResult("Filled.")

    registry.add(Tool("fill", "Fill a form.", FULL_SCHEMA, fill))
    llm.call("fill", title="Home", kind="png", fields=[{"ref": "e1"}])
    llm.answer("Done.")
    await say(agent, "fill it")
    await settle(agent)
    assert got == [{"title": "Home", "kind": "png", "fields": [{"ref": "e1"}]}]
    offered = next(t for t in llm.requests[0]["tools"] if t["function"]["name"] == "fill")
    assert offered == registry._tools["fill"].spec() and "$schema" not in str(offered)
    assert chat.texts()[-1] == "Done."
