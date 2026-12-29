# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""The harness's own markers, kept out of what pages, emails and messages say.

A few shapes come from sha itself: the tags of the system prompts and of <preferences>, a background check's header,
a request's record and notes, an added skill, sha's own lines ("[sha: …]": a reply not sent, a result the run
never got, a sub-task's first line; "[sha check]", "[sha app, …"). Text from outside (a page, an email, a
WhatsApp chat, a search result) could carry the same words and pass as them. Every tool result goes through
`neutralise` (in `Registry.call`), which rewrites each marker it carries so it no longer has that shape: quoted text
stays readable, and the real markers, written by the harness outside tool results, are the only ones there are.
"""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path

# Each: a pattern for the marker, however it's spaced or cased, and what it becomes.
PROMPTS = (Path(__file__).parent / "prompts").glob("*.md")
PROMPT_TAGS = sorted({*(t for p in PROMPTS for t in re.findall(r"</?([a-z_-]+)>", p.read_text())), "preferences"})

_MARKERS = [
    *((re.compile(rf"<\s*(/?)\s*{re.escape(tag)}\b[^<>]*>", re.I), rf"‹\1{tag}›") for tag in PROMPT_TAGS),
    (re.compile(r"\[\s*this\s+topic\s+woke\s+up", re.I), "(quoted text) this topic woke up"),
    (re.compile(r"\[\s*sha['’]s\s+record", re.I), "(quoted text) sha's record"),
    (re.compile(r"\[\s*sha\s+added\s+the", re.I), "(quoted text) sha added the"),
    (re.compile(r"\[\s*sha['’]s\s+notes", re.I), "(quoted text) sha's notes"),
    (re.compile(r"\[\s*sha\s*:", re.I), "(quoted text) sha:"),
    (re.compile(r"\[\s*sha\s+(check|app)\b", re.I), r"(quoted text) sha \1"),
]
STORED = (
    (
        re.compile(r"\[\s*(topic\s+\d|(?:user|sha)\s+message\b|tool\s+(?:call|result)\b|thinking\b)", re.I),
        r"(quoted text) \1",
    ),
)


# Look-alikes a model reads as the marker's letters: format, combining and other invisible characters dropped,
# compatibility forms and accents folded (NFKD, one character at a time), and the Cyrillic, Greek and small-capital
# letters that look Latin, and the brackets that look like the markers' own.
_DROPPED = {"Cf", "Mn", "Me"}
_INVISIBLE = set("\u115f\u1160\u3164\uffa0")
_LOOKALIKE = str.maketrans(
    "аеорсуххіјѕԁһкмнтвАЕОРСУХІЈЅКМНТВαεορτυνικΑΕΟΡΤΥΝΙΚΜΗΒᴀʙᴄᴅᴇɢʜɪᴊᴋʟᴍɴᴏᴘʀꜱᴛᴜᴠᴡʏᴢ"
    "⟦〚【〔〖〘⁅❲❨❪⦋⦍⦏⦗⟨〈〈❬❮⟪《«‹⟧〛】〕〗〙⁆❳❩❫⦌⦎⦐⦘⟩〉〉❭❯⟫》»›",
    "aeopcyxxijsdhkmhtbAEOPCYXIJSKMHTBaeoptuvikAEOPTYNIKMHBabcdeghijklmnoprstuvwyz"
    "[[[[[[[[[[[[[[<<<<<<<<<]]]]]]]]]]]]]]>>>>>>>>>",
)


def _shadow(text: str) -> tuple[str, list[int]]:
    """The text as its marker letters read, and for each of its characters, where it came from in `text`."""
    out: list[str] = []
    origin: list[int] = []
    for i, ch in enumerate(text):
        if ord(ch) < 128:
            out.append(ch)
            origin.append(i)
            continue
        if ch in _INVISIBLE or unicodedata.category(ch) in _DROPPED:
            continue
        folded = "".join(c for c in unicodedata.normalize("NFKD", ch) if unicodedata.category(c) not in _DROPPED)
        folded = folded.translate(_LOOKALIKE)
        out.append(folded)
        origin.extend([i] * len(folded))
    return "".join(out), origin


def neutralise(text: str, more: tuple = ()) -> str:
    """Every marker the text carries, however it's written, rewritten where it stands; the rest left as it is.
    `more`: other shapes for this text, as STORED for stored text that the topic tools label."""
    shadow, origin = _shadow(text)
    spans: list[tuple[int, int, str]] = []
    for pattern, replacement in [*_MARKERS, *more]:
        for m in pattern.finditer(shadow):
            if m.end() > m.start():
                spans.append((origin[m.start()], origin[m.end() - 1] + 1, m.expand(replacement)))
    for start, end, new in sorted(spans, reverse=True):
        text = text[:start] + new + text[end:]
    return text
