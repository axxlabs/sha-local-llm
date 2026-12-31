# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Human pace in the browser.

Before a click the mouse moves to the element in steps, with a bend and short pauses. This is fixed harness code
run through `browser_run_code_unsafe` (a tool the model can't call). Only validated values go into it: an
element reference that looks like one and numbers made here.
"""

from __future__ import annotations

import json
import re

import mcp.types as mt

REF = re.compile(r"(?:f[0-9]+)?e[0-9]+")
REF_FORM = "the id after ref="


def is_ref(value) -> bool:
    return isinstance(value, str) and bool(REF.fullmatch(value))


def _locator(ref: str) -> str:
    if not is_ref(ref):
        raise ValueError("not an element reference")
    return json.dumps(f"aria-ref={ref}")


MOVE = (
    "const pause = (low, high) => page.waitForTimeout(low + Math.floor(Math.random() * (high - low))); "
    "const move = async (el) => { const part = (size) => size * (Math.random() * 0.7 - 0.35); "
    "await el.scrollIntoViewIfNeeded({ timeout: 3000 }).catch(() => {}); "
    "const b = await el.boundingBox({ timeout: 3000 }).catch(() => null); if (!b) return; "
    "const x = b.x + b.width / 2, y = b.y + b.height / 2; "
    "await page.mouse.move(x + part(b.width), y + part(b.height), { steps: 8 + Math.floor(Math.random() * 11) }); "
    "await pause(40, 120); await page.mouse.move(x, y, { steps: 4 + Math.floor(Math.random() * 6) }); "
    "await pause(60, 220); }; "
)
"""JS (inside the harness's async function): `move(el)` brings the mouse to the centre of a locator or an element,
`pause(low, high)` waits a random time between the two, in ms.

The bend is a point inside the element, never beside it: a button that shows only while the mouse is over
its row (WhatsApp's "Open message options") went away when the mouse swung 40-160 px out first, and every
click on it failed (seen 2026-11-26, editing a sent message)."""


def move_code(ref: str) -> str:
    """Move the mouse onto the element, as a person would before clicking it (the click itself is the MCP's)."""
    return f"async (page) => {{ {MOVE}await move(page.locator({_locator(ref)})); return 'ok'; }}"


def ran(r: mt.CallToolResult) -> bool:
    """Whether harness code ran without error. Its result is never passed on: it echoes the code, typed text too."""
    text = "\n".join(c.text for c in r.content if isinstance(c, mt.TextContent))
    return not r.isError and "### Result" in text and "### Error" not in text
