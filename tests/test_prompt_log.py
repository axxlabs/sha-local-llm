# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""A run's prompt is a log (SPEC §4): it only grows at its end, one budget covers all of it, cuts are rare, deep
and kept, a prompt the server refuses is cut and sent again, and the side calls (title, notes) start with the
same text as the run's own requests."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import jinja2
import pytest

from sha_local import context, messages, topics
from sha_local.agent import after_task
from sha_local.llm import ContextOverflow, Reply, ToolCall
from sha_local.tools import results
from sha_local.tools.registry import Tool, ToolResult, params

from .conftest import person, say, settle

WINDOW = 40_000  # tokens: what a prompt may hold is 35,904 (less the reply); cut past 32,313, to 17,952
TEMPLATES = sorted((Path(__file__).parent / "fixtures" / "templates").glob("*.jinja"))
GENERATION = "<|im_start|>assistant\n<think>\n"  # what every rendered request ends with


def paged(agent, registry) -> None:
    """A window of WINDOW tokens and a `page` tool whose result is page number `n`, `tokens` long."""

    async def page(args, ctx):
        n, size = args["n"], args["tokens"]
        return ToolResult(f"page {n} " + "x" * int(size * context.CHARS_PER_TOKEN), kind="page")

    registry.add(Tool("page", "a page", params(), page))
    results.register(registry)
    agent.config = dataclasses.replace(agent.config, context_tokens=WINDOW)


def page_state(msgs) -> dict:
    """Each page in a request: "whole", or the handle its stub gives."""
    out = {}
    for m in msgs:
        text = str(m.get("content"))
        if m["role"] != "tool":
            continue
        if text.startswith("page "):
            out[int(text.split()[1])] = "whole"
        elif text.startswith("[result r"):
            out[int(text.split("\n")[1].split()[1])] = text.split()[1].rstrip(",")
    return out


def render(template: Path, messages: list[dict], tools: list[dict], **kwargs) -> str:
    """A request as the model server gives it to the model: the model's own chat template, rendered as llama.cpp
    does (tool-call arguments as objects, thinking kept in earlier messages: its default)."""
    env = jinja2.Environment()

    def raise_exception(message):
        raise RuntimeError(message)

    env.globals["raise_exception"] = raise_exception
    msgs = []
    for m in messages:
        m = dict(m)
        if m.get("tool_calls"):
            m["tool_calls"] = [
                {**c, "function": {**c["function"], "arguments": json.loads(c["function"]["arguments"] or "{}")}}
                for c in m["tool_calls"]
            ]
        msgs.append(m)
    return env.from_string(template.read_text()).render(
        messages=msgs, tools=tools, add_generation_prompt=True, preserve_thinking=True, **kwargs
    )


async def test_between_cuts_every_request_starts_with_the_one_before(agent, llm, registry):
    """What the model server's cache needs: a request is the one before plus new messages at its end. A cut is
    the only thing that changes what's already there: once, deep, after the model was asked what to keep."""
    paged(agent, registry)
    for n in range(1, 8):
        llm.call("page", n=n, tokens=6_000)
    llm.answer("Done.")
    llm.notes_reply = "page 1 to 4: nothing odd"
    await say(agent, "gather the items")
    await settle(agent)
    sent = [r["messages"] for r in llm.requests]
    assert len(sent) == 8
    states = [page_state(m) for m in sent]
    assert states[4] == {1: "whole", 2: "whole", 3: "whole", 4: "whole"}
    # the fifth page takes the prompt past its budget: everything before the model's latest step is cut, once
    assert states[5] == {1: "r1", 2: "r2", 3: "r3", 4: "r4", 5: "whole"}
    assert states[7] == {1: "r1", 2: "r2", 3: "r3", 4: "r4", 5: "whole", 6: "whole", 7: "whole"}
    for a, b in ((0, 1), (1, 2), (2, 3), (3, 4), (5, 6), (6, 7)):  # append-only on both sides of the cut
        assert sent[b][: len(sent[a])] == sent[a]
    assert sent[5][:5] == sent[4][:5] and sent[5][5] != sent[4][5]  # the cut changed the middle, that once
    # the question, at the end of the prompt as it was (cached); its answer stays as notes, after the cut
    [asked] = llm.asked_notes
    assert asked[-1] == {"role": "user", "content": context.BEFORE_CUT} and asked[:-1][: len(sent[4])] == sent[4]
    assert sent[5][-1] == {
        "role": "user",
        "content": "[sha's notes from the results cut above:\npage 1 to 4: nothing odd]",
    }
    assert context.estimate(sent[5]) < WINDOW * context.CUT_TO  # deep: the next cut is far


async def test_no_notes_no_message_and_the_latest_results_are_never_cut_unread(agent, llm, registry):
    """Results the model hasn't read yet (its latest step's) stay whole, however many came at once."""
    paged(agent, registry)
    llm.call("page", n=1, tokens=9_000)
    llm.script.append(Reply("", [ToolCall(f"b{n}", "page", json.dumps({"n": n, "tokens": 7_000})) for n in (2, 3, 4)]))
    llm.answer("Done.")
    await say(agent, "gather the items")
    await settle(agent)
    last = llm.requests[-1]["messages"]
    assert page_state(last) == {1: "r1", 2: "whole", 3: "whole", 4: "whole"}
    assert len(llm.asked_notes) == 1 and "sha's notes" not in str(last)  # it answered NONE: nothing added


async def test_the_budget_is_counted_from_the_servers_own_prompt_tokens(agent, llm, registry):
    """One budget for the whole prompt, from what the server counted (SPEC §4): pages that tokenise heavier than
    the estimate still cut in time. Seen: 34,655 tokens sent to a 32,768 window, said as "model down"."""
    paged(agent, registry)
    heavy = [  # the server counts twice what the estimate says
        Reply("", [ToolCall(f"c{n}", "page", json.dumps({"n": n, "tokens": 5_000}))], prompt_tokens=tokens)
        for n, tokens in ((1, 4_000), (2, 14_000), (3, 24_000))
    ]
    llm.script.extend([*heavy, Reply("Done.")])
    await say(agent, "gather the items")
    await settle(agent)
    sent = [r["messages"] for r in llm.requests]
    assert context.estimate(sent[3]) < 17_000  # by the estimate alone, far from the budget
    assert page_state(sent[3]) == {1: "r1", 2: "r2", 3: "whole"}  # by the server's count: 24k and a page, past it

    prompt = context.Prompt(lambda first: list(first), [{"role": "user", "content": "x" * 3_200}], 40_000)
    assert prompt.tokens() == 1_000 and prompt.ceiling == 40_000 - 4_096
    prompt.counted(2_000, 1)  # the server counted twice the estimate
    prompt.add({"role": "tool", "content": "y" * 3_200})
    assert prompt.scale == 2.0 and prompt.tokens() == 2_000 + 2_000  # its count, and the new part scaled by it


async def test_a_refused_prompt_is_cut_and_sent_again_never_model_down(agent, llm, registry, chat):
    """The server refuses a prompt past its window (it never truncates): the agent corrects its counts, admits the
    latest step again by them (a cut, notes first) and sends once more."""
    paged(agent, registry)
    agent.config = dataclasses.replace(agent.config, context_tokens=120_000)  # the window it thinks it has
    for n in (1, 2, 3):
        llm.call("page", n=n, tokens=6_000)
    llm.script.append(ContextOverflow("request (34655 tokens) exceeds the available context size", 34_655, 32_768))
    llm.answer("Done.")
    await say(agent, "gather the items")
    await settle(agent)
    assert chat.texts()[-1] == "Done."
    refused, again = llm.requests[-2]["messages"], llm.requests[-1]["messages"]
    assert page_state(refused) == {1: "whole", 2: "whole", 3: "whole"}
    assert page_state(again) == {1: "r1", 2: "r2", 3: "whole"}
    assert len(llm.asked_notes) == 1 and len(llm.requests) == 5  # one resend


async def test_a_prompt_refused_twice_says_so(agent, llm, chat, accounts):
    for _ in range(2):  # sent once more after the first refusal, never a third time
        llm.script.append(ContextOverflow("request (9000 tokens) exceeds the available context size", 9_000, 8_000))
    await say(agent, "hello")
    await settle(agent)
    assert chat.texts()[-1] == messages.TOO_LONG != messages.MODEL_DOWN
    assert person(accounts).read_transcript()[-1]["ended"] == "too_long"


@pytest.mark.parametrize("template", TEMPLATES, ids=lambda p: p.stem)
async def test_side_calls_start_with_the_runs_own_prompt_as_the_model_reads_it(template, agent, llm, registry):
    """The title and the notes are asked at the end of the run's last request, with thinking off: rendered with
    each shipped model's template, the request starts with every character of the run's own (SPEC §3.2). Seen:
    with the template's own switch (`enable_thinking`), Qwen3.8's system prompt lost its first line, and every
    title call read its whole prompt again."""
    paged(agent, registry)
    for n in (1, 2, 3, 4, 5, 6):
        llm.call("page", n=n, tokens=6_000)
    llm.answer("Here they are.")
    await say(agent, "gather the items")
    await settle(agent)
    tools = llm.requests[-1]["tools"]
    rendered = [render(template, r["messages"], tools) for r in llm.requests]
    assert all(text.endswith(GENERATION) for text in rendered)
    read = [text[: -len(GENERATION)] for text in rendered]  # the model's own reply follows: not part of the next
    cut = next(i for i, r in enumerate(llm.requests) if "[result r1," in str(r["messages"]))
    for i in range(1, len(read)):
        if i != cut:
            assert rendered[i].startswith(read[i - 1]), f"request {i} doesn't start with request {i - 1}"
    title = render(template, llm.titles[-1], tools)
    assert title.startswith(read[-1])
    notes = render(template, llm.asked_notes[-1], tools)
    assert notes.startswith(read[cut - 1])
    # what the template's switch would do: on Qwen3.8 the prompt changes at its first line
    off = render(template, llm.titles[-1], tools, enable_thinking=False)
    assert off.startswith(read[-1]) == ("3.8" not in template.stem)


def test_the_title_question_is_the_runs_request_and_two_messages():
    prompt = [{"role": "system", "content": "s"}, {"role": "user", "content": "hi"}]
    asked = after_task(prompt, "Hello.", "TITLE?")
    assert asked[:2] == prompt and [m["role"] for m in asked[2:]] == ["assistant", "user"]


async def test_a_long_topic_is_cut_once_deep_and_stays_cut_until_it_outgrows_its_budget(agent, llm, chat, accounts):
    """The topic's turns (SPEC §4.1.29-34): past their budget the oldest go until half of it is left, and
    where the shown ones start is kept on the topic, so the next requests each start with the one before. Cut by
    one exchange at every request, the prompt changed near its start each time and the topic was read again."""
    fe = person(accounts)
    n = topics.new(fe)
    turns = []
    for i in range(12):
        turns += [
            {"role": "user", "content": f"ask {i} " + "x" * 6_000, "topic": n, "t": 1000.0 + i},
            {"role": "assistant", "content": f"answer {i}", "topic": n, "t": 1000.0 + i},
        ]
    fe.save_context({"turns": turns, "topics": []})  # ~22,600 tokens of turns: past the 20,000
    for i in range(3):
        llm.answer(f"reply {i}")
        await agent.inbound(fe, f"next {i}", topic=n)
        await settle(agent)
    first, second, third = (r["messages"] for r in llm.requests)
    assert "ask 0 " in str(first) and "ask 11 " in str(first) and "ask 5 " not in str(first)  # first exchange, newest
    assert context.cost([t for t in fe.load_context()["turns"] if "ask" in t["content"] or "answer" in t["content"]])
    assert context.estimate(first[3:-1]) <= context.TURNS_BUDGET * context.TURNS_KEEP  # deep: half the budget
    shown = topics.get(fe, n)["shown_from"]
    assert second[: len(first) - 1] == first[:-1] and third[: len(second) - 1] == second[:-1]  # only grows
    assert topics.get(fe, n)["shown_from"] == shown
    assert sum(text == messages.CUT_NOTE for kind, text in chat.order if kind == "note") == 1  # told once


def test_the_turns_budget_fits_the_window():
    assert context.turns_budget(131_072) == 20_000 and context.turns_budget(0) == 20_000
    assert context.turns_budget(32_768) == 8_192  # a quarter of a small window: head, turns and reply fit it
    for window in (32_768, 65_536, 131_072):
        head = 11_000  # the system prompt, the tools, the <context> block: about what they take
        assert head + context.turns_budget(window) + 4_096 < window * context.CUT_AT


async def test_when_results_arent_enough_a_cut_hides_older_turns_too(agent, llm, registry, accounts, chat):
    """One budget for every layer: a long topic and a long task together still fit."""
    paged(agent, registry)
    fe = person(accounts)
    n = topics.new(fe)
    turns = []
    for i in range(6):
        turns += [
            {"role": "user", "content": f"ask {i} " + "x" * 4_500, "topic": n, "t": 1000.0 + i},
            {"role": "assistant", "content": f"answer {i}", "topic": n, "t": 1000.0 + i},
        ]
    fe.save_context({"turns": turns, "topics": []})  # ~8,500 tokens of turns: within a 40k window's 10,000
    # a long head (the real system prompt and tools take about 11,000): stubs alone don't reach half the budget
    registry.add(Tool("manual", "m" * 30_000, params(), lambda args, ctx: ToolResult("ok")))
    llm.call("page", n=1, tokens=8_000)
    llm.call("page", n=2, tokens=8_000)
    llm.call("page", n=3, tokens=8_000)
    llm.answer("Done.")
    await agent.inbound(fe, "gather", topic=n)
    await settle(agent)
    last = llm.requests[-1]["messages"]
    assert page_state(last) == {1: "r1", 2: "r2", 3: "whole"}
    assert "ask 0 " in str(last) and "ask 1 " not in str(last) and "ask 5 " in str(last)  # older turns hidden too
    assert "earlier messages of this topic aren't shown here" in str(last)
    assert topics.get(fe, n)["shown_from"] > 1000.0  # kept on the topic: the next request shows the same
    assert context.estimate(last) < WINDOW * context.CUT_AT


def test_a_cut_takes_older_results_with_their_screenshots_never_the_latest():
    image = [{"type": "text", "text": "[Image returned by shot]"}, {"type": "image_url", "image_url": {"url": "data:"}}]
    task = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": "", "tool_calls": []},
        {"role": "tool", "content": "old page " + "x" * 9_000, "_handle": "r1"},
        {"role": "user", "content": image, "_kind": "image"},
        {"role": "tool", "content": "ok"},  # short: never stored, never cut
        {"role": "assistant", "content": "", "tool_calls": []},
        {"role": "tool", "content": "new page " + "y" * 9_000, "_handle": "r2"},
        {"role": "user", "content": image, "_kind": "image"},
    ]
    prompt = context.Prompt(lambda first: list(first), task, 8_000)
    assert prompt.can_cut() and len(context.cuttable(task)) == 1
    assert context.cut(prompt) == {"results": ["r1"], "turns": False}
    assert task[2]["content"].startswith("[result r1, 2,816 tokens, cut. result_read r1 reads it again.]\nold page xx")
    assert task[3] == {"role": "user", "content": context.SHOT_CUT, "_kind": "image", "_cut": True}
    assert task[4]["content"] == "ok" and task[6]["content"].startswith("new page") and task[7]["content"] == image
    assert prompt.cuts == 1 and context.cut(prompt) == {} and prompt.cuts == 1  # nothing more: the latest stays
    assert all(set(m) <= {"role", "content", "tool_calls"} for m in prompt.messages())  # the harness's keys stay home


def test_a_step_enters_whole_while_it_fits_then_as_stubs_with_its_size():
    """The one door (SPEC §4.2): after it, the prompt is at or below 90% of its budget; every result is stored."""
    for window in (32_768, 40_960, 65_536):
        prompt = context.Prompt(lambda first: list(first), [{"role": "user", "content": "go " * 8_000}], window)
        prompt.add({"role": "assistant", "content": "", "tool_calls": []})
        step = [
            {"role": "tool", "content": f"result {n} " + "z" * 10_600, "_handle": f"r{n}", "_kind": "page"}
            for n in range(1, 21)  # more than the largest window holds
        ]
        step.insert(1, {"role": "tool", "content": "short"})
        hidden = context.admit(prompt, step)
        assert prompt.tokens() <= prompt.ceiling * context.CUT_AT
        shown = [m for m in prompt.task[2:] if not m.get("_cut")]
        assert shown[0]["content"].startswith("result 1 ") and shown[1]["content"] == "short"
        assert hidden and hidden == [m["_handle"] for m in prompt.task[2:] if m.get("_cut")]
        first = next(m for m in prompt.task if m.get("_cut"))
        assert (
            first["content"]
            == f"[result {first['_handle']}, 3,315 tokens, not shown. result_read {first['_handle']} reads it.]"
        )
        # the notes request before a cut: the prompt, the step as stubs, the question, and the reply fit the window
        stubs = [context.strip(context.unseen(prompt, m)) for m in step]
        asked = [
            *prompt.messages()[: len(prompt.task) - len(step)],
            *stubs,
            {"role": "user", "content": context.BEFORE_CUT},
        ]
        assert context.estimate(asked) + context.NOTES_TOKENS < window
    read = context.Prompt(lambda first: list(first), [{"role": "user", "content": "go " * 8_000}], 32_768)
    read.add({"role": "assistant", "content": "", "tool_calls": []})
    context.admit(read, [{"role": "tool", "content": "q" * 90_000, "_handle": "r3"}], read=True)
    assert read.task[-1]["content"].startswith("[result r3, 28,125 tokens, not shown. Room: ")
    assert read.task[-1]["content"].endswith(" tokens. result_read r3 with find.]")


def test_details_carry_cuts_and_items_records(accounts):
    from sha_local.accounts import TASK
    from sha_local.e2e.channel import trace

    fe = person(accounts)
    token = TASK.set("t1")
    try:
        fe.transcript({"kind": "item", "item": {"t": "msg", "seq": 5, "text": "done"}})
        fe.transcript({"kind": "model", "text": "", "sub": {"n": 1, "of": 2, "item": "order 11"}})
        fe.transcript({"kind": "cut", "results": ["r1"], "turns": False, "notes": "kept", "before": 9, "after": 4})
    finally:
        TASK.reset(token)
    events = trace(fe.read_transcript(), 5)
    assert [e["kind"] for e in events] == ["item", "model", "cut"]
    assert events[1]["sub"] == {"n": 1, "of": 2, "item": "order 11"} and events[2]["notes"] == "kept"
