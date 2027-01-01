# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""The harness's own markers, kept out of what pages, emails and messages say.

A few shapes come from sha itself: the tags of the system prompts and of <preferences>, a background check's header,
a request's record and notes, an added skill, sha's own lines ("[sha: …]": a reply not sent, a result the run
never got, a sub-task's first line; "[sha check]", "[sha app, …"). Text from outside (a page, an email, a
WhatsApp chat, a search result) could carry the same words and pass as them. Every tool result goes through
`neutralise` (in `Registry.call`), which rewrites each marker it carries so it no longer has that shape: quoted text
stays readable, and the real markers, written by the harness outside tool results, are the only ones there are.
The screen tags of an answer of a voice topic (`SCREEN`) are the assistant's own words, so they are no marker.
"""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path

# Each: a pattern for the marker, however it's spaced or cased, and what it becomes.
PROMPTS = (Path(__file__).parent / "prompts").glob("*.md")
SCREEN = "screen"
PROMPT_TAGS = sorted(
    {*(t for p in PROMPTS for t in re.findall(r"</?([a-z_-]+)>", p.read_text())), "preferences"} - {SCREEN}
)

UNKNOWN_LETTER = "\u00f8"
OPENED = r"\[\s*[^\w\s]{0,4}\s*"
QUOTED = "(quoted text) "


def _letters(words: str) -> str:
    """The pattern of a marker's words, each letter also as a letter of another script that nothing here maps."""
    return re.sub(r"[a-z]", lambda m: f"[{m.group()}{UNKNOWN_LETTER}]", re.escape(words)).replace(r"\ ", r"\s+")


_MARKERS = [
    *((re.compile(rf"<\s*(/?)\s*{_letters(tag)}\b[^<>]*>", re.I), rf"‹\1{tag}›", len(tag) // 3) for tag in PROMPT_TAGS),
    (re.compile(rf"{OPENED}(?P<kept>{_letters('this topic woke up')})", re.I), QUOTED, 5),
    (re.compile(rf"{OPENED}(?P<kept>{_letters('sha')}(?![\w-]))", re.I), QUOTED, 1),
]
STORED = (
    (
        re.compile(
            rf"{OPENED}(?P<kept>{_letters('topic')}\s+\d|(?:{_letters('user')}|{_letters('sha')})\s+"
            rf"{_letters('message')}\b|{_letters('tool')}\s+(?:{_letters('call')}|{_letters('result')})\b"
            rf"|{_letters('thinking')}\b)",
            re.I,
        ),
        QUOTED,
        2,
    ),
)


# Look-alikes a model reads as the marker's letters: control, format, combining and other invisible characters
# dropped, compatibility forms and accents folded (NFKD, one character at a time), the letters of other scripts that
# look Latin, and the brackets and angle signs of any kind. A cased letter that nothing maps stands for any letter,
# for a third of a marker's letters at most.
_DROPPED = {"Cc", "Cf", "Mn", "Me", "Co", "Cn"}
_KEPT_CONTROLS = set("\t\n\r\x0b\x0c")
_INVISIBLE = set("\u115f\u1160\u3164\uffa0")
_LOOKALIKE = str.maketrans(
    "аеорсуххіјѕԁһкмнтвАЕОРСУХІЈЅКМНТВαεορτυνικΑΕΟΡΤΥΝΙΚΜΗΒᴀʙᴄᴅᴇɢʜɪᴊᴋʟᴍɴᴏᴘʀꜱᴛᴜᴠᴡʏᴢ"
    "ɑɐɒհիքզսՏႽꮪꮋꭺᎪᏚᎻ"
    "⟦〚【〔〖〘⁅❲❨❪⦋⦍⦏⦗⟨〈〈❬❮⟪《«‹ᐸ⟧〛】〕〗〙⁆❳❩❫⦌⦎⦐⦘⟩〉〉❭❯⟫》»›ᐳ",
    "aeopcyxxijsdhkmhtbAEOPCYXIJSKMHTBaeoptuvikAEOPTYNIKMHBabcdeghijklmnoprstuvwyz"
    "aaahhpqsSSSHAASH"
    "[[[[[[[[[[[[[[<<<<<<<<<<]]]]]]]]]]]]]]>>>>>>>>>>",
)
_CASED = {"Ll", "Lu", "Lt"}


def _reads_as(ch: str) -> str:
    category = unicodedata.category(ch)
    name = unicodedata.name(ch, "")
    if category == "Ps" or name.endswith(("LESS-THAN SIGN", "LEFT ARROWHEAD")):
        return "<" if "ANGLE" in name or category != "Ps" else "["
    if category == "Pe" or name.endswith(("GREATER-THAN SIGN", "RIGHT ARROWHEAD")):
        return ">" if "ANGLE" in name or category != "Pe" else "]"
    if category == "Lm":
        return "'"
    return UNKNOWN_LETTER if category in _CASED else ch


def _shadow(text: str) -> tuple[str, list[int]]:
    """The text as its marker letters read, and for each of its characters, where it came from in `text`."""
    out: list[str] = []
    origin: list[int] = []
    for i, ch in enumerate(text):
        if ord(ch) < 127 and (ch >= " " or ch in _KEPT_CONTROLS):
            out.append(ch)
            origin.append(i)
            continue
        if ch in _INVISIBLE or unicodedata.category(ch) in _DROPPED:
            continue
        folded = "".join(c for c in unicodedata.normalize("NFKD", ch) if unicodedata.category(c) not in _DROPPED)
        folded = "".join(c if ord(c) < 128 else _reads_as(c) for c in folded.translate(_LOOKALIKE))
        out.append(folded)
        origin.extend([i] * len(folded))
    return "".join(out), origin


def neutralise(text: str, more: tuple = ()) -> str:
    """Every marker the text carries, however it's written, rewritten where it stands; the rest left as it is.
    `more`: other shapes for this text, as STORED for stored text that the topic tools label."""
    shadow, origin = _shadow(text)
    spans: list[tuple[int, int, str]] = []
    for pattern, replacement, unknown_letters in [*_MARKERS, *more]:
        for m in pattern.finditer(shadow):
            end = m.start("kept") if "kept" in pattern.groupindex else m.end()
            if end > m.start() and m.group().count(UNKNOWN_LETTER) <= unknown_letters:
                spans.append((origin[m.start()], origin[end - 1] + 1, m.expand(replacement)))
    rewritten_from = len(text)
    for start, end, new in sorted(spans, reverse=True):
        if end <= rewritten_from:
            text = text[:start] + new + text[end:]
            rewritten_from = start
    return text
