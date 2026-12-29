# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import httpx

from .context import CHARS_PER_TOKEN, estimate
from .llm import LLM, REPLY_TOKENS, ContextOverflow, ModelUnavailable, Reply, overflow, reply_of
from .messages import remote_failed
from .pool import Claim
from .spend import SPEND_FILE, Spend
from .tools import scopes
from .vault import Vault

log = logging.getLogger("sha.remote")

LOCAL = "local"
KEYS_FILE = Path("keys") / "providers.json"
KEY_CHARS = 200
K = 1024
CONTEXT_K = 256
PROMPT_LIMIT = 900_000
MODEL_ID = re.compile(r"[A-Za-z0-9._:-]{1,64}")


@dataclass(frozen=True)
class Known:
    name: str
    window: int
    images: bool
    thinking_off: bool
    effort: str = ""


@dataclass(frozen=True)
class Provider:
    name: str
    url: str
    models: dict[str, Known]


@dataclass(frozen=True)
class Price:
    currency: str
    new_input: float
    cached_input: float
    output: float
    read_on: str

    def of(self, usage: dict) -> dict:
        counts = {k: usage[k] for k in RATED if isinstance(usage.get(k), int)}
        if not counts:
            return {}
        rates = dict(zip(RATED, (self.new_input, self.cached_input, self.output), strict=True))
        return {"cost": sum(n * rates[k] for k, n in counts.items()) / PRICED_TOKENS, "currency": self.currency}


PRICED_TOKENS = 1_000_000
RATED = ("in", "cached", "out")
TOP_EFFORT, LOWER_EFFORT = "max", "high"
PRIVATEMODE = "privatemode"
PROVIDERS = {
    PRIVATEMODE: Provider(
        "Privatemode",
        "http://sha-privatemode:8080/v1",
        {"glm-5.3-flash": Known("GLM-5.3-Flash", 1_048_576, True, True, LOWER_EFFORT)},
    ),
}
REMOTE_MODEL = f"{PRIVATEMODE}/glm-5.3-flash"
PRICES = {REMOTE_MODEL: Price("EUR", 0.20, 0.05, 0.65, "2026-12-28")}


def price_of(model: str) -> Price | None:
    return next((p for name, p in PRICES.items() if name.partition("/")[2] == model), None)


def list_price_cost(model: str, usage: dict) -> dict:
    price = price_of(model)
    return price.of(usage) if price else {}


AGENT_MODELS = {scopes.TOPIC: REMOTE_MODEL, scopes.WEB: REMOTE_MODEL, scopes.READER: LOCAL}
UNVERIFIED = "getting latest secret"
OVERLOADED = (429, 503, 529)
LIMIT_WAIT = "limit"
OVERLOAD_WAIT = (2, 60)
OVERLOAD_PATIENCE = 600
MINUTE = 60.0
LIMITS = {"requests": 100, "cached prompt tokens": 500_000}
LIMIT_SAID = re.compile(r"rate limit of ([\d,]+) (requests|cached prompt tokens) per minute")
LIMIT_SHARE = 0.95
BURST = 20
WEB_EFFORT = "low"
THINKING_FIELD = {"reasoning_content": "reasoning"}


class RemoteFailed(ModelUnavailable):
    def __init__(self, why: str) -> None:
        super().__init__(why)
        self.why = why


class CapReached(RemoteFailed):
    pass


def listed_model(entry: dict, known: Known | None) -> Known:
    tasks = entry.get("tasks") or []
    controls = entry.get("capabilities") or {}
    effort = controls.get("effort") or {}
    levels = effort if isinstance(effort, dict) else {}

    def takes(level: str) -> bool:
        return isinstance(levels.get(level), dict) and levels[level].get("supported") is True

    lower = LOWER_EFFORT if controls.get("default_reasoning_effort") == TOP_EFFORT and takes(LOWER_EFFORT) else ""
    return Known(
        known.name if known else str(entry["id"]),
        known.window if known else 0,
        "vision" in tasks or bool(known and known.images),
        takes("none") if isinstance(levels.get("none"), dict) else bool(known and known.thinking_off),
        lower if controls else known.effort if known else "",
    )


class Limiter:
    """When a call to one provider may start, for all the agents of the install: under the limits that the provider
    states for one minute, spread over the minute after a first burst, with the calls of the assistant before the
    calls of the web agents."""

    def __init__(self) -> None:
        self.limits = dict(LIMITS)
        self.sent: deque[list[float]] = deque()
        self.credit, self.stamp = float(BURST), time.monotonic()
        self.held, self.refusals, self.first = 0.0, 0, 0

    def _wait(self, first: bool) -> float:
        """Seconds until the call may start: a negative value is a wait for the assistant's calls, not for the
        provider's limits."""
        now = time.monotonic()
        if now < self.held:
            return self.held - now
        if self.first and not first:
            return -0.2
        while self.sent and self.sent[0][0] <= now - MINUTE:
            self.sent.popleft()
        most = LIMIT_SHARE * self.limits["requests"]
        rate = (most - BURST) / MINUTE
        self.credit, self.stamp = min(BURST, self.credit + (now - self.stamp) * rate), now
        if self.credit < 1:
            return (1 - self.credit) / rate
        cached = sum(entry[1] for entry in self.sent)
        full = (
            len(self.sent) >= most
            or cached + cached / max(len(self.sent), 1) > LIMIT_SHARE * self.limits["cached prompt tokens"]
        )
        return self.sent[0][0] + MINUTE - now if full else 0.0

    async def turn(self, first: bool, waiting: Callable[[str], None] = lambda what: None) -> list[float]:
        self.first += first
        limited = False
        try:
            while wait := self._wait(first):
                if wait > 0 and not limited:
                    limited = True
                    waiting(LIMIT_WAIT)
                await asyncio.sleep(abs(wait) + random.uniform(0, 0.05))
        finally:
            self.first -= first
            if limited:
                waiting("")
        self.credit -= 1
        known = [entry[1] for entry in self.sent if entry[1]]
        entry = [time.monotonic(), sum(known) / len(known) if known else 0.0]
        self.sent.append(entry)
        return entry

    def refused(self, entry: list[float], asked: float | None, said: str) -> float:
        for count, what in LIMIT_SAID.findall(said):
            self.limits[what] = int(count.replace(",", ""))
        now = time.monotonic()
        if entry[0] >= self.held:
            least, most = OVERLOAD_WAIT
            wait = asked if asked is not None else min(least * 2**self.refusals, most)
            self.refusals += 1
            self.held = now + wait
        return max(self.held - now, 0.0)

    def answered(self, entry: list[float], cached: int) -> None:
        self.refusals = 0
        entry[1] = float(cached)


def retry_after(r: httpx.Response) -> float | None:
    try:
        return min(max(float(r.headers.get("retry-after", "")), 0.0), OVERLOAD_PATIENCE)
    except ValueError:
        return None


@dataclass
class Usage:
    prompt: int = 0
    cached: int = 0
    out: int = 0


class Remote:
    def __init__(self, hub: Backends, provider: str, model: str) -> None:
        self.hub, self.provider, self.model = hub, provider, model
        self.about = hub.models_of(provider).get(model) or Known(model, 0, False, False)
        self.images = self.about.images

    @property
    def window(self) -> int:
        chosen = self.hub.context_k * K
        return min(chosen, self.about.window or chosen)

    async def context_tokens(self, cap: int) -> int:
        return self.window

    def _under_cap(self, priced: Price | None) -> None:
        if priced and (capped := self.hub.spend.reached()):
            raise CapReached(capped)

    async def chat(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        max_tokens: int = REPLY_TOKENS,
        seat: Claim | None = None,
        tool_choice: str = "auto",
        thinking: bool = True,
        effort: str = "",
        sampling: dict | None = None,
    ) -> Reply:
        provider = PROVIDERS[self.provider]
        key = self.hub.keys.get(self.provider)
        if not key:
            raise RemoteFailed(remote_failed(provider.name, 0))
        tokens = estimate(messages) + int(len(json.dumps(tools or [], ensure_ascii=False)) / CHARS_PER_TOKEN)
        if tokens > PROMPT_LIMIT:
            raise ContextOverflow(f"about {tokens} tokens, above {PROMPT_LIMIT}")
        priced = price_of(self.model)
        self._under_cap(priced)
        effort = (effort or self.about.effort) if thinking else "none" if self.about.thinking_off else ""
        body: dict = {
            "model": self.model,
            "messages": [{THINKING_FIELD.get(k, k): v for k, v in m.items()} for m in messages],
            "max_tokens": max_tokens,
            **({"reasoning_effort": effort} if effort else {}),
        }
        if tools:
            body.update(tools=tools, tool_choice=tool_choice)
        start = time.monotonic()
        try:
            limiter = self.hub.limiter
            while True:
                entry = await limiter.turn(effort != WEB_EFFORT, seat.waiting if seat else lambda what: None)
                self._under_cap(priced)
                sent = time.monotonic()
                r = await self.hub.client.post(
                    f"{provider.url}/chat/completions", json=body, headers={"Authorization": f"Bearer {key}"}
                )
                if r.status_code not in OVERLOADED:
                    break
                wait = limiter.refused(entry, retry_after(r), r.text)
                if time.monotonic() + wait - start > OVERLOAD_PATIENCE:
                    break
                self.hub.overloads += 1
                self.hub.overload_s += wait
                log.warning("%s answered HTTP %d: again in %.0f s", provider.name, r.status_code, wait)
            data = r.json() if r.status_code < 400 else None
        except (httpx.HTTPError, ValueError) as e:
            log.warning("%s: %s", provider.name, type(e).__name__)
            raise RemoteFailed(remote_failed(provider.name, None)) from None
        ms, answered_ms = (int((time.monotonic() - at) * 1000) for at in (start, sent))
        if too_long := overflow(r.status_code, r.text):
            raise too_long
        if data is None:
            log.warning("%s answered HTTP %d", provider.name, r.status_code)
            unverified = r.status_code == 500 and UNVERIFIED in r.text
            raise RemoteFailed(remote_failed(provider.name, "unverified" if unverified else r.status_code))
        reply = reply_of(data, ms)
        limiter.answered(entry, reply.cached_tokens)
        out = reply.usage.get("out", 0)
        if priced:
            if unreported := [k for k in RATED if k not in reply.usage and k not in self.hub.unreported]:
                self.hub.unreported.update(unreported)
                log.warning("%s left out token counts (%s): priced at the most", provider.name, ", ".join(unreported))
            reply.usage.update(priced.of({"in": tokens, "out": max_tokens, **reply.usage}))
            self.hub.spend.add(reply.usage["cost"])
            reply.notices = self.hub.spend.notices()
        reply.timings = {"predicted_n": out, "predicted_ms": answered_ms} if out else {}
        used = self.hub.usage.setdefault((self.provider, self.model), Usage())
        used.prompt += reply.prompt_tokens
        used.cached += reply.cached_tokens
        used.out += out
        return reply


class Backends:
    def __init__(self, local: LLM, vault: Vault, data_dir: Path, timezone: str = "UTC") -> None:
        self.local, self.vault = local, vault
        self.spend = Spend(vault, data_dir / SPEND_FILE, timezone)
        self.keys_path = data_dir / KEYS_FILE
        self.client = httpx.AsyncClient(timeout=600)
        self.listed: dict[str, dict[str, Known]] = {}
        self.usage: dict[tuple[str, str], Usage] = {}
        self.unreported: set[str] = set()
        self.overloads = 0
        self.overload_s = 0.0
        self.limiter = Limiter()
        self.context_k = CONTEXT_K
        keys = (vault.read_json(self.keys_path, None) if self.keys_path.exists() else None) or {}
        self.keys: dict[str, str] = {p: k for p, k in keys.items() if p in PROVIDERS and isinstance(k, str)}
        if keys != self.keys:
            vault.write_json(self.keys_path, self.keys)

    def models_of(self, provider: str) -> dict[str, Known]:
        return self.listed.get(provider) or PROVIDERS[provider].models

    def choice(self, side: str) -> str:
        return AGENT_MODELS[side]

    def of(self, side: str):
        chosen = self.choice(side)
        if chosen == LOCAL:
            return self.local
        provider, _, model = chosen.partition("/")
        return Remote(self, provider, model)

    @property
    def uses_local(self) -> bool:
        return LOCAL in AGENT_MODELS.values()

    async def set_key(self, provider: str, key: str) -> None:
        if key:
            self.keys[provider] = key
        else:
            self.keys.pop(provider, None)
        self.vault.write_json(self.keys_path, self.keys)
        await self.refresh(provider)

    async def refresh(self, provider: str | None = None) -> None:
        for name in [provider] if provider else list(PROVIDERS):
            self.listed.pop(name, None)
            if not (key := self.keys.get(name)):
                continue
            try:
                r = await self.client.get(
                    f"{PROVIDERS[name].url}/models", headers={"Authorization": f"Bearer {key}"}, timeout=20
                )
                data = r.json().get("data") if r.status_code == 200 else None
            except (httpx.HTTPError, ValueError, AttributeError):
                data = None
            if not isinstance(data, list):
                log.warning("%s didn't list its models", PROVIDERS[name].name)
                continue
            known = PROVIDERS[name].models
            self.listed[name] = {
                str(m["id"]): listed_model(m, known.get(str(m["id"])))
                for m in data
                if isinstance(m, dict)
                and MODEL_ID.fullmatch(str(m.get("id", "")))
                and isinstance(m.get("tasks"), list)
                and "tool_calling" in m["tasks"]
            }

    @property
    def priced(self) -> bool:
        return any(self.choice(side) in PRICES for side in scopes.AGENTS)

    def capped(self) -> str:
        return self.spend.reached() if self.choice(scopes.TOPIC) in PRICES else ""

    def listing(self) -> dict:
        providers = [{"id": p, "name": provider.name, "key": p in self.keys} for p, provider in PROVIDERS.items()]
        agents = [{"id": s, "name": scopes.NAMES[s], "model": self.choice(s)} for s in scopes.AGENTS]
        return {"providers": providers, "agents": agents, **({"spend": self.spend.frame()} if self.priced else {})}

    def stats(self) -> list[dict]:
        out: dict[str, dict] = {}
        for side in scopes.AGENTS:
            if (chosen := self.choice(side)) == LOCAL:
                continue
            if chosen not in out:
                provider, _, model = chosen.partition("/")
                used = self.usage.get((provider, model), Usage())
                out[chosen] = {
                    "provider": PROVIDERS[provider].name,
                    "model": model,
                    "window": Remote(self, provider, model).window,
                    "agents": [],
                    "in": used.prompt,
                    "cached": used.cached,
                    "out": used.out,
                }
            out[chosen]["agents"].append(scopes.NAMES[side])
        return list(out.values())
