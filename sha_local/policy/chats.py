# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Chats are user-driven (SPEC §5.2.17-23, 2026-11-27: "typing on whatsapp should always be user-driven… or any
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
WHATSAPP = (
    "async (page) => JSON.stringify({ chat: await page.evaluate((title) => { "
    + SHOWN_TEXT
    + f"const t = document.querySelector(title); return t ? shown(t) : ''; }}, {json.dumps(WHATSAPP_TITLE)}) }})"
)
UNSHOWN = r"[\x00-\x1f\x7f-\x9f\xad\u061c\u180e\u200b\u200e\u200f\u202a-\u202e\u2060-\u206f\ufeff\ufff9-\ufffb]"
NORM = (
    f"const unshown = new RegExp({json.dumps(UNSHOWN)}, 'g'); "
    "const norm = (t) => (t || '').replace(unshown, '').normalize('NFC').replace(/\\s+/g, ' ').trim().toLowerCase(); "
)

# Sites that are chats as a whole (their registrable domain), with the code that reads which chat is open.
CHAT_SITES = {"whatsapp.com": WHATSAPP}
MAX_NAME = 120

# The message box's own label names its chat too (seen in real WhatsApp Web snapshots, 2026-11-27: "Type a message
# to Haibo E", "Type a message to Meta AI"): a second reading from the page, to check the first.
BOX_START = {"whatsapp.com": "Type a message to "}
BOX_NAME = {site: re.compile(r"^\s*" + re.escape(start) + r"(.+?)\s*$", re.I) for site, start in BOX_START.items()}
BOX_GROUP = {"whatsapp.com": "group "}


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
    if not isinstance(name, str):
        return ""
    return " ".join(re.sub(UNSHOWN, "", name).split())[:MAX_NAME]


def norm(name: object) -> str:
    """A name as compared, the page's `NORM` in Python."""
    return unicodedata.normalize("NFC", clean(name)).casefold()


def named_by_box(site: str, labels: list[str]) -> str:
    """The chat the message box's own label names, or ""."""
    pattern = BOX_NAME.get(site)
    for label in labels if pattern else []:
        if m := pattern.match(label or ""):
            return clean(m.group(1))
    return ""


def box_is(site: str, box: str, name: str) -> bool:
    box, name = box.casefold(), name.casefold()
    return box in (name, BOX_GROUP.get(site, "") + name)


def resolve(site: str, header: str, labels: list[str]) -> str:
    """The chat a message goes to: the header's name (the site's reader), checked against the message box's label
    when it names one; either alone if only one reads. "" when neither does, or they disagree: then nothing is typed."""
    header, box = clean(header), named_by_box(site, labels)
    if header and box and not box_is(site, box, header):
        return ""
    return header or box
