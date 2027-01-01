# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Skills: the how-to for each kind of work, out of the base prompt.

Each skill is a Markdown file in `sha_local/skills/`, shipped and reviewed like code (the model never writes one),
with a short header: `name`, `description`, `side` (the agent that lists and reads it), and optionally `tools` (a
tool-name prefix). The base prompt lists them by name and description (static, so the prompt stays cached), and the
model reads one with `skill_read`. The harness also adds a skill itself the first time a run calls one of its tools,
unless the log already holds it: a tool's how-to can't be skipped by forgetting to read it.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import cache
from pathlib import Path

from .models import MODELS, READER
from .tools.registry import TOPIC, Registry, TaskState, Tool, ToolContext, ToolResult, params, string

DIR = Path(__file__).parent / "skills"
READ = "skill_read"
ADDED = "[sha added the {name} skill for this step]"
ALREADY = "The {name} skill is in the messages already."


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    body: str
    side: str
    tools: str = ""


def reader_facts(text: str) -> str:
    """The text with the name and the needs of the release's reader model, from the model list."""
    reader = MODELS[READER]
    facts = {"": reader.label, "_VRAM": reader.vram, "_RAM": reader.ram, "_DISK": reader.disk}
    facts["_SLOT"] = f"{reader.card_slot / 1024:.2f}"
    for key, value in facts.items():
        text = text.replace(f"@READER{key}@", str(value))
    return text


def parse(text: str) -> Skill:
    head, sep, body = text.removeprefix("---\n").partition("\n---\n")
    if not text.startswith("---\n") or not sep:
        raise ValueError("a skill starts with a --- header")
    meta = {k.strip(): v.strip() for k, _, v in (line.partition(":") for line in head.splitlines()) if k.strip()}
    return Skill(
        name=meta["name"],
        description=meta["description"],
        body=reader_facts(body.strip()),
        side=meta["side"],
        tools=meta.get("tools", ""),
    )


@cache
def all_skills() -> dict[str, Skill]:
    skills = [parse(p.read_text()) for p in sorted(DIR.glob("*.md"))]
    return {s.name: s for s in skills}


def of_side(side: str) -> dict[str, Skill]:
    return {n: s for n, s in all_skills().items() if s.side == side}


def listing(side: str) -> str:
    """For the agent's base prompt: one line per skill of its side, in a fixed order."""
    return "\n".join(f"- {s.name}: {s.description}" for s in of_side(side).values())


def due(task: TaskState, tool: str) -> list[Skill]:
    """The skills the harness adds after this call: its tool's, not yet in the run's log."""
    out = []
    for s in of_side(task.side).values():
        if s.name not in task.skills and s.tools and tool.startswith(s.tools):
            task.skills.add(s.name)
            out.append(s)
    return out


def in_log(messages: list[dict]) -> set[str]:
    """The skills a log holds: added after a call, or the result of `skill_read`."""
    said = [m["content"] for m in messages if m.get("role") == "tool" and isinstance(m.get("content"), str)]
    return {
        s.name
        for s in all_skills().values()
        if any(ADDED.format(name=s.name) in text or text.startswith(s.body) for text in said)
    }


def added(skill: Skill) -> str:
    return f"{ADDED.format(name=skill.name)}\n\n{skill.body}"


async def skill_read(args: dict, ctx: ToolContext) -> ToolResult:
    name = str(args.get("name", "")).strip().lower()
    mine = of_side(ctx.task.side)
    skill = mine.get(name)
    if skill is None:
        return ToolResult(f"No skill has the name “{name}”. The skills are {', '.join(mine)}.", error=True)
    if name in ctx.task.skills:
        return ToolResult(ALREADY.format(name=name))
    ctx.task.skills.add(name)
    return ToolResult(skill.body)


def register(reg: Registry) -> None:
    reg.add(
        Tool(
            READ,
            "Read a skill, which is the how-to for one kind of work. The instructions list the skills. Read the skill "
            "before the work starts.",
            params(["name"], name=string("The name of the skill")),
            skill_read,
        ),
        TOPIC,
    )
