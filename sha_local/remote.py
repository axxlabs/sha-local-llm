# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path

import httpx

from .llm import LLM, REPLY_TOKENS, ModelUnavailable, Reply, overflow, reply_of
from .messages import remote_failed
from .pool import Claim
from .tools import scopes
from .vault import Vault

log = logging.getLogger("sha.remote")

LOCAL = "local"
CHOICES_FILE = "agent-models.json"
KEYS_FILE = Path("keys") / "providers.json"
KEY_CHARS = 200
K = 1024
CONTEXT_K = (32, 128)
AGENT_STEPS = (5, 20)
DEFAULT_AGENT_STEPS = 5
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


TOP_EFFORT, LOWER_EFFORT = "max", "high"
PRIVATEMODE = "privatemode"
PROVIDERS = {
    PRIVATEMODE: Provider(
        "Privatemode",
        "http://sha-privatemode:8080/v1",
        {
            "glm-5.3": Known("GLM-5.3", 1_048_576, False, True, LOWER_EFFORT),
            "glm-5.3-flash": Known("GLM-5.3-Flash", 1_048_576, True, True, LOWER_EFFORT),
            "gpt-oss-120b": Known("gpt-oss-120b", 131_072, False, False),
        },
    ),
}
UNVERIFIED = "getting latest secret"
THINKING_FIELD = {"reasoning_content": "reasoning"}


class RemoteFailed(ModelUnavailable):
    def __init__(self, why: str) -> None:
        super().__init__(why)
        self.why = why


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

    async def chat(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        max_tokens: int = REPLY_TOKENS,
        seat: Claim | None = None,
        tool_choice: str = "auto",
        thinking: bool = True,
        helper: bool = False,
    ) -> Reply:
        provider = PROVIDERS[self.provider]
        key = self.hub.keys.get(self.provider)
        if not key:
            raise RemoteFailed(remote_failed(provider.name, 0))
        effort = self.about.effort if thinking else "none" if self.about.thinking_off else ""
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
            r = await self.hub.client.post(
                f"{provider.url}/chat/completions", json=body, headers={"Authorization": f"Bearer {key}"}
            )
            data = r.json() if r.status_code < 400 else None
        except (httpx.HTTPError, ValueError) as e:
            log.warning("%s: %s", provider.name, type(e).__name__)
            raise RemoteFailed(remote_failed(provider.name, None)) from None
        ms = int((time.monotonic() - start) * 1000)
        if too_long := overflow(r.status_code, r.text):
            raise too_long
        if data is None:
            log.warning("%s answered HTTP %d", provider.name, r.status_code)
            unverified = r.status_code == 500 and UNVERIFIED in r.text
            raise RemoteFailed(remote_failed(provider.name, "unverified" if unverified else r.status_code))
        reply = reply_of(data, ms)
        out = reply.usage.get("out", 0)
        reply.timings = {"predicted_n": out, "predicted_ms": ms} if out else {}
        used = self.hub.usage.setdefault((self.provider, self.model), Usage())
        used.prompt += reply.prompt_tokens
        used.cached += reply.cached_tokens
        used.out += out
        return reply


class Backends:
    def __init__(self, local: LLM, vault: Vault, data_dir: Path) -> None:
        self.local, self.vault = local, vault
        self.choices_path, self.keys_path = data_dir / CHOICES_FILE, data_dir / KEYS_FILE
        self.client = httpx.AsyncClient(timeout=600)
        self.listed: dict[str, dict[str, Known]] = {}
        self.usage: dict[tuple[str, str], Usage] = {}
        saved = (vault.read_json(self.choices_path, None) if self.choices_path.exists() else None) or {}
        self.agents = {side: model for side, model in saved.items() if side in scopes.SIDES and self.valid(model)}
        context = saved.get("context")
        self.context_k = context if type(context) is int and self.context_fits(context) else CONTEXT_K[1]
        steps = saved.get("steps")
        self.agent_steps = steps if self.steps_fit(steps) else DEFAULT_AGENT_STEPS
        if saved and saved != self._saved():
            self._save()
        keys = (vault.read_json(self.keys_path, None) if self.keys_path.exists() else None) or {}
        self.keys: dict[str, str] = {p: k for p, k in keys.items() if p in PROVIDERS and isinstance(k, str)}
        if keys != self.keys:
            vault.write_json(self.keys_path, self.keys)

    def models_of(self, provider: str) -> dict[str, Known]:
        return self.listed.get(provider) or PROVIDERS[provider].models

    @staticmethod
    def valid(model: object) -> bool:
        if model == LOCAL:
            return True
        provider, _, name = str(model).partition("/")
        return provider in PROVIDERS and bool(MODEL_ID.fullmatch(name))

    def choice(self, side: str) -> str:
        return self.agents.get(side, LOCAL)

    def of(self, side: str):
        chosen = self.choice(side)
        if chosen == LOCAL:
            return self.local
        provider, _, model = chosen.partition("/")
        return Remote(self, provider, model)

    @property
    def uses_local(self) -> bool:
        return any(self.choice(side) == LOCAL for side in scopes.SIDES)

    @property
    def context_max(self) -> int:
        return max((m.window for p in PROVIDERS for m in self.models_of(p).values()), default=0) // K or K

    def context_fits(self, k: int) -> bool:
        return CONTEXT_K[0] <= k <= self.context_max

    def choose(self, side: str, model: str) -> bool:
        provider, _, name = model.partition("/")
        listed = model == LOCAL or (provider in PROVIDERS and name in self.models_of(provider))
        if side not in scopes.SIDES or not listed:
            return False
        self.agents[side] = model
        self._save()
        return True

    def set_context(self, k: object) -> bool:
        if type(k) is not int or not self.context_fits(k):
            return False
        self.context_k = k
        self._save()
        return True

    @staticmethod
    def steps_fit(steps: object) -> bool:
        return type(steps) is int and AGENT_STEPS[0] <= steps <= AGENT_STEPS[1]

    def set_agent_steps(self, steps: object) -> bool:
        if not self.steps_fit(steps):
            return False
        self.agent_steps = steps
        self._save()
        return True

    def _saved(self) -> dict:
        agents = {s: m for s, m in self.agents.items() if m != LOCAL}
        return {**agents, "context": self.context_k, "steps": self.agent_steps}

    def _save(self) -> None:
        self.vault.write_json(self.choices_path, self._saved())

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

    def listing(self) -> dict:
        providers = [
            {
                "id": p,
                "name": provider.name,
                "key": p in self.keys,
                "models": [
                    {"id": m, "name": about.name, "images": about.images, "window": about.window}
                    for m, about in self.models_of(p).items()
                ],
            }
            for p, provider in PROVIDERS.items()
        ]
        agents = [{"id": s, "name": scopes.NAMES[s], "model": self.choice(s)} for s in scopes.SIDES]
        context = {"value": self.context_k, "min": CONTEXT_K[0], "max": self.context_max}
        steps = {"value": self.agent_steps, "min": AGENT_STEPS[0], "max": AGENT_STEPS[1]}
        return {"providers": providers, "agents": agents, "context": context, "steps": steps}

    def stats(self) -> list[dict]:
        out: dict[str, dict] = {}
        for side in scopes.SIDES:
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
