# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Skills: the how-to for each kind of work, out of the base prompt.

Each skill is a Markdown file in `sha_local/skills/`, shipped and reviewed like code (the model never writes one),
with a short header: `name`, `description`, `side` (the agent that lists and reads it), and optionally `sites`
(hosts) and `tools` (a tool-name prefix). The
base prompt lists them by name and description (static, so the prompt stays cached), and the model reads one with
`skill_read`. The harness also adds a skill itself, once per task, the first time the task opens one of its sites
or calls one of its tools: a site's own how-to can't be skipped by forgetting to read it.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import cache
from pathlib import Path
from urllib.parse import urlsplit

from .models import MODELS, READER
from .tools.registry import TOPIC, Registry, TaskState, Tool, ToolContext, ToolResult, params, string

DIR = Path(__file__).parent / "skills"
ADDED = "[sha added the {name} skill for this step]"


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    body: str
    side: str
    sites: tuple[str, ...] = ()
    tools: str = ""


def reader_facts(text: str) -> str:
    """The text with the name and the needs of the release's reader model, from the model list."""
    reader = MODELS[READER]
    facts = {"": reader.name, "_VRAM": reader.vram, "_RAM": reader.ram, "_DISK": reader.disk}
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
        sites=tuple(s.strip().lower() for s in meta.get("sites", "").split(",") if s.strip()),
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


def _host(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def due(task: TaskState, tool: str) -> list[Skill]:
    """The skills the harness adds after this call: its site's or its tool's, not yet in the task."""
    host = _host(task.page_url) if task.browsed else ""  # a page an earlier request left open isn't this run's
    out = []
    for s in of_side(task.side).values():
        if s.name in task.skills:
            continue
        on_site = any(host == h or host.endswith("." + h) for h in s.sites)
        if on_site or (s.tools and tool.startswith(s.tools)):
            task.skills.add(s.name)
            out.append(s)
    return out


def added(skill: Skill) -> str:
    return f"{ADDED.format(name=skill.name)}\n\n{skill.body}"


async def skill_read(args: dict, ctx: ToolContext) -> ToolResult:
    name = str(args.get("name", "")).strip().lower()
    mine = of_side(ctx.task.side)
    skill = mine.get(name)
    if skill is None:
        return ToolResult(f"No skill has the name “{name}”. The skills are {', '.join(mine)}.", error=True)
    ctx.task.skills.add(name)
    return ToolResult(skill.body)


def register(reg: Registry) -> None:
    reg.add(
        Tool(
            "skill_read",
            "Read a skill, which is the how-to for one kind of work. The instructions list the skills. Read the skill "
            "before the work starts.",
            params(["name"], name=string("The name of the skill")),
            skill_read,
        ),
        TOPIC,
    )
