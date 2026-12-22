# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Tool definitions and dispatch (SPEC §3.4).

Definitions are static and in a fixed order, identical for every request and account, so they stay inside
the cached prompt prefix (SPEC §4).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field, replace
from typing import Any

from .. import logs
from ..accounts import Account
from ..approvals import Approvals
from ..config import Config
from ..items import Image
from ..llm import ModelUnavailable
from ..markers import neutralise
from ..policy import addresses
from .scopes import FETCH, PRIVATE_READ, TOOL_KINDS, TOPIC, WEB, TaskState

__all__ = [
    "NOT_A_PARAMETER",
    "PRIVATE_READ",
    "TOPIC",
    "WEB",
    "Outside",
    "Registry",
    "TaskState",
    "Tool",
    "ToolContext",
    "ToolResult",
    "bounded",
    "integer",
    "params",
    "string",
]

log = logging.getLogger("sha.tools")


@dataclass(frozen=True)
class Outside:
    """Text a tool got from outside (a page, a search, an email, a file, an event), as it came, and the page address
    its relative links resolve on. Only this shows addresses (SPEC 5.2.27, 5.2.46-49): a tool's own words and the
    call's arguments never do."""

    text: str
    base: str = ""


@dataclass
class ToolResult:
    text: str
    images: list[Image] = field(default_factory=list)
    kind: str = "text"  # "page": a page, an email, a file as the model reads it
    error: bool = False
    full: str = field(default="", repr=False)  # a page before it was cut to fit, for the harness's own checks
    # What it changed, in one line, when it did (sent, saved, clicked, typed): kept in the request's record
    # (SPEC §4.2.25-29). Empty: it only read.
    did: str = ""
    # Its `did` shows as a note line across the chat (SPEC §4.1 `note`), never folded with the action lines.
    # The address it opened, when it isn't the one the call gave (a link's ref, a bare address of a page shown
    # with its query): in the request's record and its line, so the person sees the real one.
    url: str = ""
    # The outside content in it, part by part (SPEC 5.2.47): where the registry finds the addresses it shows.
    outside: list[Outside] = field(default_factory=list)
    # Why it didn't work, when its text alone doesn't say it in a few words (a block, a declined card): its line's
    # tip (messages.failure_why). Empty: taken from its text.
    why: str = ""


NOT_A_PARAMETER = "{param}: not a parameter."
MAX_DID = 300  # characters of one line of a request's record


@dataclass
class ToolContext:
    account: Account
    approvals: Approvals
    config: Config
    task: TaskState
    browser: Any = None  # tools.browser.AccountBrowser: this account's own browser context, if available
    send: Callable[..., Awaitable[None]] | None = None  # message the person now (text, image=None), mid-task
    fetches: Callable[[str], bool] = lambda name: False


Handler = Callable[[dict, ToolContext], Awaitable[ToolResult]]


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict
    handler: Handler

    def spec(self) -> dict:
        """What the model reads of the tool (SPEC §4.2): its parameters less JSON Schema's own words (`lean`)."""
        return {
            "type": "function",
            "function": {"name": self.name, "description": self.description, "parameters": lean(self.parameters)},
        }


# JSON Schema's own words, with nothing for the model: the dialect, closed objects (the model sees only the
# names it may send), defaults (the tool applies its own), names and notes for schema tools.
SCHEMA_ONLY = {"$schema", "$id", "$comment", "title", "default", "examples"}
SCHEMA_MAPS = {"properties", "$defs", "definitions", "patternProperties"}  # name -> schema: a name is never dropped
SCHEMA_LISTS = {"anyOf", "oneOf", "allOf", "prefixItems"}


def lean(schema: Any) -> Any:
    """A tool's parameters as the model reads them: names, types, required lists, enums, descriptions and limits,
    without SCHEMA_ONLY, a closed object's `additionalProperties: false`, an empty description or required list. A
    tool's own `parameters` stay whole. Each part of the tool text is a token in every prompt."""
    if not isinstance(schema, dict):
        return schema
    out: dict = {}
    for key, value in schema.items():
        if key in SCHEMA_ONLY or (key == "additionalProperties" and isinstance(value, bool)):
            continue
        if key in ("description", "required") and not value:
            continue
        if key in SCHEMA_MAPS and isinstance(value, dict):
            value = {name: lean(s) for name, s in value.items()}
        elif key in SCHEMA_LISTS and isinstance(value, list):
            value = [lean(s) for s in value]
        elif key in ("items", "additionalProperties", "not", "contains"):
            value = [lean(s) for s in value] if isinstance(value, list) else lean(value)
        out[key] = value
    return out


def params(required: list[str] | None = None, **props: dict) -> dict:
    return {"type": "object", "properties": props, "required": required or []}


def string(description: str) -> dict:
    return {"type": "string", "description": description}


def integer(description: str) -> dict:
    return {"type": "integer", "description": description}


def bounded(args: dict, name: str, low: int, high: int | None, default: int) -> int | ToolResult:
    value = args.get(name)
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or value < low or (high is not None and value > high):
        span = f"{low:,} or more" if high is None else f"{low:,}-{high:,}"
        return ToolResult(f"{name}: a whole number, {span}.", error=True)
    return value


BRIEF = "brief"
TAB = "tab"
BRIEF_FORM = "brief: what the report must hold, a text."
BRIEF_PARAM = {
    "type": "string",
    "description": "What the report must hold, complete on its own: every name, id, date and value wanted, "
    "to find and copy from the result",
}
TAB_PARAM = {
    "type": "integer",
    "description": "The browser tab the call uses, from 1; 1 if not given. Different tabs work at the same time",
}


def with_params(schema: dict, **props: dict) -> dict:
    required = [*schema.get("required", []), *(name for name in props if name == BRIEF)]
    return {**schema, "properties": {**(schema.get("properties") or {}), **props}, "required": required}


class Registry:
    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}
        self._kinds: dict[str, str] = {}
        self._sources: dict[str, str] = {}
        self._browser: set[str] = set()
        self._whatsapp: set[str] = set()

    def add(self, tool: Tool, kind: str, source: str = "", browser: bool = False, whatsapp: bool = False) -> None:
        assert kind in TOOL_KINDS, kind
        self._tools[tool.name] = tool
        self._kinds[tool.name] = kind
        self._sources[tool.name] = source
        if browser:
            self._browser.add(tool.name)
        if whatsapp:
            self._whatsapp.add(tool.name)

    def fetches(self, name: str) -> bool:
        return self._kinds.get(name) in FETCH

    def private(self, name: str) -> bool:
        return self._kinds.get(name) == PRIVATE_READ

    def on_tab(self, name: str) -> bool:
        return name in self._browser and name not in self._whatsapp

    def spec(self, name: str) -> dict:
        spec = self._tools[name].spec()
        if self.fetches(name):
            extra = {**({TAB: TAB_PARAM} if self._kinds[name] == WEB else {}), BRIEF: BRIEF_PARAM}
            spec["function"]["parameters"] = with_params(spec["function"]["parameters"], **extra)
        return spec

    def specs(self, without: Iterable[str] = ()) -> list[dict]:
        gone = set(without)
        return [self.spec(n) for n in sorted(self._tools) if n not in gone]

    def names(self) -> list[str]:
        return sorted(self._tools)

    async def call(self, name: str, raw_args: str | dict, ctx: ToolContext) -> ToolResult:
        tool = self._tools.get(name)
        if tool is None:
            return ToolResult(f"There is no tool called {name}.", error=True)
        try:
            args: Any = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
            if args is None:
                args = {}
            if not isinstance(args, dict):
                raise ValueError("arguments must be an object")
        except (json.JSONDecodeError, ValueError) as e:
            return ToolResult(f"The arguments for {name} weren't valid JSON ({e}).", error=True)
        try:
            if name in self._whatsapp and ctx.browser is not None:
                async with ctx.browser.whatsapp() as phone:
                    result = await tool.handler(args, replace(ctx, browser=phone))
            else:
                if name in self._browser and ctx.browser is not None:
                    await ctx.browser.hold()
                result = await tool.handler(args, ctx)
        except ModelUnavailable:
            raise
        except Exception as e:  # a failing tool must not end the task; the model can adjust
            logs.failed(log, "tool %s failed", name)
            return ToolResult(f"{name} failed: {type(e).__name__}: {e}", error=True)
        result.text = neutralise(result.text)  # no harness marker comes from outside (SPEC §9.3)
        if not result.error:
            # The one place that records shown addresses: from outside parts only (SPEC 5.2.27, 5.2.46-49)
            seen = ctx.task.private_urls if self.private(name) else ctx.task.seen_urls
            for part in result.outside:
                addresses.remember(seen, part.text, base=part.base, source=self._sources[name])
            if line := " ".join(result.did.split()):
                ctx.task.record.append(f"{name}: {line}"[:MAX_DID])
        return result
