# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""A chat message sent in one piece: the whole text pasted into the message box, then the site's
Send button clicked. No Enter key, for a new line or to send: on WhatsApp Web Enter sends or makes a new line by the
person's own setting, so a message typed key by key went as one message per line (seen 2026-12-08).

The box is emptied, then the text goes in as one synthetic `paste` event; nothing else puts text in. Fixed code,
run through `browser_run_code_unsafe` (a tool the model can't call): only the text, as a JSON string literal, and
harness-made values go in. Used by `whatsapp_send` and by `browser_type` into a chat's message box.
"""

from __future__ import annotations

import json
import random
import re

from ..policy import chats
from . import human

WAIT_MS = 30000  # for the message box to show, and for the Send button after the paste
SEND_ICONS = {"whatsapp.com": ("ic-send-filled", "wds-ic-ai-send-filled")}

LINE_BREAKS = re.compile(r"\r\n|\r| | ")


def handles(site: str) -> bool:
    """Whether a message typed on `site` is sent by this code."""
    return site in SEND_ICONS


def normalise(text: str) -> str:
    """One kind of line break: `\\n`."""
    return LINE_BREAKS.sub("\n", text)


def _move(target: str, rng: random.Random) -> str:
    """JS: bring the mouse to the locator `target`'s centre in steps, as a person moves it (tools/human.py)."""
    return (
        f"{{ const b = await {target}.boundingBox({{ timeout: 3000 }}).catch(() => null); "
        "if (b) { const x = b.x + b.width / 2, y = b.y + b.height / 2; "
        f"await page.mouse.move(x + b.width * {rng.uniform(-0.3, 0.3):.3f}, "
        f"y + b.height * {rng.uniform(-0.3, 0.3):.3f}, {{ steps: {rng.randint(5, 9)} }}); "
        f"await page.waitForTimeout({rng.randint(20, 60)}); "
        f"await page.mouse.move(x, y, {{ steps: {rng.randint(2, 4)} }}); "
        f"await page.waitForTimeout({rng.randint(30, 90)}); }} }} "
    )


def code(site: str, box: str, text: str, rng: random.Random | None = None) -> str:
    """Paste `text` into the message box `box` (a Playwright locator expression made by the harness) and click the
    site's Send button: the button by the box that holds one of the site's own Send icons. Returns JSON:
    {clicked: true} or {error}, with `page` (what the box
    and the buttons by it had, no text) when there is no Send button. Nothing looks for the message afterwards."""
    if site not in SEND_ICONS:
        raise ValueError("no Send button known for this site")
    rng = rng or random.Random()
    literal = json.dumps(json.dumps(normalise(text)))
    return (
        "async (page) => { "
        f"const text = JSON.parse({literal}); " + chats.NORM + f"const box = {box}; "
        f"await box.waitFor({{ timeout: {WAIT_MS} }}).catch(() => {{}}); "
        "if (!(await box.count())) return JSON.stringify({ error: 'no message box' }); "
        + _move("box", rng)
        + "await box.click({ timeout: 5000 }); "
        "const clear = async () => { await box.focus(); await page.keyboard.press('ControlOrMeta+A'); "
        "await page.keyboard.press('Backspace'); }; " + "await clear(); "
        f"await page.waitForTimeout({rng.randint(40, 120)}); "
        "await box.evaluate((el, t) => { el.focus(); const data = new DataTransfer(); "
        "data.setData('text/plain', t); el.dispatchEvent(new ClipboardEvent('paste', "
        "{ clipboardData: data, bubbles: true, cancelable: true })); }, text); "
        # The Send button shows once the box has text: waited for
        "const send = box.locator('xpath=ancestor::footer[1]').locator('button').filter({ has: page.locator("
        f"'svg title', {{ hasText: /^({'|'.join(SEND_ICONS[site])})$/ }}) }}).last(); "
        f"await send.waitFor({{ state: 'visible', timeout: {WAIT_MS} }}).catch(() => null); "
        "if (!(await send.count())) { "
        "const had = await box.evaluate((el) => { "
        "const by = Array.from((el.closest('footer') || el).querySelectorAll('button')); "
        "return { text: el.textContent.length > 0, buttons: by.length, "
        "icons: by.flatMap((b) => Array.from(b.querySelectorAll('svg title'), (t) => t.textContent)) }; }); "
        "await clear(); return JSON.stringify({ error: 'no send button', page: had }); } "
        f"await page.waitForTimeout({rng.randint(40, 120)}); "
        + _move("send", rng)
        + "await send.click({ timeout: 5000 }); "
        "return JSON.stringify({ clicked: true }); }"
    )


def ref_box(ref: str) -> str:
    """The box as a locator expression, from a snapshot reference checked here."""
    if not human.is_ref(ref):
        raise ValueError("not an element reference")
    return f"page.locator({json.dumps(f'aria-ref={ref}')})"


WHY = {
    "no send button": "no Send button showed next to the message box in 30 seconds; nothing was sent",
    "no message box": "no message box showed in 30 seconds; nothing was sent",
}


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
