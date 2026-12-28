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
ASKED = 5
NAMED = "[sha app. The title of this topic:]\n{title}\n\n"
KEEP = "if the user's messages are still about the title above, copy it. Else "
ASK = (
    "[sha app. The user's latest messages in this topic:]\n{asked}\n\n"
    "[sha app. The latest answer to the user. Only for WAITING:]\n{answer}\n\n"
    "[sha app. First line: TITLE: {keep}what the user's messages are about, at most 6 words, in their language, no "
    "quotes, no full stop. Nothing from the answer.\n"
    "Second line: WAITING: yes if the latest answer needs the user's reply before anything can go on (a question, "
    "a choice), else WAITING: no.]"
)
TITLE = re.compile(r"^\W*TITLE\W*[:\-]\s*", re.I)
WAITING = re.compile(r"^\W*WAITING\W*[:\-]\s*\W*yes\b", re.I)


def ask(asked: list[str], answer: str, title: str = "") -> str:
    said = "\n\n".join(neutralise(m) for m in asked[-ASKED:])
    named = NAMED.format(title=neutralise(title)) if title else ""
    return named + ASK.format(keep=KEEP if title else "", asked=said, answer=neutralise(answer))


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
