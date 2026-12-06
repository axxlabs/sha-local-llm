# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""The app's topic filter (SPEC §7.4 "Filter"): which topics have a phrase, and how many of their items do,
over the person's whole history on the computer (the device keeps only days of it). Never the model's: the
person's own search, answered by code."""

from __future__ import annotations

import re
import unicodedata

from . import topics

MAX_QUERY = 1000

# JavaScript's \s (what the app's phrase splits and matches on), not Python's: the same characters both sides.
_WS = "\t\n\v\f\r \u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
_RUNS = re.compile(f"[{_WS}]+")


def fold(text: str) -> str:
    """Lower case, accents off: "Café" finds "cafe" (as the app's view.ts fold: NFKD, marks out, lower)."""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.category(ch).startswith("M")).lower()


def phrase_of(query: str) -> str:
    """The filter's phrase, as the app's find.ts phraseOf: folded, ends trimmed, each run of spaces one space."""
    return " ".join(w for w in _RUNS.split(fold(str(query or ""))) if w)


def phrase_re(phrase: str) -> re.Pattern[str] | None:
    """The phrase as a pattern over folded text: each space in it matches any run of spaces (find.ts phraseRe)."""
    if not phrase:
        return None
    return re.compile(f"[{_WS}]+".join(re.escape(w) for w in phrase.split(" ")))


def item_text(item: dict) -> str:
    """What a person reads in a chat item: a message, a ✓ line, a card's title and fields."""
    t = item.get("t")
    if t in ("msg", "act"):
        return str(item.get("text", ""))
    if t == "approval":
        fields = item.get("fields") or []
        values = " ".join(str(f.get("value", "")) for f in fields if isinstance(f, dict) and f.get("kind") != "secret")
        return f"{item.get('title', '')} {values}"
    return ""


def matches(account, query: str) -> list[dict]:
    """[{"topic", "count"}]: each topic whose title or items have the phrase, literally; `count`, its items that do.
    The app's own rule (view.ts localMatches): its answer replaces the app's, so both must agree."""
    pattern = phrase_re(phrase_of(query))
    if pattern is None:
        return []
    has = lambda text: pattern.search(fold(text)) is not None  # noqa: E731
    counts: dict[int, int] = {}
    for item in account.items():
        n = item.get("topic")
        if isinstance(n, int) and n > 0 and (text := item_text(item)) and has(text):
            counts[n] = counts.get(n, 0) + 1
    for entry in topics.all_topics(account):
        if entry["n"] not in counts and has(str(entry.get("title", ""))):
            counts[entry["n"]] = 0  # its title matches: shown, with no count
    return [{"topic": n, "count": c} for n, c in sorted(counts.items())]
