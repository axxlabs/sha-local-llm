# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""The context bar, live: after each model call of a run in a topic,
what its prompt held and how the call went, to that account's connected devices.

The computer owns the current value: each topic's latest is kept here, per account, and goes with every `sync`, so
an app that reconnects mid-task shows it at once. Each message to a device is a saved step of its encryption, so one
topic sends at most one a second; a value held back is sent when the second is up, as the latest then."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable, Iterator

from .accounts import epoch, parsed
from .remote import list_price_cost

EVERY = 1.0  # seconds between two `context` messages for one topic
HISTORY = 100


def call_numbers(reply) -> dict:
    """One model call's numbers, from llama.cpp's answer: prompt tokens found in its cache (`usage.
    prompt_tokens_details.cached_tokens`, else `timings.cache_n`), those it read anew (`timings.prompt_n`), and its
    reading and writing speeds in tokens a second (from `prompt_n`/`prompt_ms`, `predicted_n`/`predicted_ms`). A
    number the server didn't give is left out, or worked out from the others."""
    t = reply.timings or {}
    cached = reply.cached_tokens or t.get("cache_n") or 0
    new = t.get("prompt_n")
    if new is None:
        new = max(reply.prompt_tokens - cached, 0)
    out = {"cached": int(cached), "new": int(new)}
    if t.get("prompt_n", 0) > 0 and t.get("prompt_ms", 0) > 0:
        out["read"] = round(1000 * t["prompt_n"] / t["prompt_ms"])
    if t.get("predicted_n", 0) > 0 and t.get("predicted_ms", 0) > 0:
        out["write"] = round(1000 * t["predicted_n"] / t["predicted_ms"])
    return out


def step_point(prompt_tokens: int, window: int, numbers: dict, model: str, first: bool, who: str, start: bool) -> list:
    """A step of a topic's list. `first`: of a request or a scheduled run; `start`: its run's first of this maker."""
    fill = min(100, round(100 * prompt_tokens / window)) if window > 0 else 0
    read = numbers["cached"] + numbers["new"]
    return [fill, round(100 * numbers["cached"] / read) if read > 0 else None, model, first, who, start]


def recorded_usage(record: dict) -> dict:
    if isinstance(record.get("usage"), dict):
        return record["usage"]
    prompt, cached = int(record.get("prompt_tokens") or 0), int(record.get("cached_tokens") or 0)
    out = (record.get("timings") or {}).get("predicted_n")
    return {"in": max(prompt - cached, 0), "cached": cached, **({"out": int(out)} if out is not None else {})}


USED = ("model", "reader", "title")
COST_DIGITS = 6


class Spent:
    def __init__(self, kept: dict | None = None) -> None:
        """`kept`: a checkpoint (`checkpoint`) to go on from."""
        kept = kept or {}
        self.models: dict[str, dict] = {m: dict(v) for m, v in (kept.get("models") or {}).items()}
        self.currency: dict[str, str] = dict(kept.get("currency") or {})
        self.at: list[int] = list(kept.get("at") or [0, 0])  # the place in the transcript its records end

    def checkpoint(self, at: list[int] | None = None) -> dict:
        return {"models": self.models, "currency": self.currency, "at": list(at or self.at)}

    def add(self, model: str, usage: dict) -> None:
        sums = self.models.setdefault(model, {"in": 0, "cached": 0, "out": 0, "cost": 0.0})
        for k, v in sums.items():
            sums[k] = v + usage[k] if v is not None and isinstance(usage.get(k), (int, float)) else None
        if isinstance(usage.get("currency"), str):
            self.currency[model] = usage["currency"]

    def rows(self) -> list[dict]:
        return [self.row(m, {k: v for k, v in sums.items() if v is not None}) for m, sums in self.models.items()]

    def row(self, model: str, sums: dict) -> dict:
        counts = {k: v for k, v in sums.items() if k != "cost"}
        kept = "cost" in sums and model in self.currency
        cost = {"cost": sums["cost"], "currency": self.currency[model]} if kept else list_price_cost(model, counts)
        return {"model": model, **counts, **cost, **({"cost": round(cost["cost"], COST_DIGITS)} if cost else {})}


def counted(spent: Spent, records) -> Spent:
    """`spent` with the model calls of these transcript records added."""
    for e in records:
        if e.get("kind") in USED:
            spent.add(str(e.get("model") or ""), recorded_usage(e))
    return spent


def priced_calls(accounts) -> Iterator[tuple[float, float]]:
    """(time, cost) of each priced model call in every transcript of the household."""
    for account in accounts.all():
        for path in account.transcript_files():
            for e in parsed(account.vault.stream(path)):
                if e.get("kind") not in USED or (at := epoch(e.get("ts"))) is None:
                    continue
                usage = recorded_usage(e)
                cost = usage.get("cost")
                if not isinstance(cost, int | float):
                    cost = list_price_cost(str(e.get("model") or ""), usage).get("cost")
                if cost:
                    yield at, cost


class Live:
    """Each topic's latest `context` value, per account, and its sending, held back to once every `every` seconds
    per topic. `send(account, message)` goes to that account's connected devices only."""

    def __init__(self, send: Callable[[object, dict], Awaitable[None]], every: float = EVERY) -> None:
        self.send = send
        self.every = every
        self.latest: dict[tuple[str, int], dict] = {}  # (account id, topic) → its latest value
        self._sent_at: dict[tuple[str, int], float] = {}
        self._held: dict[tuple[str, int], asyncio.Task] = {}

    async def put(self, account, value: dict) -> None:
        """A new value for `value["topic"]`: sent now, or when its second is up."""
        key = (account.id, int(value["topic"]))
        self.latest[key] = value
        if key in self._held:  # it goes when its second is up, as the latest then
            return
        wait = self._sent_at.get(key, float("-inf")) + self.every - time.monotonic()
        if wait > 0:
            self._held[key] = asyncio.create_task(self._later(account, key, wait))
            return
        await self._send(account, key)

    async def _later(self, account, key: tuple[str, int], wait: float) -> None:
        try:
            await asyncio.sleep(wait)
        finally:
            self._held.pop(key, None)
        await self._send(account, key)

    async def _send(self, account, key: tuple[str, int]) -> None:
        value = self.latest.get(key)
        if value is None:  # forgotten meanwhile
            return
        self._sent_at[key] = time.monotonic()
        await self.send(account, {"t": "context", **value})

    def of(self, account, topics: set[int] | None = None) -> list[dict]:
        """The account's latest values, one per topic (`topics`: only those)."""
        return [v for (a, n), v in self.latest.items() if a == account.id and (topics is None or n in topics)]

    def forget(self, account, topic: int | None = None) -> None:
        """A topic deleted, or every topic (Clear history): its value goes."""
        for key in [k for k in self.latest if k[0] == account.id and (topic is None or k[1] == topic)]:
            self.latest.pop(key, None)
            self._sent_at.pop(key, None)
            if task := self._held.pop(key, None):
                task.cancel()

    async def close(self) -> None:
        for task in list(self._held.values()):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
