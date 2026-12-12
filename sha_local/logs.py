# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Logging a failure without its message.

An exception's text can hold what the person asked for: an HTTP error names the address it fetched (a search, a
mail id). The journal isn't encrypted, and on a release install others in `adm` or `wheel` can read it. So a
failure is logged as its type and where it happened, never its message or values.
"""

from __future__ import annotations

import logging
import sys
import traceback


def failed(log: logging.Logger, what: str, *args: object) -> None:
    """Call in an `except` block, as `log.exception` would be."""
    kind, _, tb = sys.exc_info()
    name = kind.__name__ if kind else "error"
    frames = reversed(traceback.extract_tb(tb))
    where = " ← ".join(f"{f.filename.rsplit('/', 1)[-1]}:{f.lineno} {f.name}" for f in frames)
    log.error(what + ": %s at %s", *args, name, where or "?")
