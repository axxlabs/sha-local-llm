# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""Task notes (SPEC §4 "Tasks are episodes"): what a task needs from its pages, kept when older pages are cut. A
note is its call's arguments, left in place in the task and in the request's details; there is no store. Notes
are the model's words from page content: untrusted like the pages (neutralised on replay, `shows` off)."""

from __future__ import annotations

from .registry import Registry, Tool, ToolContext, ToolResult, params, string

NAME = "note"
NOTE_CHARS = 1_500  # one note: replayed whole in later requests (context.STEP_CHARS is more)
TASK_NOTE_CHARS = 6_000  # a task's notes


async def note(args: dict, ctx: ToolContext) -> ToolResult:
    text = str(args.get("text", "")).strip()
    if not text:
        return ToolResult("Empty note.", error=True)
    if len(text) > NOTE_CHARS:
        return ToolResult(f"Too long: {NOTE_CHARS} characters at most.", error=True)
    if ctx.task.notes_chars + len(text) > TASK_NOTE_CHARS:
        return ToolResult("Notes full.", error=True)
    ctx.task.notes_chars += len(text)
    return ToolResult("Noted.")


def register(reg: Registry) -> None:
    reg.add(
        Tool(
            NAME,
            "Keep what the task needs from pages. Older pages are cut; notes stay.",
            params(["text"], text=string("What to keep")),
            note,
        )
    )
