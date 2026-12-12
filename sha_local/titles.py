# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""A topic's title, and whether its last answer waits for the person (SPEC §4.1, §5.4, §7.4).

Which topic a message goes to is the person's choice in the app (the topic open, or a new one), never the
model's; at the end of each request the model only names the topic and says whether its answer waits for the
person's reply.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

SHOWN = ("msg", "approval", "steps", "act", "note")  # what the chat shows: each belongs to a topic
MAX_TITLE = 60
ASK = (
    "[sha app, not from the user. Name this topic. Their latest message was: "
    "“{asked}”.\n"
    "First line: TITLE: a title for everything talked about in this topic, at most 6 words, in the language of the "
    "conversation, no quotes, no full stop.\n"
    "Second line: WAITING: yes if your last answer needs the user's reply before anything can go on (a question "
    "you asked them, a choice for them to make), else WAITING: no.]"
)
TITLE = re.compile(r"^\W*TITLE\W*[:\-]\s*", re.I)
WAITING = re.compile(r"^\W*WAITING\W*[:\-]\s*\W*yes\b", re.I)


def ask(asked: str = "") -> str:
    return ASK.format(asked=" ".join(asked.split())[:300])


@dataclass(frozen=True)
class Topic:
    """The model's reply to ASK."""

    title: str
    waiting: bool  # the last answer waits for the person's reply: the topic shows under Needs input (SPEC §4.1)


def parse(text: str) -> Topic:
    lines = [x for x in text.strip().splitlines() if x.strip()]
    line = lines[0] if lines else ""
    m = TITLE.match(line)
    waiting = any(WAITING.match(x) for x in lines[1:])
    return Topic(clean(line[m.end() :] if m else line), waiting)


def clean(text: str) -> str:
    """The model's title as plain text, or "" if it isn't one (the app then uses the first words): no brackets or
    braces, which are markup (seen 2026-12-04: "<tool>", a tool call written as text)."""
    line = next((x for x in text.strip().splitlines() if x.strip()), "")
    line = re.sub(r"^(?:title|titel|título|titre)\s*:\s*", "", line.strip(), flags=re.I)
    line = line.strip(" \t\"'“”‘’`*_#").rstrip(".").strip()
    if not line or len(line.split()) > 10 or len(line) > MAX_TITLE or any(c in line for c in "[]<>{}"):
        return ""
    return line
