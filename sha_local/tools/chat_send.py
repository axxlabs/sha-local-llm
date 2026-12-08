# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""A chat message sent in one piece (SPEC §3.4.93-100): the whole text pasted into the message box, then the site's
Send button clicked. No Enter key, for a new line or to send: on WhatsApp Web Enter sends or makes a new line by the
person's own setting, so a message typed key by key went as one message per line (seen 2026-12-08).

The paste is one synthetic `paste` event holding the text. If the editor ignores it, the text goes in as one
`insertText` edit; if that fails too, nothing is sent and the box is emptied. The box is read back after each.
Fixed code, run through `browser_run_code_unsafe` (a tool the model can't call): only the text, as a JSON string
literal, and harness-made values go in. Used by `whatsapp_send` and by `browser_type` into a chat's message box.
"""

from __future__ import annotations

import json
import random
import re

# Sites whose message boxes send this way: how to find the Send button from the box `box`, and how a sent message
# is checked. Fixed code. WhatsApp Web's button carries a send icon (its label is in the person's language);
# LinkedIn's is the conversation form's submit button.
SEND_BUTTON = {
    "whatsapp.com": (
        "page.locator('#main footer').locator('button:has([data-icon=\"send\"]), "
        'button:has([data-icon="wds-ic-send-filled"]), [role="button"]:has([data-icon="send"]), '
        '[role="button"]:has([data-icon="wds-ic-send-filled"]), button[aria-label="Send"], '
        'button[aria-label="Enviar"]\').last()'
    ),
    "linkedin.com": (
        "box.locator('xpath=ancestor::form[1]').locator('button.msg-form__send-button, button.msg-form__send-btn, "
        'button[type="submit"]\').first()'
    ),
}

# WhatsApp Web: the texts of the chat's rows, to see a new one of the person's own show (tools/whatsapp.py's check).
_ROWS = (
    "const rows = () => page.evaluate(() => Array.from(document.querySelectorAll('#main [role=\"row\"]'))"
    ".map((r) => { const t = r.querySelector('span.selectable-text'); return t ? t.innerText : ''; })); "
    "const head = norm(text).slice(0, 40); const like = (all) => all.filter((t) => norm(t).startsWith(head)); "
)
SENT_WAIT_MS = 10000  # for a sent message to show

LINE_BREAKS = re.compile(r"\r\n|\r| | ")


def handles(site: str) -> bool:
    """Whether a message typed on `site` is sent by this code."""
    return site in SEND_BUTTON


def normalise(text: str) -> str:
    """One kind of line break: `\\n`."""
    return LINE_BREAKS.sub("\n", text)


def _move(target: str, rng: random.Random) -> str:
    """JS: bring the mouse to the locator `target`'s centre in steps, as a person moves it (tools/human.py)."""
    return (
        f"{{ const b = await {target}.boundingBox({{ timeout: 3000 }}).catch(() => null); "
        "if (b) { const x = b.x + b.width / 2, y = b.y + b.height / 2; "
        f"await page.mouse.move(x + b.width * {rng.uniform(-0.3, 0.3):.3f}, "
        f"y + b.height * {rng.uniform(-0.3, 0.3):.3f}, {{ steps: {rng.randint(8, 18)} }}); "
        f"await page.waitForTimeout({rng.randint(40, 120)}); "
        f"await page.mouse.move(x, y, {{ steps: {rng.randint(4, 9)} }}); "
        f"await page.waitForTimeout({rng.randint(60, 220)}); }} }} "
    )


def code(site: str, box: str, text: str, check: str = "", rng: random.Random | None = None) -> str:
    """Paste `text` into the message box `box` (a Playwright locator expression made by the harness) and click the
    site's Send button. `check`: fixed JS run once the box is found, that may return an error. Returns JSON:
    {sent: the message as the chat shows it} or {error}."""
    if site not in SEND_BUTTON:
        raise ValueError("no Send button known for this site")
    rng = rng or random.Random()
    literal = json.dumps(json.dumps(normalise(text)))
    whatsapp = site == "whatsapp.com"
    return (
        "async (page) => { "
        f"const text = JSON.parse({literal}); "
        "const norm = (t) => (t || '').normalize('NFC').replace(/\\s+/g, ' ').trim().toLowerCase(); "
        f"const box = {box}; "
        "if (!(await box.count())) return JSON.stringify({ error: 'no message box' }); "
        + check
        + _move("box", rng)
        + "await box.click({ timeout: 5000 }); "
        "const read = () => box.evaluate((el) => (el.tagName === 'TEXTAREA' || el.tagName === 'INPUT') ? el.value "
        ": (el.innerText || el.textContent || '')); "
        "const clear = async () => { await box.focus(); await page.keyboard.press('ControlOrMeta+A'); "
        "await page.keyboard.press('Backspace'); }; "
        + (_ROWS + "const before = like(await rows()).length; " if whatsapp else "")
        + "await clear(); "
        f"await page.waitForTimeout({rng.randint(200, 500)}); "
        "await box.evaluate((el, t) => { el.focus(); const data = new DataTransfer(); "
        "data.setData('text/plain', t); el.dispatchEvent(new ClipboardEvent('paste', "
        "{ clipboardData: data, bubbles: true, cancelable: true })); }, text); "
        "await page.waitForTimeout(300); "
        "let how = 'paste'; "
        "if (norm(await read()) !== norm(text)) { how = 'insertText'; await clear(); "
        "await box.evaluate((el, t) => { el.focus(); document.execCommand('insertText', false, t); }, text); "
        "await page.waitForTimeout(300); "
        "if (norm(await read()) !== norm(text)) { await clear(); "
        "return JSON.stringify({ error: 'not typed' }); } } "
        f"const send = {SEND_BUTTON[site]}; "
        "if (!(await send.count())) { await clear(); return JSON.stringify({ error: 'no send button', how }); } "
        f"await page.waitForTimeout({rng.randint(200, 500)}); "
        + _move("send", rng)
        + "await send.click({ timeout: 5000 }); "
        f"const until = Date.now() + {SENT_WAIT_MS}; "
        + (
            "let now = like(await rows()); "
            "while (now.length <= before && Date.now() < until) { await page.waitForTimeout(500); "
            "now = like(await rows()); } "
            "return JSON.stringify({ sent: now.length > before ? now[now.length - 1] : '', how }); }"
            if whatsapp
            else "while (norm(await read()) && Date.now() < until) await page.waitForTimeout(500); "
            "return JSON.stringify({ sent: norm(await read()) ? '' : text, how }); }"
        )
    )


def ref_box(ref: str) -> str:
    """The box as a locator expression, from a snapshot reference checked here."""
    if not re.fullmatch(r"(?:f\d+)?e\d+", ref or ""):
        raise ValueError("not an element reference")
    return f"page.locator({json.dumps(f'aria-ref={ref}')})"


def shown_as_sent(shown: str, text: str) -> bool:
    """The chat shows the message: its start, white space aside."""
    shown, text = " ".join(str(shown or "").split()), " ".join(normalise(text).split())
    return bool(shown) and shown.startswith(text[:40])


WHY = {
    "not typed": "the message box took neither the paste nor the inserted text; nothing was sent",
    "no send button": "no Send button next to the message box; nothing was sent",
}


def why(error: str) -> str:
    """The code's error, said for the model."""
    return WHY.get(error, error[:120])
