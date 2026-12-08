# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""The model server client: OpenAI-compatible /v1/chat/completions on llama.cpp (SPEC §3.2, §3.3)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Protocol

import httpx

log = logging.getLogger("sha.llm")


REPLY_TOKENS = 4096  # a reply's tokens, its thinking included: room every prompt leaves in the window (SPEC §4)
TIMINGS = ("prompt_n", "prompt_ms", "predicted_n", "predicted_ms", "cache_n")


class ModelUnavailable(Exception):
    """The model server doesn't answer (down, restarting)."""


class ModelFailed(ModelUnavailable):
    """The model server answers, but the model couldn't load (its process ended): retrying the request won't help,
    and the next request tries the load again (SPEC §3.3)."""


class ContextOverflow(Exception):
    """The model server refused a prompt longer than its window (llama.cpp's `exceed_context_size_error`, HTTP
    400; it never truncates). Not the model being down: the agent cuts the prompt and asks again (SPEC §4)."""

    def __init__(self, message: str, prompt_tokens: int = 0, window: int = 0) -> None:
        super().__init__(message)
        self.prompt_tokens = prompt_tokens  # what the server counted, 0 if it didn't say
        self.window = window  # the window it has for one request, 0 if it didn't say


OVERFLOW = re.compile(r"exceed(s|ed)? .{0,40}context|context (size|length|window).{0,40}exceed", re.I | re.S)


def overflow(status: int, text: str) -> ContextOverflow | None:
    """The server's answer, if it says the prompt is too long for the window."""
    if status != 400:
        return None
    try:
        error = json.loads(text).get("error") or {}
    except (ValueError, AttributeError):
        error = {}
    if not isinstance(error, dict):
        error = {"message": str(error)}
    message = str(error.get("message") or text)
    if error.get("type") != "exceed_context_size_error" and not OVERFLOW.search(message):
        return None

    def number(key: str) -> int:
        value = error.get(key)
        return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0

    return ContextOverflow(message[:300], number("n_prompt_tokens"), number("n_ctx"))


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: str


@dataclass
class Reply:
    content: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    prompt_tokens: int = 0
    cached_tokens: int = 0
    reasoning: str = ""  # the model's thinking, when the server returns it separately
    ms: int = 0  # how long the call took, waiting for the GPU included
    timings: dict = field(default_factory=dict)  # llama.cpp's: prompt_ms, prompt_n, predicted_ms, predicted_n
    unparsed_call: bool = False  # the content held a tool call the server didn't parse: cut from it (`split_call`)

    @property
    def calls(self) -> bool:
        """The reply calls a tool, parsed or not: it isn't an answer."""
        return bool(self.tool_calls) or self.unparsed_call


# A tool call in the chat template's own markup, left in the content when the server's parser didn't take it
# (seen: asked with tool_choice "none", the model wrote `<tool_call>...` as its notes).
RAW_CALL = re.compile(r"<tool_call>", re.I)


def split_call(content: str) -> tuple[str, bool]:
    """The content up to a tool call written as text, and whether there was one."""
    m = RAW_CALL.search(content)
    return (content[: m.start()].strip(), True) if m else (content, False)


class Slots:
    """Which of the model server's cache slots each person uses (SPEC §3.2.35-38).

    Every request starts with the same system prompt and tools, so the server's own choice (the slot whose cache
    matches best) put everyone in one slot, and each person's request threw out the other's conversation. Here each
    active person keeps a slot of their own, and everything done for them (the title, the summary) is asked at the
    end of their own cached prompt, in their slot. A new person always gets a slot: when all are taken, the person
    whose last message is oldest gives theirs up until they write again."""

    def __init__(self, count: int, last: dict[str, float]) -> None:
        self.count = count
        self.owner: dict[int, str] = {}  # slot → person
        self.last = last  # person → when they last wrote (kept by the client)

    def of(self, who: str) -> int | None:
        if self.count < 2:  # one slot: nothing to choose
            return None
        for slot, owner in self.owner.items():
            if owner == who:
                return slot
        mine = range(self.count)
        free = [s for s in mine if s not in self.owner]
        slot = free[0] if free else min(mine, key=lambda s: self.last.get(self.owner[s], 0.0))
        if slot in self.owner:
            log.info("cache slot %d moves to another person (theirs was the oldest message)", slot)
        self.owner[slot] = who
        self.last.setdefault(who, time.monotonic())
        return slot


class Model(Protocol):
    """What the agent needs from the model server (the real one is `LLM`; tests give a scripted one)."""

    model: str

    async def chat(
        self,
        messages: list[dict],
        tools=None,
        max_tokens: int = REPLY_TOKENS,
        who: str | None = None,
        tool_choice: str = "auto",
        thinking: bool = True,
    ) -> Reply: ...
    def turn(self, who: str) -> contextlib.AbstractAsyncContextManager: ...
    def paused(self, who: str) -> contextlib.AbstractAsyncContextManager: ...
    def wrote(self, who: str) -> None: ...
    def queued(self, who: str) -> bool: ...
    async def context_tokens(self, cap: int) -> int: ...


class LLM:
    """One model call at a time: there is one GPU (SPEC §3.3)."""

    def __init__(self, url: str, model: str, timeout: float = 600, upstream: str = "") -> None:
        # The model servers (SPEC §3.2): Prism ML's llama.cpp, then upstream llama.cpp's, if any.
        self.urls = [url.rstrip("/"), *([upstream.rstrip("/")] if upstream else [])]
        self.where: dict[str, str] = {}  # preset → the server that lists it (`ModelChoice.available`)
        self.model = model  # the household's model (its prompt file, its records)
        self.preset: str | None = None  # the model server's preset of it at the household's context (`ModelChoice`)
        self.client = httpx.AsyncClient(timeout=timeout)
        self.lock = asyncio.Lock()
        # Who's using the model and who's waiting for it: one request at a time on the GPU (SPEC §3.3).
        self.holder: str | None = None
        self.waiting: dict[str, int] = {}
        self.turn_owner: str | None = None  # whose task holds the model now (SPEC §3.3)
        self.slots: Slots | None = None  # read from the server on the first call (SPEC §3.2.35-38)
        self.last_wrote: dict[str, float] = {}  # person → when they last wrote: who keeps a slot
        self.contexts: dict[str, int] = {}  # model → its context size, from its preset (SPEC §3.2)
        self.windows: dict[str, int] = {}  # model → what one request may hold, as the server itself says

    @property
    def served(self) -> str:
        """The preset every request names: the model at the household's context."""
        return self.preset or self.model

    @property
    def url(self) -> str:
        """The model server of the preset every request names: the one that lists it, else the first."""
        return self.where.get(self.served, self.urls[0])

    async def _slots(self) -> Slots:
        """The server's slots, asked once; until it answers (the model still loading), the server chooses."""
        if self.slots is not None:
            return self.slots
        try:
            r = await self.client.get(self.url.removesuffix("/v1") + "/props", params={"model": self.served})
            props = r.json() if r.status_code == 200 else None
            count = int(props.get("total_slots", 0)) if props is not None else None
            # One slot's own window: smaller than the preset's when the server splits its context between slots
            # (seen 2026-12-02: 34,655 tokens refused by a 32,768 slot of a 131,072 context)
            n_ctx = ((props or {}).get("default_generation_settings") or {}).get("n_ctx")
            if isinstance(n_ctx, int) and not isinstance(n_ctx, bool) and n_ctx > 0:
                self.windows[self.served] = n_ctx
        except (httpx.HTTPError, ValueError, AttributeError):
            count = None
        if count is None:
            return Slots(0, self.last_wrote)  # ask again next time
        self.slots = Slots(count, self.last_wrote)
        log.info("model server: %d cache slots", count)
        return self.slots

    def wrote(self, who: str) -> None:
        """The person sent a message: their slot is the newest one to keep."""
        self.last_wrote[who] = time.monotonic()

    async def context_tokens(self, cap: int) -> int:
        """How many tokens the current model's context holds, at most `cap`: each preset of models.ini sets its own
        (a model that only fits on the card with a shorter one). Read from the server's preset list, which names
        every preset loaded or not; until it answers, `cap`. Never more than what the server says one request may
        hold (its slot's window from `/props`, or the size it gave when it refused a prompt)."""
        if self.served not in self.contexts:
            try:
                r = await self.client.get(f"{self.url}/models", timeout=10)
                for m in r.json().get("data", []):
                    if isinstance(m, dict) and m.get("id") == self.served:
                        found = re.search(r"^ctx-size = (\d+)$", (m.get("status") or {}).get("preset", ""), re.M)
                        if found:
                            self.contexts[self.served] = int(found.group(1))
            except (httpx.HTTPError, ValueError, AttributeError):
                pass
        return min(cap, self.contexts.get(self.served, cap), self.windows.get(self.served, cap))

    def forget_slots(self) -> None:
        """Another model is loaded: its slots start empty, and may be a different number."""
        self.slots = None
        self.windows.clear()

    async def _acquire(self, who: str) -> None:
        if who:
            self.waiting[who] = self.waiting.get(who, 0) + 1
        try:
            await self.lock.acquire()
        finally:
            if who:
                self.waiting[who] -= 1
                if not self.waiting[who]:
                    del self.waiting[who]
        self.holder = who

    def _release(self) -> None:
        self.holder = None
        self.lock.release()

    @contextlib.asynccontextmanager
    async def turn(self, who: str):
        """The model is this person's for their whole task, not one step at a time (SPEC §3.3): with the hybrid
        model only the last-used slot keeps its cache, so tasks taking turns step by step re-read their whole
        prompt at every step (seen: 0 cached, 7-25 s per step, with two people at once). Another person's task
        waits until this one ends, or until it waits for a card (`paused`)."""
        await self._acquire(who)
        self.turn_owner = who
        try:
            yield
        finally:
            if self.turn_owner == who:  # not while paused and cancelled before getting it back
                self.turn_owner = None
                self._release()

    @contextlib.asynccontextmanager
    async def paused(self, who: str):
        """While the task waits for the person (a card), the model is free for others; then it's theirs again."""
        if self.turn_owner != who:
            yield
            return
        self.turn_owner = None
        self._release()
        yield  # stopped meanwhile (CancelledError): it never takes the model back, so it waits for no one
        await self._acquire(who)
        self.turn_owner = who

    def queued(self, who: str) -> bool:
        """`who` is waiting for the model while someone else's request runs: their turn hasn't come yet."""
        return self.waiting.get(who, 0) > 0 and self.holder is not None and self.holder != who

    async def chat(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        max_tokens: int = REPLY_TOKENS,
        who: str | None = None,
        tool_choice: str = "auto",
        thinking: bool = True,
    ) -> Reply:
        body = {"model": self.served, "messages": messages, "max_tokens": max_tokens}
        if tools:
            body["tools"] = tools
            body["tool_choice"] = tool_choice
        if not thinking:
            # No thinking, by the sampler: a budget of 0 closes the thinking block at once, and the prompt is
            # rendered as for any other call, so the cached prompt still matches (SPEC §3.2.35-38). The
            # template's own switch (`enable_thinking`) rewrites the start of the system prompt in some templates
            # (Qwen3.8's reasoning-effort line): seen, every title call read its whole prompt again (0% cached).
            body["reasoning_budget_tokens"] = 0
        slots = await self._slots()
        slot = slots.of(who) if who else None
        if slot is not None:
            body["id_slot"] = slot
        mine = bool(who) and self.turn_owner == who  # their task holds the model: no waiting between its steps
        if not mine:
            await self._acquire(who or "")
        try:
            start = time.monotonic()
            data = await self._post(body)
            ms = int((time.monotonic() - start) * 1000)
        finally:
            if not mine:
                self._release()
        msg = data["choices"][0]["message"]
        calls = [
            ToolCall(c.get("id") or f"call{i}", c["function"]["name"], c["function"].get("arguments") or "{}")
            for i, c in enumerate(msg.get("tool_calls") or [])
        ]
        usage = data.get("usage", {})
        timings = {k: v for k, v in (data.get("timings") or {}).items() if k in TIMINGS and isinstance(v, (int, float))}
        # The prompt tokens found in the slot's cache: llama.cpp gives them in `usage.prompt_tokens_details` and in
        # `timings.cache_n` (tools/server: server-task.cpp, server-common.cpp)
        cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens")
        content, unparsed = split_call((msg.get("content") or "").strip())
        if unparsed:
            log.warning("a tool call written as text, not parsed: cut from the reply")
        return Reply(
            content,
            calls,
            usage.get("prompt_tokens", 0),
            cached if isinstance(cached, int) else int(timings.get("cache_n", 0)),
            (msg.get("reasoning_content") or "").strip(),
            ms,
            timings,
            unparsed,
        )

    async def _failed(self) -> bool:
        """The model server says the model's last load failed."""
        try:
            r = await self.client.get(f"{self.url}/models", timeout=10)
            for m in r.json().get("data", []):
                if isinstance(m, dict) and m.get("id") == self.served:
                    return bool((m.get("status") or {}).get("failed"))
        except (httpx.HTTPError, ValueError, AttributeError):
            pass
        return False

    async def _post(self, body: dict) -> dict:
        for attempt in range(6):
            try:
                r = await self.client.post(f"{self.url}/chat/completions", json=body)
            except httpx.TransportError as e:
                if await self._failed():
                    raise ModelFailed(str(e)) from e
                if attempt == 5 or isinstance(e, httpx.ReadTimeout):  # no answer in time: asking again won't help
                    raise ModelUnavailable(str(e)) from e
                await asyncio.sleep(5)  # the model may still be loading
                continue
            if r.status_code == 500 and "failed to load" in r.text:
                raise ModelFailed(r.text[:300])
            if r.status_code == 503 and attempt < 5:
                await asyncio.sleep(5)
                continue
            if too_long := overflow(r.status_code, r.text):
                if too_long.window:
                    self.windows[self.served] = too_long.window
                raise too_long
            if r.status_code >= 400:
                raise ModelUnavailable(f"HTTP {r.status_code}: {r.text[:300]}")
            return r.json()
        raise ModelUnavailable("no answer")

    async def close(self) -> None:
        await self.client.aclose()
