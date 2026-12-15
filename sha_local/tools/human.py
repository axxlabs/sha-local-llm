# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Human pace in the browser (SPEC §3.4.77-81).

Before a click the mouse moves to the element in steps, with a bend and short pauses. This is fixed harness code
run through `browser_run_code_unsafe` (a tool the model can't call, SPEC §5.2). Only validated values go into it: an
element reference that looks like one and numbers made here.
"""

from __future__ import annotations

import json
import random
import re

import mcp.types as mt

REF = re.compile(r"(?:f[0-9]+)?e[0-9]+")
REF_FORM = "the id after ref= in the page's snapshot"


def is_ref(value) -> bool:
    return isinstance(value, str) and bool(REF.fullmatch(value))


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


def ran(r: mt.CallToolResult) -> bool:
    """Whether harness code ran without error. Its result is never passed on: it echoes the code, typed text too."""
    text = "\n".join(c.text for c in r.content if isinstance(c, mt.TextContent))
    return not r.isError and "### Result" in text and "### Error" not in text
