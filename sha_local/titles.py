# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""A topic's title, and whether its last answer waits for the person.

Which topic a message goes to is the person's choice in the app (the topic open, or a new one), never the
model's; at the end of each request the model only names the topic and says whether its answer waits for the
person's reply.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .markers import neutralise

SHOWN = ("msg", "approval", "steps", "act", "note")  # what the chat shows: each belongs to a topic
MAX_TITLE = 60
NEW = "what the user asked about in this topic"
KEPT = "copy “{title}”, or, only if the user clearly moved to another subject, what the user asks about now"
ASK = (
    "[sha app. Two lines, no tool call.\n"
    "TITLE: {what}, at most 6 words, in their language, no quotes, no full stop\n"
    "WAITING: yes if the last answer needs the user's reply to go on, else no]"
)
TITLE = re.compile(r"^\W*TITLE\W*[:\-]\s*", re.I)
WAITING = re.compile(r"^\W*WAITING\W*[:\-]\s*\W*yes\b", re.I)


def ask(title: str = "") -> str:
    return ASK.format(what=KEPT.format(title=neutralise(title)) if title else NEW)


@dataclass(frozen=True)
class Topic:
    """The model's reply to ASK."""

    title: str
    waiting: bool  # the last answer waits for the person's reply: the topic shows under Needs input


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
