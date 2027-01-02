# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Tool definitions and dispatch.

Definitions are static and in a fixed order, identical for every request and account, so they stay inside
the cached prompt prefix.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from typing import Any

from .. import logs
from ..accounts import Account
from ..approvals import Approvals
from ..config import Config
from ..llm import ModelUnavailable
from ..markers import neutralise
from ..policy import addresses
from .scopes import CHAT_TOPIC, FETCH, INNER, PRIVATE_READ, TOOL_KINDS, TOOLS_OF, TOPIC, WEB, TaskState

__all__ = [
    "INNER",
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
    its relative links resolve on. Only this shows addresses, and only this can hold an injection: a tool's own
    words and the call's arguments never do. `kind` and `name`: what the part is and which one, as an injection
    card says it ("WhatsApp chat", the chat's name)."""

    text: str
    base: str = ""
    kind: str = ""
    name: str = ""


@dataclass
class ToolResult:
    text: str
    kind: str = "text"  # "page": a page, an email, a file as the model reads it
    error: bool = False
    full: str = field(default="", repr=False)  # a page before it was cut to fit, for the harness's own checks
    # What it changed, in one line, when it did (sent, saved, clicked, typed): kept in the request's record.
    # Empty: it only read.
    did: str = ""
    # Its `did` shows as a note line across the chat, never folded with the action lines.
    # The address it opened, when it isn't the one the call gave (a link's ref, a bare address of a page shown
    # with its query): in the request's record and its line, so the person sees the real one.
    url: str = ""
    # The outside content in it, part by part: where the registry finds the addresses it shows.
    outside: list[Outside] = field(default_factory=list)
    # Why it didn't work, when its text alone doesn't say it in a few words (a block, a declined card): its line's
    # tip (messages.failure_why). Empty: taken from its text.
    why: str = ""
    found: str = ""
    # It looked and found nothing: for the run's count of steps that gave nothing.
    empty: bool = False
    read: list[tuple[str, str]] = field(default_factory=list)
    # What the tool compared when a check of its own failed, a line each: kept with the step for the person, never
    # given to a model and never logged.
    evidence: str = ""
    # It ends the run of the agent that made the call, with this reason (a hand-over the person declined).
    ends: str = ""


NOT_A_PARAMETER = "{param}: this tool has no such argument."
MAX_DID = 300  # characters of one line of a request's record
MAX_FAILURE = 300


@dataclass
class ToolContext:
    account: Account
    approvals: Approvals
    config: Config
    task: TaskState
    browser: Any = None  # tools.browser.AccountBrowser: this account's own browser context, if available
    send: Callable[..., Awaitable[None]] | None = None  # message the person now (text, image=None), mid-task
    reading: Callable[[str], dict | None] = lambda name: None
    work: Callable[[str, list[str]], Awaitable[ToolResult]] | None = None
    reports: Callable[..., Awaitable[ToolResult]] | None = None  # of the work call's items (Agent._reports)
    compress: Callable[[str], Awaitable[None]] | None = None


Handler = Callable[[dict, ToolContext], Awaitable[ToolResult]]

# The tool that runs now, by the name the model called: what the audit says of a card it skipped (tools.guard).
CALLED: ContextVar[str] = ContextVar("sha_called_tool", default="")


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict
    handler: Handler

    def spec(self) -> dict:
        """What the model reads of the tool: its parameters less JSON Schema's own words (`lean`)."""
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


def string(description: str = "") -> dict:
    return {"type": "string", **({"description": description} if description else {})}


def integer(description: str = "") -> dict:
    return {"type": "integer", **({"description": description} if description else {})}


def bounded(args: dict, name: str, low: int, high: int | None, default: int) -> int | ToolResult:
    value = args.get(name)
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or value < low or (high is not None and value > high):
        span = f"{low:,} or more" if high is None else f"{low:,}-{high:,}"
        return ToolResult(f"{name}: a whole number, {span}.", error=True)
    return value


EXTRACT, FROM, FILTER = "extract", "from", "filter"
EXTRACT_MAX = 8
EXTRACT_FORM = (
    f"Give {EXTRACT} as a list of 1 to {EXTRACT_MAX} texts, and {FROM} as one text. "
    f"Each text of {EXTRACT} names one value that the result must hold."
)
FAILED = "The call failed, which is not an empty result: "
READING_PARAMS = {
    EXTRACT: {"type": "array", "items": {"type": "string"}, "minItems": 1},
    FROM: {"type": "string"},
}
FILTER_PARAM = {FILTER: {"type": "string"}}


def brief_of(called: dict) -> str | None:
    """The brief of a reading call, from its `from` and `extract`; None when the form is wrong. A text in place of the
    list counts as the list of its parts between commas."""
    of, values = called.get(FROM, ""), called.get(EXTRACT)
    values = [part for part in values.split(",") if part.strip()] if isinstance(values, str) else values
    if not isinstance(of, str) or not isinstance(values, list) or not 1 <= len(values) <= EXTRACT_MAX:
        return None
    if not all(isinstance(item, str) and item.strip() for item in values):
        return None
    listed = ", ".join(item.strip() for item in values)
    return f"{of.strip()}: {listed}" if of.strip() else listed


class Registry:
    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}
        self._kinds: dict[str, str] = {}
        self._sources: dict[str, str] = {}
        self._browser: set[str] = set()
        self._whatsapp: set[str] = set()
        self._reads: set[str] = set()

    def add(
        self,
        tool: Tool,
        kind: str,
        source: str = "",
        browser: bool = False,
        whatsapp: bool = False,
        reads: bool | None = None,
    ) -> None:
        assert kind in TOOL_KINDS, kind
        self._tools[tool.name] = tool
        self._kinds[tool.name] = kind
        self._sources[tool.name] = source
        if kind == PRIVATE_READ if reads is None else reads:
            self._reads.add(tool.name)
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

    def reading(self, name: str) -> dict:
        """The reading parameters of a tool whose result a reader reads; none for the other tools."""
        if name not in self._reads:
            return {}
        return {**READING_PARAMS, **(FILTER_PARAM if self.private(name) else {})}

    def read_call(self, name: str) -> dict | None:
        """The reading parameters of a fetch tool, none when no reader reads its result; None for another tool."""
        return self.reading(name) if self.fetches(name) else None

    def spec(self, name: str) -> dict:
        spec = self._tools[name].spec()
        if reading := self.reading(name):
            schema = spec["function"]["parameters"]
            spec["function"]["parameters"] = {
                **schema,
                "properties": {**(schema.get("properties") or {}), **reading},
                "required": [*schema.get("required", []), EXTRACT],
            }
        return spec

    async def inner(self, name: str, args: dict, ctx: ToolContext) -> ToolResult:
        return await self._tools[name].handler(args, ctx)

    def specs(self, agent: str, voice: bool = False) -> list[dict]:
        kinds = set(TOOLS_OF[agent]) - ({CHAT_TOPIC} if voice else set())
        return [self.spec(n) for n in sorted(self._tools) if self._kinds[n] in kinds]

    def names(self) -> list[str]:
        return sorted(self._tools)

    async def call(self, name: str, raw_args: str | dict, ctx: ToolContext) -> ToolResult:
        tool = self._tools.get(name)
        if tool is None:
            return ToolResult(f"No tool has the name {name}.", error=True)
        try:
            args: Any = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
            if args is None:
                args = {}
            if not isinstance(args, dict):
                raise ValueError("arguments must be an object")
        except (json.JSONDecodeError, ValueError) as e:
            return ToolResult(f"The arguments of {name} are not valid JSON ({e}).", error=True)
        CALLED.set(name)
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
            why = " ".join(str(e).split())[:MAX_FAILURE]
            return ToolResult(neutralise(f"{name} failed: {type(e).__name__}: {why}"), error=True)
        result.text = neutralise(result.text)  # no harness marker comes from outside
        result.did = neutralise(" ".join(result.did.split()))
        if self.fetches(name) or result.outside:
            ctx.task.read_outside = True
        if not result.error:
            # The one place that records shown addresses: from outside parts only
            seen = ctx.task.private_urls if self.private(name) else ctx.task.seen_urls
            for part in result.outside:
                addresses.remember(seen, part.text, base=part.base, source=self._sources[name])
            if result.did:
                ctx.task.record.append(f"{name}: {result.did}"[:MAX_DID])
        return result
