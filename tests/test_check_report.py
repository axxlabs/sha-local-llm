# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""A check (SPEC §4.1): the wakeup decides with `report`, the computer posts it, the scheduled run only follows up.
Scripted model servers only."""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import pytest

from sha_local import context, messages, topics
from sha_local.agent import WAKEUP
from sha_local.llm import Reply, ToolCall
from sha_local.tools import background, each, results, scopes
from sha_local.tools.registry import TaskState, Tool, ToolResult, params

from .conftest import person, settle
from .test_background import idle, reported, waiting_topic

EVENT = "Sam replied about Saturday"


@pytest.fixture
def runner(agent, registry):
    background.register(registry)
    each.register(registry)
    return background.Runner(agent.accounts, agent, "Europe/London")


# ---- the decision table (background.finish)


@pytest.mark.parametrize(
    "done_when, done, question, answered, last, how, show, state",
    [
        (background.NEVER, "no", "", False, False, "notify", "report", ""),
        (background.NEVER, "yes", "", False, False, "notify", "report", ""),  # it never ends
        (background.NEVER, "cannot", "", False, False, "failed", "report", "failed"),
        (background.NEVER, "no", "Which one?", False, False, "needs_you", "report", "waiting"),
        (EVENT, "no", "", False, False, "waiting", "", ""),  # a quiet event wait
        (EVENT, "no", "", True, False, "notify", "report", ""),  # a card answered in it
        (EVENT, "no", "Which one?", False, False, "needs_you", "report", "waiting"),
        (EVENT, "yes", "", False, False, "done", "report", "done"),
        (EVENT, "cannot", "", False, False, "failed", "report", "failed"),
        (EVENT, "no", "", False, True, "done", "report", "done"),  # the last check of a once
    ],
)
def test_finish_decides_from_the_report_and_the_schedules_kind(
    accounts, done_when, done, question, answered, last, how, show, state
):
    fe = person(accounts)
    over = {"repeat": "once", "at": ["2020-01-01 09:00"], "tz": "UTC"} if last else {}
    n = waiting_topic(fe, done_when=done_when, **over)
    assert background.finish(fe, n, reported("Seen.", done, question), answered) == (how, show)
    entry = topics.get(fe, n)
    ends = done == "cannot" or (done == "yes" and done_when != background.NEVER) or last
    assert ("schedule" not in entry) == ends and entry["state"] == state
    if not ends:
        s = entry["schedule"]
        assert s["last_how"] == how and s["checks"] == 1 and bool(s.get("paused")) == bool(question)


def test_a_schedule_that_never_ends_has_no_silent_row(accounts):
    fe = person(accounts)
    for done in background.DONE:
        for question in ("", "Which one?"):
            for answered in (False, True):
                n = waiting_topic(fe, done_when=background.NEVER)
                assert background.finish(fe, n, reported("Seen.", done, question), answered)[1] == "report"


def test_a_failed_wakeup_and_a_deleted_schedule(accounts):
    fe = person(accounts)
    n = waiting_topic(fe, done_when=background.NEVER)
    failed = scopes.result(scopes.ERROR, reason="step_limit")
    assert background.finish(fe, n, failed) == ("error", "error")
    assert background.finish(fe, n, failed) == ("error", "")  # said once
    assert background.finish(fe, n, reported("Back.")) == ("notify", "report")
    background.stop(fe, n)
    assert background.finish(fe, n, reported("Seen.")) == ("", "")


# ---- the scheduled run: always after the posted report, never over it


def first_call_of_the_scheduled_run(llm, chat, fe, n) -> dict:
    """What had happened when the scheduled run's model was first called."""
    seen: dict = {}
    chat_ = llm.chat

    async def server(messages_, tools=None, **kw):
        if "Its report, already posted" in str(messages_[-1].get("content")) and not seen:
            seen.update(
                texts=chat.texts(),
                schedule=dict(background.schedule_of(fe, n) or {}),
                turns=[t["content"] for t in fe.load_context()["turns"] if t.get("topic") == n],
                tools=[t["function"]["name"] for t in tools or []],
            )
        return await chat_(messages_, tools, **kw)

    llm.chat = server
    return seen


async def test_the_report_is_posted_and_written_before_the_scheduled_run_which_cannot_change_it(
    runner, agent, llm, chat, accounts
):
    fe = person(accounts)
    n = waiting_topic(fe, done_when=background.NEVER)
    seen = first_call_of_the_scheduled_run(llm, chat, fe, n)
    idle(agent)
    llm.call("report", message="Sam wrote: maybe Sunday.", done="no")  # the wakeup
    llm.call("report", message="Nothing new.", done="no")  # the scheduled run tries to rewrite it
    llm.answer("Added a note to the calendar.")  # its words, after work
    await runner.tick()
    await settle(agent)
    assert seen["texts"] == ["Sam wrote: maybe Sunday."]  # posted before its first call
    assert seen["schedule"]["checks"] == 1 and seen["schedule"]["last_how"] == "notify"
    assert seen["turns"][-1] == "Sam wrote: maybe Sunday."  # kept as a turn already
    assert "report" not in seen["tools"]  # no outcome tool
    assert llm.requests[2]["messages"][-1]["content"] == "There is no tool called report."
    assert chat.texts() == ["Sam wrote: maybe Sunday.", "Added a note to the calendar."]  # its words: a second one
    s = topics.get(fe, n)["schedule"]
    assert s["checks"] == 1 and s["last_how"] == "notify"  # as the report left it
    turns = [t for t in fe.load_context()["turns"] if t.get("topic") == n]
    assert [t["content"] for t in turns[-4:]] == [
        "[This topic woke up on its own, check 1]",
        "Sam wrote: maybe Sunday.",
        "[sha: after this topic's check]",
        "Added a note to the calendar.",
    ]


async def test_a_scheduled_run_that_replies_none_posts_nothing(runner, agent, llm, chat, accounts):
    fe = person(accounts)
    n = waiting_topic(fe, done_when=background.NEVER)
    before = len(fe.load_context()["turns"])
    idle(agent)
    llm.call("report", message="Nothing new.", done="no")
    llm.answer("NONE")
    await runner.tick()
    await settle(agent)
    assert chat.texts() == ["Nothing new."]
    turns = fe.load_context()["turns"]
    assert len(turns) == before + 2 and turns[-1]["content"] == "Nothing new." and turns[-1]["topic"] == n


async def test_the_scheduled_run_always_runs_and_may_stop_the_schedule(runner, agent, llm, chat, accounts):
    """A quiet event wait with nothing found: the scheduled run still runs, and may end the schedule."""
    fe = person(accounts)
    n = waiting_topic(fe)
    idle(agent)
    llm.call("report", message="No reply yet.", done="no", found=[])
    llm.call("topic_stop")
    llm.answer("NONE")
    await runner.tick()
    await settle(agent)
    assert len(llm.requests) == 3  # the wakeup, then the scheduled run's two calls
    assert background.schedule_of(fe, n) is None and not chat.texts()
    assert any("Stopped topic" in a or "Stopped this topic" in a for a in chat.acts)


async def test_no_scheduled_run_when_the_schedule_was_deleted_meanwhile(runner, agent, llm, chat, accounts, registry):
    fe = person(accounts)
    n = waiting_topic(fe)

    async def deleted(args, ctx):  # the person's Delete, while the wakeup works
        background.stop(ctx.account, n)
        return ToolResult("ok")

    registry.add(Tool("look", "look", params(), deleted))
    idle(agent)
    llm.call("look")
    llm.call("report", message="Seen.", done="no")
    llm.answer("NONE")
    await runner.tick()
    await settle(agent)
    assert len(llm.requests) == 2 and not chat.texts()


async def test_stop_during_the_scheduled_run_leaves_the_report_and_the_schedule(
    runner, agent, llm, chat, accounts, registry
):
    fe = person(accounts)
    n = waiting_topic(fe, done_when=background.NEVER)
    started = asyncio.Event()

    async def slow(args, ctx):
        started.set()
        await asyncio.Event().wait()
        return ToolResult("never")

    registry.add(Tool("slow", "slow", params(), slow))
    idle(agent)
    llm.call("report", message="Sam wrote.", done="no")
    llm.call("slow")  # the scheduled run's follow-up
    await runner.tick()
    await asyncio.wait_for(started.wait(), 3)
    after = dict(background.schedule_of(fe, n))
    await agent.stop(fe, topic=n)
    await settle(agent)
    assert chat.texts() == ["Sam wrote.", messages.STOPPED]
    s = background.schedule_of(fe, n)
    assert s["next"] == after["next"] and s["checks"] == 1 and s["last_how"] == "notify"


async def test_a_restart_after_the_report_moves_nothing(agent, chat, accounts):
    fe = person(accounts)
    n = waiting_topic(fe, done_when=background.NEVER)
    background.change(fe, n, lambda s: {**s, "next": time.time() + 3600, "last_how": "notify"})
    agent.run_mark(fe, n, {"task": "t", "by": "schedule", "since": 1, "waits": "", "posted": True})
    await agent.recover(fe)
    assert chat.texts() == [messages.RUN_LOST] and background.schedule_of(fe, n)["last_how"] == "notify"


# ---- the wakeup: fresh, from the schedule's prompt only


async def test_the_wakeups_brief_is_its_schedule_only(runner, agent, llm, chat, accounts):
    fe = person(accounts)
    n = waiting_topic(fe, done_when=background.NEVER)
    context.record_turn(fe, n, "[This topic woke up on its own, check 1]", "Yesterday: one request from P.X.")
    s = background.schedule_of(fe, n)
    idle(agent)
    llm.call("report", message="Seen.", done="no")
    llm.answer("NONE")
    await runner.tick()
    await settle(agent)
    sent = llm.requests[0]["messages"]
    assert len(sent) == 4 and sent[-1]["content"] == background.wake_prompt(s, time.time(), None)
    assert "P.X." not in str(sent) and "Tell me when Sam answers" not in str(sent)
    assert "P.X." in str(llm.requests[1]["messages"])  # the scheduled run has the turns


# ---- tool lists by kind


def test_each_kind_of_run_gets_the_tools_it_can_use(agent, registry):
    background.register(registry)
    each.register(registry)
    names = lambda specs: [t["function"]["name"] for t in specs]  # noqa: E731
    request, scheduled = names(agent.tool_list("request")), names(agent.tool_list("scheduled"))
    assert request == scheduled == names(registry.specs()) and "report" not in request
    assert {"create_scheduled_topic", "for_each", "delegate", "topic_stop"} <= set(request)
    wakeup = names(agent.tool_list(WAKEUP, 1, wakeup=True))
    assert wakeup[-1] == "report" and wakeup[:-1] == [n for n in request if n != "create_scheduled_topic"]
    under_wakeup = names(agent.tool_list("item", 2, wakeup=True))
    assert not {"report", "create_scheduled_topic", "for_each", "delegate"} & set(under_wakeup)
    under_scheduled = names(agent.tool_list("delegate", 1))
    assert under_scheduled == request
    assert not {"for_each", "delegate"} & set(names(agent.tool_list("item", 2)))


# ---- found items, and the notes of a cut


async def test_a_found_item_with_an_unknown_handle_keeps_its_text(accounts):
    fe = person(accounts)
    n = topics.new(fe, title="x")
    handle = results.Store(fe, n).put("page", "{}", "a page " * 100)
    ctx = SimpleNamespace(account=fe, task=TaskState(topic=n, report={}))
    found = [{"id": handle, "text": "P.X. asked to connect"}, {"id": "r99", "text": "a message"}, {"text": "x"}]
    assert not (await background.report({"message": "m", "done": "no", "found": found}, ctx)).error
    assert ctx.task.report["found"] == [
        {"id": handle, "text": "P.X. asked to connect"},
        {"text": "a message"},
        {"text": "x"},
    ]


def test_a_stub_carries_what_the_report_found_in_it():
    prompt = context.Prompt(lambda start: start, [{"role": "user", "content": "go"}], 40_960)
    for h in ("r1", "r2"):
        call = {"id": h, "type": "function", "function": {"name": "browse", "arguments": "{}"}}
        prompt.add({"role": "assistant", "content": "", "tool_calls": [call]})
        prompt.add({"role": "tool", "tool_call_id": h, "content": "nav\n" * 500, "_handle": h, "_kind": "page"})
    prompt.add({"role": "assistant", "content": "", "tool_calls": [{**call, "id": "x"}]})
    context.cut(prompt, {"r1": "P.X. asked to connect"})
    stubs = [m["content"] for m in prompt.task if m.get("_cut")]
    assert stubs[0].endswith("\nP.X. asked to connect") and stubs[1].endswith("\nnav nav nav")


# ---- the replay of run c32db8b7b783 (2026-12-08: the LinkedIn check that said nothing)


async def test_replay_of_the_linkedin_check_posts_one_message_and_refuses_no_call(
    runner, agent, llm, chat, accounts, registry
):
    """The run's shape: a daily report that never ends, on a 40,960 window. The wakeup opens five raw pages; the
    first notes side call replies with a tool call (no notes); it reads the request again; the second side call
    replies with `report` (its notes, and the stub of what it found carries the finding); the wakeup ends with
    `report`; the scheduled run has nothing to add. One message, the wakeup's, posted before the scheduled run's
    first call; no call refused."""
    import dataclasses

    agent.config = dataclasses.replace(agent.config, context_tokens=40_960)
    # Each page as raw as LinkedIn's (characters; the fixed start here is smaller than on the real server)
    pages = {"feed": 31_600, "notifications": 11_200, "mynetwork": 25_800, "profile": 20_800, "messaging": 28_800}

    async def browse(args, ctx):
        where = args.get("where", "")
        return ToolResult(f"{where}\n" + "- link: site navigation\n" * (pages[where] // 24), kind="page")

    registry.add(Tool("browse", "open a page", params(), browse))
    results.register(registry)
    fe = person(accounts)
    prompt = "Open LinkedIn. Report new connection requests and unread messages. Nothing new: say so."
    n = waiting_topic(fe, title="Daily LinkedIn morning check", prompt=prompt, done_when=background.NEVER)
    seen = first_call_of_the_scheduled_run(llm, chat, fe, n)
    notes = [
        Reply("", [ToolCall("n1", "result_read", json.dumps({"id": "r4"}))]),
        Reply(
            "",
            [
                ToolCall(
                    "n2",
                    "report",
                    json.dumps(
                        {
                            "message": "1 new connection request.",
                            "found": [{"id": "r3", "text": "P.X. asked to connect"}],
                            "done": "no",
                        }
                    ),
                )
            ],
        ),
    ]
    scripted = llm.chat

    async def server(messages_, tools=None, **kw):
        if str(messages_[-1].get("content")) == context.BEFORE_CUT:
            llm.asked_notes.append(messages_)
            return notes.pop(0) if notes else Reply("NONE")
        return await scripted(messages_, tools, **kw)

    llm.chat = server
    for where in pages:
        llm.call("browse", where=where)
    llm.call("result_read", id="r3")  # after the first cut: it reads the request again
    for where in ("feed", "notifications", "mynetwork", "profile"):
        llm.call("browse", where=where)
    report = {
        "message": "1 new connection request: P.X., left pending. 0 unread messages.",
        "found": [{"id": "r3", "text": "P.X. asked to connect"}],
        "done": "no",
    }
    llm.call("report", **report)
    llm.answer("NONE")
    idle(agent)
    await runner.tick()
    await settle(agent, timeout=10)
    assert chat.texts() == [report["message"]] and seen["texts"] == [report["message"]]
    assert not [e for e in chat.events if e.get("kind") == "tool" and e.get("error")]  # no call refused
    cuts = [e for e in chat.events if e.get("kind") == "cut"]
    assert len(cuts) >= 2 and cuts[0]["notes"] == ""
    assert "P.X. asked to connect (r3)" in cuts[1]["notes"]
    wakeup = [r for r in llm.requests if "[This topic woke up on its own" in str(r["messages"][3].get("content"))]
    assert all(r["tools"][-1]["function"]["name"] == "report" for r in wakeup)
    stubs = [m["content"] for m in wakeup[-1]["messages"] if str(m.get("content")).startswith("[result r3,")]
    assert stubs[0].endswith("site navigation") and stubs[-1].endswith("\nP.X. asked to connect")  # cut 1, cut 2
    s = background.schedule_of(fe, n)
    assert s["last_how"] == "notify" and s["checks"] == 1


async def test_a_wakeup_its_report_and_the_follow_up_each_move_the_topics_last(runner, agent, llm, chat, accounts):
    """Something happened in the topic: it moves to today (SPEC §7.4.10)."""
    fe = person(accounts)
    n = waiting_topic(fe, done_when=background.NEVER)
    old = 1000
    moved: list[bool] = []
    chat_ = llm.chat

    def aged() -> None:
        topics.update(fe, n, lambda e: {**e, "last": old}, quiet=True)

    async def server(messages_, tools=None, **kw):
        moved.append(topics.get(fe, n)["last"] > old)
        aged()
        return await chat_(messages_, tools, **kw)

    llm.chat = server
    aged()
    idle(agent)
    llm.call("report", message="Sam wrote: maybe Sunday.", done="no")  # the wakeup: it starts
    llm.answer("Added a note to the calendar.")  # the scheduled run: after the report
    await runner.tick()
    await settle(agent)
    assert len(moved) >= 2 and all(moved)  # each model call: the run started, the report posted
    assert topics.get(fe, n)["last"] > old  # the follow-up
