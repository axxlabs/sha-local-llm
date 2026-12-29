# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Chats are user-driven (2026-11-27: "typing on whatsapp should always be user-driven… or any
other chat too"; then: "'always allow' not available to enable free messaging to a given person").

A message typed into a chat, on any site, is a card: its "Always allow for this task", and Security's trusted tick,
cover only the chat the page named (no chat named, never skipped). On a chat site (WhatsApp Web), everything else typed
there is a card every time, its search box included, with no tick. The card names the chat the
message goes to, read from the page by the harness, never from the model: on a chat site by the site's own reader
below (fixed code, run through `browser_run_code_unsafe`); elsewhere the card names the site only. On a chat site,
a message whose chat can't be read isn't typed at all.
"""

from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path

WHATSAPP_TITLE = '#main header [data-testid="conversation-info-header-chat-title"]'
SHOWN_TEXT = (
    "const shown = (el, skip, sep = '') => { let s = ''; "
    "const w = document.createTreeWalker(el, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT, { acceptNode: (n) => "
    "n.namespaceURI === 'http://www.w3.org/2000/svg' || (skip && n.nodeType === 1 && n.matches(skip)) "
    "? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT }); "
    "for (let n = w.nextNode(); n; n = w.nextNode()) "
    "s += n.nodeType === 3 ? n.textContent + sep : n.tagName === 'IMG' ? n.getAttribute('alt') || '' "
    ": n.tagName === 'DIV' || n.tagName === 'BR' ? ' ' : ''; return s; }; "
)
LOCALES = (
    "Array.from(new Set(Array.from(document.querySelectorAll('script[src*=\"/l/\"]'), "
    "(s) => (s.src.match(/\\/l\\/([A-Za-z]+_[A-Za-z]+)-/) || [])[1]).filter(Boolean)))"
)
WHATSAPP = (
    "async (page) => JSON.stringify(await page.evaluate((title) => { "
    + SHOWN_TEXT
    + "const t = document.querySelector(title); "
    + f"return {{ chat: t ? shown(t) : '', locales: {LOCALES} }}; }}, {json.dumps(WHATSAPP_TITLE)}))"
)
UNSHOWN = r"[\x00-\x1f\x7f-\x9f\xad\u061c\u180e\u200b\u200e\u200f\u202a-\u202e\u2060-\u206f\ufeff\ufff9-\ufffb]"
QUOTES = {"'": "‘’‛ʼ", '"': "“”„‟"}
VARIATION_SELECTORS = "\ufe0e\ufe0f"
FOLD_QUOTES = str.maketrans(
    {mark: same for same, marks in QUOTES.items() for mark in marks} | dict.fromkeys(VARIATION_SELECTORS, "")
)
NORM = (
    f"const unshown = new RegExp({json.dumps(UNSHOWN)}, 'g'); const QUOTES = {json.dumps(QUOTES)}; "
    "const norm = (t) => Object.entries(QUOTES).reduce((s, [same, marks]) => s.replace(new RegExp('[' + marks + ']', "
    "'g'), same), (t || '').replace(unshown, '').replace(/[\\ufe0e\\ufe0f]/g, '').normalize('NFC'))"
    ".replace(/\\s+/g, ' ').trim().toLowerCase(); "
    "const plain = (t) => (t || '').replace(unshown, '').replace(/\\s+/g, ' ').trim(); "
)

# Sites that are chats as a whole (their registrable domain), with the code that reads which chat is open.
CHAT_SITES = {"whatsapp.com": WHATSAPP}
MAX_NAME = 120

# WhatsApp Web's own words for each of its languages, taken from its code by scripts/whatsapp-names.py
LABELS = json.loads(Path(__file__).with_name("whatsapp_labels.json").read_text(encoding="utf-8"))
UNKNOWN_LANGUAGE = (
    "WhatsApp Web is in a language sha has no words for ({language}), so its chats can't be checked. Nothing was done."
)


def is_chat_site(site: str) -> bool:
    return site in CHAT_SITES


def reader(site: str) -> str:
    """The fixed code that reads which chat is open on a chat site, or "" elsewhere (the card names the site
    only)."""
    return CHAT_SITES.get(site, "")


def named(found: dict) -> str:
    """The name of the chat a reader found."""
    return clean(found.get("chat"))


def anyone(site: str) -> bool:
    """A message box on a site that isn't a chat site (a shop's help chat, 2026-12-01 evri.com): the page names
    no one, so its tick and trust are for anyone on that site."""
    return bool(site) and not is_chat_site(site)


# A public post's destination: everyone who sees the person's profile there; a Security row of its own
PUBLIC = "Public posts"
ANYONE = "*"  # a chat key's name for "anyone on the site"


def user_driven(kind: str, site: str, what: str = "") -> bool:
    """A message typed on a site (its "always" and trust are per chat, guard.allow_key), or any typing on a chat
    site but in its search box (never skipped)."""
    return bool(site) and (kind == "send" or (kind == "type" and what != "search_box" and is_chat_site(site)))


def clean(name: object) -> str:
    """A chat's name as the page gave it, on one line, without control and direction marks, short."""
    return plain(name)[:MAX_NAME]


def norm(name: object) -> str:
    """A name as compared, the page's `NORM` in Python: typographic apostrophes and quote marks as straight ones."""
    return unicodedata.normalize("NFC", clean(name)).translate(FOLD_QUOTES).casefold()


def words(found: dict) -> dict | None:
    """WhatsApp Web's words in the language its page loaded, or None for a language without words here."""
    locales = found.get("locales") if isinstance(found, dict) else None
    return LABELS.get(locales[0]) if isinstance(locales, list) and len(locales) == 1 else None


def language(found: dict) -> str:
    locales = found.get("locales") if isinstance(found, dict) else None
    return ", ".join(str(x) for x in locales) if isinstance(locales, list) and locales else "none found"


def plain(text: object) -> str:
    return " ".join(re.sub(UNSHOWN, "", text).split()) if isinstance(text, str) else ""


def template(text: str, field: str) -> str:
    """A pattern for one of WhatsApp Web's sentences, the value of `field` its one group."""
    before, after = plain(text).split("{" + field + "}")
    return "^" + re.escape(before) + "(.+?)" + re.escape(after) + "$"


def box_patterns(page_words: dict) -> list[str]:
    return [template(page_words[k], "chatName") for k in ("group", "person")]


def box_names(page_words: dict, label: str) -> list[str]:
    """The names the message box's label gives the chat, as a group's and as a person's."""
    found = (re.match(p, plain(label), re.I) for p in box_patterns(page_words))
    return [clean(m.group(1)) for m in found if m]


def box_kind(page_words: dict, label: str) -> str:
    """ "group" or "person" by the message box's label; "" when the label doesn't tell."""
    group, person = (bool(re.match(p, plain(label), re.I)) for p in box_patterns(page_words))
    if group and page_words["group"] != page_words["person"]:
        return "group"
    return "person" if person and not group else ""


def box_is(names: list[str], name: str) -> bool:
    return norm(name) in {norm(n) for n in names}


def resolve(found: dict, box_labels: list[str]) -> str:
    """The chat a message goes to: the header's name (the site's reader), checked against the message box's label
    when it names one; either alone if only one reads. "" when neither does, they disagree, or the page's language
    has no words here: then nothing is typed."""
    found_words, header = words(found), named(found)
    if found_words is None:
        return ""
    names = [n for label in box_labels for n in box_names(found_words, label)]
    if header and names and not box_is(names, header):
        return ""
    return header or (names[0] if names else "")
