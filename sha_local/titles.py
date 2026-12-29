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
MAX_DOUBLINGS = 4
NEW = "the subject of the user's messages in this topic"
KEPT = "copy “{title}”, or, only if the user's messages left that subject, their new subject"
ASK = (
    "[sha app. One line, no tool call.\nTITLE: {what}, at most 6 words, in their language, no quotes, no full stop. "
    "{same}Never an option that sha offered.]"
)
SAME = "A new part of the same work is the same subject. "
TITLE = re.compile(r"^\W*TITLE\W*[:\-]\s*", re.I)


def ask(title: str = "") -> str:
    return ASK.format(what=KEPT.format(title=neutralise(title)) if title else NEW, same=SAME if title else "")


def requests_between_asks(asked: int) -> int:
    """The requests of a titled topic between two asks: twice as many after each ask, so an old topic is asked
    rarely."""
    return REQUESTS_BETWEEN_ASKS << min(asked, MAX_DOUBLINGS)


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
