# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""The harness's own markers, kept out of what pages, emails and messages say (SPEC §9.3).

The model is told that a few shapes come from sha itself or the person: "[New message from the user while you
were working]", the <context> block and its <about_user> lines, a background check's header, a request's record
and notes, an added skill, sha's own lines ("[sha: …]": a reply not sent, the question before a cut, a sub-task's
first line; "[sha check]", "[sha app, …") and the stub of a result cut or not shown ("[result r7, …]"). Text from
outside (a page, an email, a WhatsApp chat, a search result) could carry the same words and pass as them. Every
tool result goes through `neutralise` (in `Registry.call`), which rewrites each marker it carries so it no longer
has that shape: quoted text stays readable, and the real markers, written by the harness outside tool results,
are the only ones there are.
"""

from __future__ import annotations

import re
import unicodedata

# Each: a pattern for the marker, however it's spaced or cased, and what it becomes.
_MARKERS = [
    (re.compile(r"\[\s*new\s+message\s+from\s+the\s+user", re.I), "(quoted text) new message from the user"),
    (re.compile(r"<\s*(/?)\s*context\s*>", re.I), r"‹\1context›"),
    (re.compile(r"<\s*(/?)\s*about_user\s*>", re.I), r"‹\1about_user›"),
    (re.compile(r"\[\s*this\s+topic\s+woke\s+up", re.I), "(quoted text) this topic woke up"),
    (re.compile(r"\[\s*sha['’]s\s+record", re.I), "(quoted text) sha's record"),
    (re.compile(r"\[\s*sha\s+added\s+the", re.I), "(quoted text) sha added the"),
    (re.compile(r"\[\s*sha['’]s\s+notes", re.I), "(quoted text) sha's notes"),
    (re.compile(r"\[\s*sha\s*:", re.I), "(quoted text) sha:"),
    (re.compile(r"\[\s*sha\s+(check|app)\b", re.I), r"(quoted text) sha \1"),
    (re.compile(r"\[\s*result\s+(r\d+)\s*,", re.I), r"(quoted text) result \1,"),
]


# Look-alikes a model reads as the marker's letters: invisible characters dropped, full-width and other
# compatibility forms folded (NFKC, one character at a time), and the Cyrillic and Greek letters that look Latin.
_INVISIBLE = set(
    "\u00ad\u034f\u061c\u115f\u1160\u180e\u200b\u200c\u200d\u200e\u200f\u2060\u2061\u2062\u2063\u2064\ufeff"
)
_LOOKALIKE = str.maketrans(
    "аеорсуххіјѕԁһкмнтвАЕОРСУХІЈЅКМНТВαεορτυνικΑΕΟΡΤΥΝΙΚΜΗΒ",
    "aeopcyxxijsdhkmhtbAEOPCYXIJSKMHTBaeoptuvikAEOPTYNIKMHB",
)


def _shadow(text: str) -> tuple[str, list[int]]:
    """The text as its marker letters read, and for each of its characters, where it came from in `text`."""
    out: list[str] = []
    origin: list[int] = []
    for i, ch in enumerate(text):
        if ch in _INVISIBLE:
            continue
        folded = unicodedata.normalize("NFKC", ch).translate(_LOOKALIKE) if ord(ch) > 127 else ch
        out.append(folded)
        origin.extend([i] * len(folded))
    return "".join(out), origin


def neutralise(text: str) -> str:
    """Every marker the text carries, however it's written, rewritten where it stands; the rest left as it is."""
    shadow, origin = _shadow(text)
    spans: list[tuple[int, int, str]] = []
    for pattern, replacement in _MARKERS:
        for m in pattern.finditer(shadow):
            if m.end() > m.start():
                spans.append((origin[m.start()], origin[m.end() - 1] + 1, m.expand(replacement)))
    for start, end, new in sorted(spans, reverse=True):
        text = text[:start] + new + text[end:]
    return text
