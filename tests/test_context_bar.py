# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""The context bar, live (SPEC §7.4 "The prompt bar", §6.5 `context`): a value after each model call of a run in a
topic, with the call's cache and speeds from llama.cpp's answer; at most one a second per topic, the latest never
lost; only to that account's devices, and kept for the next `sync`."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx

from sha_local import topics
from sha_local.live import Live, call_numbers
from sha_local.llm import LLM, Reply, ToolCall
from sha_local.tools import each, results
from sha_local.tools.registry import Tool, ToolResult, params

from .conftest import person, say, settle
from .test_channel import Rig

# A chat completion as llama.cpp's server writes it at the pinned build (b12464, d3c3e242c): `usage` from
# tools/server/server-task.cpp `usage_json_oaicompat`, `timings` from server-common.cpp `server_slot_stats::to_json`.
RESPONSE = json.loads((Path(__file__).parent / "fixtures" / "llama_chat_response.json").read_text())


async def chat_with(body: dict) -> Reply:
    def server(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/props":
            return httpx.Response(200, json={"total_slots": 1})
        return httpx.Response(200, json=body)

    llm = LLM("http://llm/v1", "m")
    llm.client = httpx.AsyncClient(transport=httpx.MockTransport(server))
    try:
        return await llm.chat([{"role": "user", "content": "hi"}])
    finally:
        await llm.close()


async def test_the_cache_and_speeds_come_from_llama_cpps_answer():
    reply = await chat_with(RESPONSE)
    assert (reply.prompt_tokens, reply.cached_tokens) == (31_512, 30_976)
    assert call_numbers(reply) == {"cached": 30_976, "new": 536, "read": 875, "write": 32}


async def test_a_server_without_one_of_them_still_gives_what_it_can():
    no_details = {**RESPONSE, "usage": {k: v for k, v in RESPONSE["usage"].items() if k != "prompt_tokens_details"}}
    reply = await chat_with(no_details)
    assert reply.cached_tokens == 30_976  # from timings.cache_n
    no_timings = {k: v for k, v in RESPONSE.items() if k != "timings"}
    reply = await chat_with(no_timings)
    assert call_numbers(reply) == {"cached": 30_976, "new": 536}  # new worked out; no speeds


def step(text: str = "", call: tuple[str, dict] | None = None, tokens: int = 1000, cached: int = 900) -> Reply:
    calls = [ToolCall(f"c{tokens}", call[0], json.dumps(call[1]))] if call else []
    timings = {
        "cache_n": cached,
        "prompt_n": tokens - cached,
        "prompt_ms": 100.0,
        "predicted_n": 20,
        "predicted_ms": 500.0,
    }
    return Reply(text, calls, tokens, cached, timings=timings)


def long_tool(registry) -> None:
    async def page(args, ctx):
        return ToolResult("a long page " * 200)

    registry.add(Tool("page", "a page", params(), page))
    results.register(registry)


async def test_every_model_call_of_a_task_sends_one_value_as_it_goes(agent, llm, chat, registry, accounts):
    long_tool(registry)
    llm.script += [
        step(call=("page", {}), tokens=1000, cached=0),
        step(call=("page", {}), tokens=2000),
        step("Done.", tokens=3000),
    ]
    await say(agent, "read two pages")
    await settle(agent)
    n = topics.all_topics(person(accounts))[-1]["n"]
    assert [b["step"] for b in chat.bars] == [1, 2, 3]  # not only after the last
    first, second, last = chat.bars
    assert all(b["topic"] == n and b["steps"] == 40 and b["window"] == 131_072 for b in chat.bars)
    assert all(b["model"] == "fake-model" and b["cuts"] == 0 for b in chat.bars)
    assert [b["tokens"] for b in chat.bars] == [1000, 2000, 3000]
    assert sum(t for _, t in last["parts"]) == 3000  # by part, adding up to the call's prompt
    assert (first["cached"], first["new"], first["read"], first["write"]) == (0, 1000, 10_000, 40)
    assert (second["cached"], second["new"]) == (900, 1100)
    assert [b["kept"] for b in chat.bars] == [0, 1, 2]  # each page stored whole before it can be cut
    assert "sub" not in last


async def test_a_for_each_shows_its_parents_prompt_and_which_item_runs(agent, llm, chat, registry):
    async def order(args, ctx):
        return ToolResult(f"Order {args['id']}")

    registry.add(Tool("order", "an order", params(), order))
    each.register(registry)
    llm.script += [
        step(call=("for_each", {"items": ["1", "2"], "instruction": "Read it."}), tokens=5000),
        step("1 read", tokens=800, cached=700),
        step("2 read", tokens=820, cached=10),
        step("Both read.", tokens=5200),
    ]
    await say(agent, "read orders 1 and 2")
    await settle(agent)
    parent, one, two, back, last = chat.bars
    assert "sub" not in parent and one["sub"] == {"n": 1, "of": 2} and two["sub"] == {"n": 2, "of": 2}
    for item in (one, two):  # the parent's prompt and step; the item's own call
        assert (item["tokens"], item["parts"], item["step"]) == (5000, parent["parts"], 1)
    assert (one["cached"], two["cached"]) == (700, 10)
    assert "sub" not in back and back["tokens"] == 5000  # the items are done
    assert last["step"] == 2 and last["tokens"] == 5200


async def test_one_value_a_second_per_topic_and_the_latest_always_goes():
    sent: list[dict] = []

    async def send(account, message):
        sent.append(message)

    class Who:
        id = "a"

    live = Live(send, every=0.05)
    for tokens in (1, 2, 3):
        await live.put(Who, {"topic": 1, "tokens": tokens})
    await live.put(Who, {"topic": 2, "tokens": 9})  # another topic: its own second
    assert [(m["topic"], m["tokens"]) for m in sent] == [(1, 1), (2, 9)]
    await asyncio.sleep(0.1)
    assert [(m["topic"], m["tokens"]) for m in sent] == [(1, 1), (2, 9), (1, 3)]  # 2 held back, then dropped for 3
    assert all(m["t"] == "context" for m in sent)
    assert live.of(Who) == [{"topic": 1, "tokens": 3}, {"topic": 2, "tokens": 9}]
    live.forget(Who, 1)
    assert live.of(Who) == [{"topic": 2, "tokens": 9}]
    await live.close()


async def test_only_that_accounts_devices_get_it_and_a_sync_carries_the_latest(tmp_path):
    rig = Rig(tmp_path)
    _, ana = await rig.pair("Ana")
    _, bo = await rig.pair("Bo")
    acct = rig.accounts.find("Ana")
    n = topics.new(acct)
    for device in (ana, bo):
        await device.send({"t": "hello", "name": "Phone"})  # connected
        device.inbox()
    value = {"topic": n, "tokens": 1200, "window": 32_768, "cached": 1000, "new": 200, "step": 3, "steps": 40}
    await rig.channel.context(acct, value)
    assert ana.inbox() == [{"t": "context", **value}]
    assert bo.inbox() == []
    await ana.send({"t": "sync_request", "after": 0})
    sync = next(m for m in ana.inbox() if m["t"] == "sync")
    assert sync["context"] == [value]  # an app that reconnects mid-task shows it at once
    await bo.send({"t": "sync_request", "after": 0})
    assert next(m for m in bo.inbox() if m["t"] == "sync")["context"] == []
    await rig.channel.live.close()
