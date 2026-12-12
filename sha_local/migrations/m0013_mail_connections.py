# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Email connections (SPEC §3.4.46-48): a `mail.json` from before several accounts held one connection on
its own; it becomes today's list, `{"connections": [it]}`. The tokens move as they are, never read for anything else.
"""

from __future__ import annotations

FILE = "mail.json"


def _files(vault):
    root = vault.root / "accounts"
    return [p / FILE for p in sorted(root.iterdir()) if (p / FILE).exists()] if root.exists() else []


def _old(data) -> bool:
    return isinstance(data, dict) and "connections" not in data and bool(data.get("refresh_token"))


def needed(vault) -> bool:
    return any(_old(vault.read_json(f, None)) for f in _files(vault))


def run(vault) -> None:
    for f in _files(vault):
        data = vault.read_json(f, None)
        if _old(data):
            vault.write_json(f, {"connections": [data]})
