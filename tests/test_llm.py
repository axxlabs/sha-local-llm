# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""The model server's client (SPEC §3.2, §4): a prompt it refuses as too long is its own error, the window is
what the server says one request may hold, and thinking is turned off without changing how the prompt starts."""

from __future__ import annotations

import json

import httpx
import pytest

from sha_local.llm import LLM, ContextOverflow, ModelUnavailable, Slots, overflow


def test_the_servers_refusal_is_read_as_its_own_error():
    body = {
        "error": {
            "code": 400,
            "message": "request (34655 tokens) exceeds the available context size (32768 tokens), try increasing it",
            "type": "exceed_context_size_error",
            "n_prompt_tokens": 34655,
            "n_ctx": 32768,
        }
    }
    found = overflow(400, json.dumps(body))
    assert isinstance(found, ContextOverflow) and (found.prompt_tokens, found.window) == (34_655, 32_768)
    assert not isinstance(found, ModelUnavailable)
    assert overflow(400, "the request exceeds the available context size") is not None  # an older server's words
    assert overflow(400, json.dumps({"error": {"message": "bad tool schema", "type": "invalid_request_error"}})) is None
    assert overflow(500, json.dumps(body)) is None and overflow(503, "loading") is None


async def test_the_client_raises_it_and_learns_the_window_and_turns_thinking_off_by_budget():
    sent: list[dict] = []

    def server(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/props":
            return httpx.Response(200, json={"total_slots": 4, "default_generation_settings": {"n_ctx": 32_768}})
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "m", "status": {"preset": "ctx-size = 131072"}}]})
        sent.append(json.loads(request.content))
        if len(sent) == 1:
            error = {
                "type": "exceed_context_size_error",
                "message": "too long",
                "n_prompt_tokens": 20_000,
                "n_ctx": 16_384,
            }
            return httpx.Response(400, json={"error": error})
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    llm = LLM("http://llm/v1", "m")
    llm.client = httpx.AsyncClient(transport=httpx.MockTransport(server))
    with pytest.raises(ContextOverflow) as refused:
        await llm.chat([{"role": "user", "content": "hi"}])
    assert refused.value.prompt_tokens == 20_000
    assert await llm.context_tokens(131_072) == 16_384  # one request's window, as the server says: not the preset's
    await llm.chat([{"role": "user", "content": "name it"}], thinking=False)
    # no thinking, by the sampler: the template's own switch would change how the prompt starts
    assert sent[-1]["reasoning_budget_tokens"] == 0 and "chat_template_kwargs" not in sent[-1]
    assert "reasoning_budget_tokens" not in sent[0]

    fresh = LLM("http://llm/v1", "m")
    fresh.client = llm.client
    fresh.slots = None
    await fresh.chat([{"role": "user", "content": "hi"}])
    assert await fresh.context_tokens(131_072) == 32_768  # a slot's own window, from /props
    assert isinstance(fresh.slots, Slots)


async def test_a_tool_call_written_as_text_is_cut_from_the_reply_and_marks_it_a_call():
    def server(request: httpx.Request) -> httpx.Response:
        if request.url.path in ("/props", "/v1/models"):
            return httpx.Response(404)
        content = 'Found two.\n<tool_call>\n{"name": "browser_navigate", "arguments": {"url": "x"}}\n</tool_call>'
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    llm = LLM("http://llm/v1", "m")
    llm.client = httpx.AsyncClient(transport=httpx.MockTransport(server))
    reply = await llm.chat([{"role": "user", "content": "hi"}])
    assert reply.content == "Found two." and reply.unparsed_call and reply.calls and not reply.tool_calls
