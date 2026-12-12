# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""The one reader of recipients (SPEC §5.5): who an email or an event goes to.

`read` takes every recipient field of an action by name (To, Cc, Guests) and finds each address in it, generously:
plain addresses, `Name <address>`, quoted names (commas and all), comments, groups (`Team: a@x, b@y;`), encoded
names (`=?UTF-8?…?=`), `mailto:`, folded lines, commas, semicolons, new lines or spaces between entries, spaces
around `@` and dots, full-width forms, international domains. What it finds is strict: one `local@domain`,
lower-cased, the domain in its ASCII (`xn--`) form.

What it found is the only thing used: the gate gets it, the card shows it, the header of the email and the guests
of an event are written from it. Whatever it could not turn into an address is `unread`: never sent to, shown on
the card under "Not read", and always a card (guard.send). So there is no second reading to differ from.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from email.header import decode_header

ENCODED = re.compile(r"=\?[^?\s]+\?[bBqQ]\?[^?\s]*\?=")
LOCAL = re.compile(r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*")
LABEL = re.compile(r"(?!-)[a-z0-9-]{1,63}(?<!-)")
TLD = re.compile(r"[a-z]{2,63}|xn--[a-z0-9-]{1,59}")
MAILTO = re.compile(r"mailto:", re.I)
SEPARATORS = ",;"
INVISIBLE = dict.fromkeys(map(ord, "​‌‍⁠﻿­"))  # zero-width marks: no meaning here


@dataclass(frozen=True)
class Found:
    field: str
    name: str
    address: str


@dataclass(frozen=True)
class Recipients:
    found: tuple[Found, ...]
    unread: tuple[str, ...]

    @property
    def addresses(self) -> tuple[str, ...]:
        return tuple(f.address for f in self.found)

    def of(self, field: str) -> tuple[Found, ...]:
        return tuple(f for f in self.found if f.field == field)


def address(text: str) -> str:
    """`text` as one strict address (lower-cased, the domain in ASCII), or "" if it isn't one."""
    text = MAILTO.sub("", "".join(text.split()), count=1)
    if text.count("@") != 1:
        return ""
    local, domain = text.split("@")
    if len(local) > 64 or not LOCAL.fullmatch(local):
        return ""
    try:
        ascii_domain = domain.rstrip(".").encode("idna").decode("ascii").lower()
    except UnicodeError:
        return ""
    labels = ascii_domain.split(".")
    if len(labels) < 2 or len(ascii_domain) > 253 or not all(LABEL.fullmatch(lab) for lab in labels):
        return ""
    if not TLD.fullmatch(labels[-1]):
        return ""
    return f"{local.lower()}@{ascii_domain}"


def _decoded(text: str) -> str:
    """Encoded names (RFC 2047) as their text; one that doesn't decode stays as it was."""

    def one(m: re.Match) -> str:
        try:
            return "".join(
                p.decode(c or "utf-8", "replace") if isinstance(p, bytes) else p for p, c in decode_header(m[0])
            )
        except (LookupError, ValueError):
            return m[0]

    return ENCODED.sub(one, text)


def _tokens(text: str) -> list[tuple[str, str]]:
    """(kind, text): quoted, angle, comment, word, sep, colon. A quote, bracket or comment left open runs to the end."""
    out: list[tuple[str, str]] = []
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c.isspace():
            i += 1
        elif c in SEPARATORS:
            out.append(("sep", c))
            i += 1
        elif c == ":":
            out.append(("colon", c))
            i += 1
        elif c == '"':
            j, buf = i + 1, []
            while j < n and text[j] != '"':
                if text[j] == "\\" and j + 1 < n:
                    j += 1
                buf.append(text[j])
                j += 1
            out.append(("quoted", "".join(buf)))
            i = j + 1
        elif c == "<":
            j = text.find(">", i + 1)
            j = n if j < 0 else j
            out.append(("angle", text[i + 1 : j]))
            i = j + 1
        elif c == "(":
            depth, j = 1, i + 1
            while j < n and depth:
                if text[j] == "\\":
                    j += 1
                elif text[j] == "(":
                    depth += 1
                elif text[j] == ")":
                    depth -= 1
                j += 1
            out.append(("comment", text[i + 1 : j - 1] if depth == 0 else text[i + 1 :]))
            i = j
        else:
            j = i
            while j < n and not text[j].isspace() and text[j] not in SEPARATORS + ':"<(':
                j += 1
            if text[i : i + 6].lower() == "mailto" and text[j : j + 1] == ":":  # mailto: keeps its colon
                j += 1
                while j < n and not text[j].isspace() and text[j] not in SEPARATORS + '"<(':
                    j += 1
            out.append(("word", text[i:j]))
            i = j
    return out


def _joined(words: list[str]) -> list[str]:
    """Words with spaces around `@` and dots put back together: `bob @ x . com` is one address. Words that join
    into no address stay apart ("J. Smith")."""
    groups: list[list[str]] = []
    for w in words:
        if groups and (groups[-1][-1].endswith(("@", ".")) or w.startswith(("@", "."))):
            groups[-1].append(w)
        else:
            groups.append([w])
    out: list[str] = []
    for g in groups:
        out += ["".join(g)] if "@" in "".join(g) else g
    return out


def _entry(field: str, tokens: list[tuple[str, str]], found: list[Found], unread: list[str]) -> None:
    """One entry, between separators: names, angles, words and comments."""
    names: list[str] = []  # name parts waiting for the address they name

    def name_part(text: str) -> None:
        if "@" in text:  # looks like an address, but it is a name: never sent to, always shown
            unread.append(text)
        elif text.strip():
            names.append(" ".join(text.split()))

    words: list[str] = []

    def flush_words() -> None:
        joined = _joined(words)
        words.clear()
        hits = [address(w) for w in joined]
        if not any(hits):
            for w in joined:
                name_part(w)
            return
        if sum(map(bool, hits)) > 1:  # several addresses: a word between them names none of them
            for w, a in zip(joined, hits, strict=True):
                if a:
                    found.append(Found(field, "", a))
                else:
                    unread.append(w)
            return
        for w, a in zip(joined, hits, strict=True):
            if a:
                found.append(Found(field, " ".join(names), a))
                names.clear()
            else:
                name_part(w)
        if names:  # words after the last address: not a name of anything
            unread.append(" ".join(names))
            names.clear()

    for kind, text in tokens:
        if kind == "word":
            words.append(text)
            continue
        if kind in ("quoted", "angle"):
            for w in _joined(words):
                name_part(w)
            words.clear()
        if kind == "quoted":
            name_part(text)
        elif kind == "angle":
            a = address(text)
            if a:
                found.append(Found(field, " ".join(names), a))
            elif text.strip():
                unread.append(f"<{text}>")
            names.clear()
        elif kind == "comment" and "@" in text:
            unread.append(f"({text})")
    if words:
        flush_words()
    if names:
        unread.append(" ".join(names))


def read(fields: dict[str, str]) -> Recipients:
    """Every address in every recipient field, and every piece of text that is not one."""
    found: list[Found] = []
    unread: list[str] = []
    for field, raw in fields.items():
        text = unicodedata.normalize("NFKC", _decoded(raw or "")).translate(INVISIBLE)
        text = re.sub(r"[\r\n]+", ",", re.sub(r"\r?\n[ \t]+", " ", text))  # a folded line goes on; a new line separates
        entry: list[tuple[str, str]] = []
        for kind, value in [*_tokens(text), ("sep", ",")]:
            if kind == "sep":
                _entry(field, entry, found, unread)
                entry = []
            elif kind == "colon":  # a group's name ("Team:"): its members follow
                for k, v in entry:
                    if "@" in v or k == "angle":
                        unread.append(v)
                entry = []
            else:
                entry.append((kind, value))
    seen: set[str] = set()
    unique = []
    for f in found:
        if f.address not in seen:
            seen.add(f.address)
            unique.append(f)
    return Recipients(tuple(unique), tuple(u for u in unread if u.strip()))


PLAIN_NAME = re.compile(r"[^\W_](?:[\w' -]*[^\W_])?")


def render(found: tuple[Found, ...] | list[Found]) -> str:
    """Found recipients as card text that `read` reads back to the same."""

    def one(f: Found) -> str:
        if not f.name:
            return f.address
        if PLAIN_NAME.fullmatch(f.name) and "  " not in f.name:
            return f"{f.name} <{f.address}>"
        return '"' + f.name.replace("\\", "\\\\").replace('"', '\\"') + f'" <{f.address}>'

    return ", ".join(one(f) for f in found)
