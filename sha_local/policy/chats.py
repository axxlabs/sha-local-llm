# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""Chats are user-driven (SPEC §5.2.17-23, 2026-11-27: "typing on whatsapp should always be user-driven… or any
other chat too"; then: "'always allow' not available to enable free messaging to a given person").

A message typed into a chat, on any site, is a card: its "Always allow for this task", and Security's trusted tick,
cover only the chat the page named (no chat named, never skipped). On a chat site (WhatsApp Web), everything else typed
there is a card every time, its search box included, with no tick. The card names the chat the
message goes to, read from the page by the harness, never from the model: on a chat site by the site's own reader
below (fixed code, run through `browser_run_code_unsafe`); elsewhere from the page's address or the message box's
label. On a chat site, a message whose chat can't be read isn't typed at all.
"""

from __future__ import annotations

import json
import re

# The open chat's name, from the conversation pane's header (`#main header`): its first `span[dir=auto]`, the title
# WhatsApp Web shows above the messages. Empty when no chat is open. Fixed code: nothing from the model goes in.
WHATSAPP = (
    "async (page) => { const h = page.locator('#main header').first(); "
    "if (!(await h.count())) return JSON.stringify({ chat: '' }); "
    "const s = h.locator('span[dir=\"auto\"]').first(); "
    "const t = (await s.count()) ? await s.innerText({ timeout: 2000 }) "
    ": (await h.innerText({ timeout: 2000 })).split('\\n')[0]; "
    "return JSON.stringify({ chat: t || '' }); }"
)

# Sites that are chats as a whole (their registrable domain), with the code that reads which chat is open.
CHAT_SITES = {"whatsapp.com": WHATSAPP}
MAX_NAME = 120

# LinkedIn's messages (2026-11-30), not a chat site: only its message boxes are. Read from the box being typed
# into (several pop-up conversations can be open at once, or the full messaging page): the nearest part of the
# page around it holding exactly one conversation title (two: several conversations, so none is read), that
# title's name, and the person's profile (/in/…) from the header's own link only, never a link among the messages
# (one of them is the person's own), since a display name anyone can take. Checked against real pages
# (2026-11-30): the thread page's `h2.msg-entity-lockup__entity-title` in `a.msg-thread__link-to-profile`; the
# pop-up's `h2.msg-overlay-bubble-header__title` around `a[href="/in/<id>/"]`. A "New message" compose has no one
# yet: "". `{ref}`: the box, a snapshot reference checked by `reader`; nothing else from the model goes in.
LINKEDIN = (
    "async (page) => { const found = await page.locator({ref}).evaluate((node) => { "
    "const TITLE = '.msg-overlay-bubble-header__title, .msg-entity-lockup__entity-title'; "
    "const STOP = '.msg-overlay-conversation-bubble, .msg-convo-wrapper, .msg-overlay-list-bubble, body'; "
    "let box = node.parentElement; "
    "while (box) { "
    "const titles = box.querySelectorAll(TITLE); "
    "if (titles.length > 1) return { chat: '' }; "
    "if (titles.length === 1) break; "
    "if (box.matches(STOP)) return { chat: '' }; "
    "box = box.parentElement; } "
    "if (!box) return { chat: '' }; "
    "const title = box.querySelector(TITLE); "
    "const name = (title.innerText || title.textContent || '').trim().split('\\n')[0].trim(); "
    "const a = box.querySelector('a.msg-thread__link-to-profile') || title.closest('a') || title.querySelector('a'); "
    "const m = a ? /\\/in\\/([^/?#]+)/.exec(a.getAttribute('href') || '') : null; "
    "return { chat: name, profile: m ? decodeURIComponent(m[1]) : '' }; "
    "}, null, { timeout: 2000 }); return JSON.stringify(found); }"
)
READERS = {"linkedin.com": LINKEDIN}  # message boxes on sites that aren't chat sites
COMPOSE = re.compile(r"^(new message|nova mensagem|nuevo mensaje|neue nachricht|nouveau message)$", re.I)
PROFILE = re.compile(r"^[A-Za-z0-9%_.-]{1,100}$")

# The message box's own label names its chat too (seen in real WhatsApp Web snapshots, 2026-11-27: "Type a message
# to Haibo E", "Type a message to Meta AI"): a second reading from the page, to check the first.
BOX_NAME = {"whatsapp.com": re.compile(r"^\s*type a message to (.+?)\s*$", re.I)}


def is_chat_site(site: str) -> bool:
    return site in CHAT_SITES


def reader(site: str, ref: str) -> str:
    """The fixed code that reads which chat a message goes to on `site`, or "" when the site has none (the card
    names the site only). `ref`: the message box, for readers that start from it."""
    if site in CHAT_SITES:
        return CHAT_SITES[site]
    if site in READERS and re.fullmatch(r"(?:f\d+)?e\d+", ref or ""):
        return READERS[site].replace("{ref}", json.dumps(f"aria-ref={ref}"))
    return ""


def named(found: dict) -> tuple[str, str]:
    """(name, profile id) of the chat a reader found; the id "" when it read none; ("", "") for a compose with no
    one in it yet."""
    name = clean(found.get("chat"))
    if not name or COMPOSE.match(name):
        return "", ""
    profile = found.get("profile")
    return name, profile if isinstance(profile, str) and PROFILE.match(profile) else ""


def anyone(site: str) -> bool:
    """A message box on a site sha has no reader for (a shop's help chat, 2026-12-01 evri.com): the page names
    no one, so its tick and trust are for anyone on that site. A chat site or a reader's site, never."""
    return bool(site) and not is_chat_site(site) and site not in READERS


# A public post's destination: everyone who sees the person's profile there; a Security row of its own
PUBLIC = "Public posts"
ANYONE = "*"  # a chat key's name for "anyone on the site"


def user_driven(kind: str, site: str, what: str = "") -> bool:
    """A message typed on a site (its "always" and trust are per chat, guard.allow_key), or any typing on a chat
    site but in its search box (never skipped)."""
    return bool(site) and (kind == "send" or (kind == "type" and what != "search_box" and is_chat_site(site)))


def clean(name: object) -> str:
    """A chat's name as the page gave it, on one line, printable, short."""
    if not isinstance(name, str):
        return ""
    return " ".join("".join(ch for ch in name if ch.isprintable()).split())[:MAX_NAME]


def named_by_box(site: str, labels: list[str]) -> str:
    """The chat the message box's own label names, or ""."""
    pattern = BOX_NAME.get(site)
    for label in labels if pattern else []:
        if m := pattern.match(label or ""):
            return clean(m.group(1))
    return ""


def resolve(site: str, header: str, labels: list[str]) -> str:
    """The chat a message goes to: the header's name (the site's reader), checked against the message box's label
    when it names one; either alone if only one reads. "" when neither does, or they disagree: then nothing is typed."""
    header, box = clean(header), named_by_box(site, labels)
    if header and box and header.casefold() != box.casefold():
        return ""
    return header or box
