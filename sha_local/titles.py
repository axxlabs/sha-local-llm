# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""A topic's title.

Which topic a message goes to is the person's choice in the app (the topic open, or a new one), never the
model's; the model only names the topic, after an answer.
"""

from __future__ import annotations

import re

from .markers import neutralise

SHOWN = ("msg", "approval", "steps", "act", "note")  # what the chat shows: each belongs to a topic
MAX_TITLE = 60
REQUESTS_BETWEEN_ASKS = 4
NEW = "what the user asked about in this topic"
KEPT = "copy “{title}”, or, only if the user clearly moved to another subject, what the user asks about now"
ASK = (
    "[sha app. One line, no tool call.\n"
    "TITLE: {what}, at most 6 words, in their language, no quotes, no full stop]"
)
TITLE = re.compile(r"^\W*TITLE\W*[:\-]\s*", re.I)


def ask(title: str = "") -> str:
    return ASK.format(what=KEPT.format(title=neutralise(title)) if title else NEW)


def parse(text: str) -> str:
    line = next((x for x in text.strip().splitlines() if x.strip()), "")
    m = TITLE.match(line)
    return clean(line[m.end() :] if m else line)


def clean(text: str) -> str:
    """The model's title as plain text, or "" if it isn't one (the app then uses the first words): no brackets or
    braces, which are markup (seen 2026-12-04: "<tool>", a tool call written as text)."""
    line = next((x for x in text.strip().splitlines() if x.strip()), "")
    line = re.sub(r"^(?:title|titel|título|titre)\s*:\s*", "", line.strip(), flags=re.I)
    line = line.strip(" \t\"'“”‘’`*_#").rstrip(".").strip()
    if not line or len(line.split()) > 10 or len(line) > MAX_TITLE or any(c in line for c in "[]<>{}"):
        return ""
    return line
