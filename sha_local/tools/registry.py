# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""Tool definitions and dispatch (SPEC §3.4).

Definitions are static and in a fixed order, identical for every request and account, so they stay inside
the cached prompt prefix (SPEC §4).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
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

__all__ = ["Registry", "TaskState", "Tool", "ToolContext", "ToolResult", "params", "redact", "redacted", "string"]

log = logging.getLogger("sha.tools")


@dataclass
class ToolResult:
    text: str
    images: list[Image] = field(default_factory=list)
    kind: str = "text"  # "page": a page, an email, a file as the model reads it
    error: bool = False
    full: str = field(default="", repr=False)  # a page before it was cut to fit, for the harness's own checks
    # What it changed, in one line, when it did (sent, saved, clicked, typed): kept in the request's record
    # (SPEC §4 "What a request did"). Empty: it only read.
    did: str = ""
    # The stored result this one is, when it's one read again (`result_read`): cut later, its stub names that
    # handle and nothing is stored twice (SPEC §4 "Results are stored whole"). Empty: the agent stores it.
    handle: str = ""
    # The address it opened, when it isn't the one the call gave (a link's ref, a shortened address, a bare address
    # of a page shown with its query): in the request's record and its line, so the person sees the real one.
    url: str = ""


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
    # Run each item as a sub-task of this run (tools/each.py `for_each`); None inside a sub-task: they don't nest
    each: Callable[[list[str], str], Awaitable[ToolResult]] | None = None
    # Run one instruction as a sub-task of this run (tools/each.py `delegate`); None inside a sub-task
    delegate: Callable[[str], Awaitable[ToolResult]] | None = None


Handler = Callable[[dict, ToolContext], Awaitable[ToolResult]]


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict
    handler: Handler
    # Its results show outside content (pages, search results, mail, documents, events): the addresses in them
    # count as shown to the task (SPEC §5.2 rule 7). Others (errors, echoes, sha's own notes) never do.
    shows: bool = False

    def spec(self) -> dict:
        return {
            "type": "function",
            "function": {"name": self.name, "description": self.description, "parameters": self.parameters},
        }


def params(required: list[str] | None = None, **props: dict) -> dict:
    return {"type": "object", "properties": props, "required": required or []}


def string(description: str) -> dict:
    return {"type": "string", "description": description}


class Registry:
    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def add(self, tool: Tool) -> None:
        self._tools[tool.name] = tool

    def specs(self) -> list[dict]:
        return [self._tools[n].spec() for n in sorted(self._tools)]

    def names(self) -> list[str]:
        return sorted(self._tools)

    def shows(self, name: str) -> bool:
        """The tool's results show outside content (`Tool.shows`)."""
        tool = self._tools.get(name)
        return bool(tool and tool.shows)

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
        result.text = neutralise(result.text)  # no harness marker comes from outside (SPEC §9 "Markers")
        if ctx.task.secrets:
            result.text = redact(result.text, ctx.task.secrets)
        if not result.error:
            if tool.shows:
                addresses.remember(ctx.task.seen_urls, result.full or result.text)
            if line := " ".join(result.did.split()):
                ctx.task.record.append(redact(f"{name}: {line}", ctx.task.secrets)[:MAX_DID])
        return result
