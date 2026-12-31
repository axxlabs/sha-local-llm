# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""A chat message sent in one piece: the whole text pasted into the message box, then the site's
Send button clicked. No Enter key, for a new line or to send: on WhatsApp Web Enter sends or makes a new line by the
person's own setting, so a message typed key by key went as one message per line (seen 2026-12-08).

The text goes in as one synthetic `paste` event; nothing else puts text in. A box that holds a draft is emptied
first, under the confirmed header. The page's header must name the confirmed chat at the paste and again at the
click, in the same run. After the click the code waits for the box to empty; it never reads the chat's messages.
Fixed code, run through `browser_run_code_unsafe` (a tool the model can't call): only the text and the chat's
name, as JSON string literals, go in. Used by `browser_type` into a chat's message box; `whatsapp_send` has its own
steps (tools/whatsapp_page.py) and shares the Send icons and the line breaks.
"""

from __future__ import annotations

import json
import re

from ..policy import chats
from . import human

WAIT_MS = 30000  # for the message box, a draft to go, the Send button after the paste, the empty box after the click
WAIT = f"{WAIT_MS // 1000} seconds"
TIMEOUT = 300  # seconds for the code, more than the waits inside it
SEND_ICONS = {"whatsapp.com": ("ic-send-filled", "wds-ic-ai-send-filled")}
HEADERS = {"whatsapp.com": chats.WHATSAPP_TITLE}

POLL_MS = 80
LINE_BREAKS = re.compile(r"\r\n|\r| | ")


def handles(site: str) -> bool:
    """Whether a message typed on `site` is sent by this code."""
    return site in SEND_ICONS


def normalise(text: str) -> str:
    """One kind of line break: `\\n`."""
    return LINE_BREAKS.sub("\n", text)


def code(site: str, box: str, text: str, chat: str) -> str:
    """Paste `text` into the message box `box` (a Playwright locator expression made by the harness) of the chat
    whose confirmed name is `chat`, and click the site's Send button: the button by the box that holds one of the
    site's own Send icons. Returns JSON: {clicked: true} once the box is empty after the click; {maybe: true} when
    the page stopped at the click or after it; else {error}: nothing was sent, with `length` (of the draft that
    stayed, or of what the box still held after the click), `header` (the name the page showed in place of `chat`) or
    `page` (what the box and the buttons by it had, no text)."""
    if site not in SEND_ICONS:
        raise ValueError("no Send button known for this site")
    literal = json.dumps(json.dumps(normalise(text)))
    return (
        "async (page) => { "
        f"const text = JSON.parse({literal}); const chat = JSON.parse({json.dumps(json.dumps(chat))}); "
        + chats.NORM
        + human.MOVE
        + f"const box = {box}; "
        f"await box.waitFor({{ timeout: {WAIT_MS} }}).catch(() => {{}}); "
        "if (!(await box.count())) return JSON.stringify({ error: 'no message box' }); "
        f"const header = () => page.evaluate((title) => {{ {chats.SHOWN_TEXT}"
        f"const t = document.querySelector(title); return t ? shown(t) : ''; }}, {json.dumps(HEADERS[site])}); "
        "const other = async (step) => { const now = await header(); "
        "return norm(now) === norm(chat) ? null "
        ": JSON.stringify({ error: 'other chat at the ' + step, header: now }); }; "
        "const held = () => box.evaluate((el) => el.textContent.trim().length + el.querySelectorAll('img').length); "
        "const clear = async () => { await box.focus(); await page.keyboard.press('ControlOrMeta+A'); "
        "await page.keyboard.press('Backspace'); }; "
        f"const emptied = async () => {{ let left = await held(); for (const until = Date.now() + {WAIT_MS}; "
        f"left && Date.now() < until; left = await held()) await page.waitForTimeout({POLL_MS}); return left; }}; "
        "let clicking = false; try { "
        "await move(box); await box.click({ timeout: 5000 }); await pause(40, 120); "
        "let not = await other('paste'); if (not) return not; "
        "if (await held()) { await clear(); const draft = await emptied(); "
        "if (draft) return JSON.stringify({ error: 'draft stays', length: draft }); "
        "not = await other('paste'); if (not) return not; } "
        "await box.evaluate((el, t) => { el.focus(); const data = new DataTransfer(); "
        "data.setData('text/plain', t); el.dispatchEvent(new ClipboardEvent('paste', "
        "{ clipboardData: data, bubbles: true, cancelable: true })); }, text); "
        "const send = box.locator('xpath=ancestor::footer[1]').locator('button').filter({ has: page.locator("
        f"'svg title', {{ hasText: /^({'|'.join(SEND_ICONS[site])})$/ }}) }}).last(); "
        f"await send.waitFor({{ state: 'visible', timeout: {WAIT_MS} }}).catch(() => null); "
        "if (!(await send.count())) { "
        "const had = await box.evaluate((el) => { "
        "const by = Array.from((el.closest('footer') || el).querySelectorAll('button')); "
        "return { text: el.textContent.length > 0, buttons: by.length, "
        "icons: by.flatMap((b) => Array.from(b.querySelectorAll('svg title'), (t) => t.textContent)) }; }); "
        "await clear(); return JSON.stringify({ error: 'no send button', page: had }); } "
        "await pause(40, 120); await move(send); "
        "not = await other('click'); if (not) return not; "
        "clicking = true; await send.click({ timeout: 5000 }).catch(() => {}); "
        "const left = await emptied(); "
        "if (!left) return JSON.stringify({ clicked: true }); "
        "await clear(); return JSON.stringify({ error: 'still in the box', length: left }); "
        "} catch (e) { return JSON.stringify(clicking ? { maybe: true } : { error: 'stopped' }); } }"
    )


def ref_box(ref: str) -> str:
    """The box as a locator expression, from a snapshot reference checked here."""
    if not human.is_ref(ref):
        raise ValueError("not an element reference")
    return f"page.locator({json.dumps(f'aria-ref={ref}')})"


WHY = {
    "no send button": f"no Send button showed next to the message box in {WAIT}; nothing was sent",
    "no message box": f"no message box showed in {WAIT}; nothing was sent",
    "draft stays": f"the message box still held a draft {WAIT} after the code emptied it; nothing was sent",
    "other chat at the paste": "the header showed another chat before the paste; nothing was sent",
    "other chat at the click": "the header showed another chat before the click on Send; nothing was sent, and the "
    "text can be a draft in the first chat",
    "stopped": "the page stopped before the click on Send; nothing was sent",
    "still in the box": f"the message box still held the text {WAIT} after the click on Send, so the message was not "
    "sent; the code emptied the box",
}
AGAIN = ("no message box", "draft stays", "other chat at the paste", "stopped")  # a second call is right
MAYBE = "The page stopped at the click on Send, so the message was sent or was not sent."


def had(sent: dict) -> str:
    """What the page had when no Send button was found, for the log: counts and the site's icon names, no text."""
    page = sent.get("page") or {}
    return (
        f"box holds text {bool(page.get('text'))}, buttons by the box {page.get('buttons')}, "
        f"their icons {','.join(map(str, page.get('icons') or [])) or 'none'}"
    )


def why(error: str) -> str:
    """The code's error, said for the model."""
    return WHY.get(error, error)
