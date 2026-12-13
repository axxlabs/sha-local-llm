# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Human pace in the browser (SPEC §3.4.77-81).

Before a click the mouse moves to the element in steps, with a bend and short pauses; approved typing goes one
key at a time with uneven delays. This is fixed harness code run
through `browser_run_code_unsafe` (a tool the model can't call, SPEC §5.2). Only validated values go into it: an
element reference that looks like one, numbers made here, and text as a JSON string literal.
"""

from __future__ import annotations

import json
import random
import re

import mcp.types as mt

REF = re.compile(r"^(?:f\d+)?e\d+$")  # Playwright MCP's snapshot references: e12, or f1e3 inside a frame


def is_ref(value) -> bool:
    return isinstance(value, str) and bool(REF.match(value))


def _locator(ref: str) -> str:
    if not is_ref(ref):
        raise ValueError("not an element reference")
    return json.dumps(f"aria-ref={ref}")


def move_to_element(rng: random.Random) -> str:
    """JS (inside the harness's async function, with `el` defined): bring the mouse to el's centre.

    The bend is a point inside the element, never beside it: a button that shows only while the mouse is over
    its row (WhatsApp's "Open message options") went away when the mouse swung 40-160 px out first, and every
    click on it failed (seen 2026-11-26, editing a sent message)."""
    fx, fy = rng.uniform(-0.35, 0.35), rng.uniform(-0.35, 0.35)
    return (
        "await el.scrollIntoViewIfNeeded({ timeout: 3000 }).catch(() => {}); "
        "const b = await el.boundingBox({ timeout: 3000 }).catch(() => null); "
        "if (b) { const x = b.x + b.width / 2, y = b.y + b.height / 2; "
        f"await page.mouse.move(x + b.width * {fx:.3f}, y + b.height * {fy:.3f}, {{ steps: {rng.randint(8, 18)} }}); "
        f"await page.waitForTimeout({rng.randint(40, 120)}); "
        f"await page.mouse.move(x, y, {{ steps: {rng.randint(4, 9)} }}); "
        f"await page.waitForTimeout({rng.randint(60, 220)}); }} "
    )


def move_code(ref: str, rng: random.Random | None = None) -> str:
    """Move the mouse onto the element, as a person would before clicking it (the click itself is the MCP's)."""
    rng = rng or random.Random()
    return f"async (page) => {{ const el = page.locator({_locator(ref)}); {move_to_element(rng)}return 'ok'; }}"


NEWLINES = ("Enter", "Shift+Enter")  # what a new line in the text is typed as (Shift+Enter: messaging sites)


def type_code(ref: str, text: str, submit: bool, rng: random.Random | None = None, newline: str = "Enter") -> str:
    """Click into the field and type `text` one key at a time with uneven delays; Enter after if `submit`."""
    rng = rng or random.Random()
    enter = (
        f"await page.waitForTimeout({rng.randint(150, 400)}); await page.keyboard.press('Enter'); " if submit else ""
    )
    return (
        f"async (page) => {{ const el = page.locator({_locator(ref)}); {move_to_element(rng)}"
        "await el.click({ timeout: 5000 }); await el.fill(''); "
        f"{keys_code(text, newline)}{enter}return 'ok'; }}"
    )


def keys_code(text: str, newline: str = "Enter") -> str:
    if newline not in NEWLINES:
        raise ValueError("newline")
    return (
        f"for (const ch of JSON.parse({json.dumps(json.dumps(text))})) {{ "
        f"if (ch === '\\n') await page.keyboard.press('{newline}'); else await page.keyboard.type(ch); "
        "await page.waitForTimeout(40 + Math.floor(Math.random() * 110)); } "
    )


def ran(r: mt.CallToolResult) -> bool:
    """Whether harness code ran without error. Its result is never passed on: it echoes the code, typed text too."""
    text = "\n".join(c.text for c in r.content if isinstance(c, mt.TextContent))
    return not r.isError and "### Result" in text and "### Error" not in text
