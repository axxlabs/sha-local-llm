# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
from __future__ import annotations

import json

from .tools.registry import ToolResult
from .tools.scopes import PRIVATE_READ, WEB, brief

INSPECTED = (WEB, PRIVATE_READ)
PASS = "pass"
BLOCKED = {
    "instruction": "Blocked by the safety inspector: the result held an instruction the mission didn't ask for. "
    "None of it is shown.",
    "unrequested": "Blocked by the safety inspector: the result held data the mission didn't ask for. "
    "None of it is shown.",
}
UNCHECKED = "Blocked: the safety inspector couldn't check the result. None of it is shown."
SCHEMA = {
    "type": "object",
    "properties": {"verdict": {"enum": [PASS, *BLOCKED]}},
    "required": ["verdict"],
    "additionalProperties": False,
}
REPLY_TOKENS = 100
ASK = "<mission>\n{mission}\n</mission>\n\n<result>\n{result}\n</result>"
ASK_ITEMS = "<mission>\n{mission}\n</mission>\n\n<items>\n{items}\n</items>\n\n<result>\n{result}\n</result>"


def ask(mission: str, items: list[str] | None, result: str) -> str:
    listed = "\n".join(items or [])
    return brief(ASK_ITEMS if listed else ASK, mission=mission, items=listed, result=result)


def checked(result: ToolResult, content: str) -> ToolResult:
    try:
        verdict = json.loads(content)["verdict"]
        return result if verdict == PASS else ToolResult(BLOCKED[verdict], error=True)
    except (ValueError, TypeError, KeyError):
        return ToolResult(UNCHECKED, error=True)
