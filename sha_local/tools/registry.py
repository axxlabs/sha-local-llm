# SPDX-License-Identifier: AGPL-3.0-or-later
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
from .scopes import TaskState, redact

__all__ = [
    "MAIL",
    "Outside",
    "Registry",
    "TaskState",
    "Tool",
    "ToolContext",
    "ToolResult",
    "params",
    "redact",
    "redacted",
    "string",
]

log = logging.getLogger("sha.tools")


MAIL = "mail"  # an Outside part's origin: an email


@dataclass(frozen=True)
class Outside:
    """Text a tool got from outside (a page, a search, an email, a file, an event), as it came, and the page address
    its relative links resolve on. Only this shows addresses (SPEC 5.2.27, 5.2.46-49): a tool's own words and the
    call's arguments never do."""

    text: str
    base: str = ""
    # "mail": from an email (its text, its links). Its addresses are never shown ones: opening one always asks
    # (SPEC §5.2). "": a page, a search, a file, an event, a chat.
    origin: str = ""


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
    # The stored result this one is, when it's one read again (`result_read`): cut later, its stub names that
    # handle and nothing is stored twice (SPEC §4.2.11-14). Empty: the agent stores it.
    handle: str = ""
    # The address it opened, when it isn't the one the call gave (a link's ref, a shortened address, a bare address
    # of a page shown with its query): in the request's record and its line, so the person sees the real one.
    url: str = ""
    # The outside content in it, part by part (SPEC 5.2.47): where the registry finds the addresses it shows.
    outside: list[Outside] = field(default_factory=list)
    # Why it didn't work, when its text alone doesn't say it in a few words (a block, a declined card): its line's
    # tip (messages.failure_why). Empty: taken from its text.
    why: str = ""


MAX_DID = 300  # characters of one line of a request's record


def redacted(value: Any, secrets: list[str]) -> Any:
    """A record with every string in it redacted (for the transcript)."""
    if not secrets:
        return value
    if isinstance(value, str):
        return redact(value, secrets)
    if isinstance(value, list):
        return [redacted(v, secrets) for v in value]
    if isinstance(value, dict):
        return {k: redacted(v, secrets) for k, v in value.items()}
    return value


@dataclass
class ToolContext:
    account: Account
    approvals: Approvals
    config: Config
    task: TaskState
    browser: Any = None  # tools.browser.AccountBrowser: this account's own browser context, if available
    send: Callable[..., Awaitable[None]] | None = None  # message the person now (text, image=None), mid-task
    # Run each item as a sub-task of this run (tools/each.py `for_each`); None two sub-tasks deep (scopes.MAX_DEPTH)
    each: Callable[[list[str], str], Awaitable[ToolResult]] | None = None
    # Run one instruction as a sub-task of this run (tools/each.py `delegate`); None two sub-tasks deep
    delegate: Callable[[str], Awaitable[ToolResult]] | None = None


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


class Registry:
    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}
        self._apart: set[str] = set()  # tools in no list unless a kind of run adds them (`specs`)

    def add(self, tool: Tool, apart: bool = False) -> None:
        self._tools[tool.name] = tool
        if apart:
            self._apart.add(tool.name)

    def specs(self, without: Iterable[str] = (), extra: Iterable[str] = ()) -> list[dict]:
        """A run's tool list (SPEC §4.2): the common tools in name order, less `without`, then `extra` (tools kept
        apart) in order. With no arguments: the list of a request and of a scheduled run."""
        gone = set(without)
        common = [n for n in sorted(self._tools) if n not in self._apart and n not in gone]
        return [self._tools[n].spec() for n in [*common, *(n for n in extra if n in self._tools)]]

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
            result = await tool.handler(args, ctx)
        except ModelUnavailable:  # the model went down inside a sub-task: the request's end, not a tool's
            raise
        except Exception as e:  # a failing tool must not end the task; the model can adjust
            logs.failed(log, "tool %s failed", name)
            return ToolResult(f"{name} failed: {type(e).__name__}: {str(e)[:300]}", error=True)
        result.text = neutralise(result.text)  # no harness marker comes from outside (SPEC §9.3)
        if ctx.task.secrets:
            result.text = redact(result.text, ctx.task.secrets)
            result.why = redact(result.why, ctx.task.secrets)
            result.outside = [replace(o, text=redact(o.text, ctx.task.secrets)) for o in result.outside]
        if not result.error:
            # The one place that records shown addresses: from outside parts only (SPEC 5.2.27, 5.2.46-49)
            for part in result.outside:
                seen = ctx.task.mail_urls if part.origin == MAIL else ctx.task.seen_urls
                addresses.remember(seen, part.text, base=part.base)
            if line := " ".join(result.did.split()):
                ctx.task.record.append(redact(f"{name}: {line}", ctx.task.secrets)[:MAX_DID])
        return result
