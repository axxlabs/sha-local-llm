# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Trusted sites become Security's trusted cards (SPEC §5.7, 2026-11-30): a site the person trusted was trusted to
open and to type on without asking, so each becomes "browse: site" and "type: site", trusted. `trusted.json` goes."""

from __future__ import annotations

OLD, NEW = "trusted.json", "security.json"


def _accounts(vault):
    root = vault.root / "accounts"
    return [p for p in sorted(root.iterdir()) if (p / OLD).exists()] if root.exists() else []


def needed(vault) -> bool:
    return bool(_accounts(vault))


def run(vault) -> None:
    for d in _accounts(vault):
        old = vault.read_json(d / OLD, None)
        sites = [s for s in (old or {}).get("sites", []) if isinstance(s, str) and s]
        new = vault.read_json(d / NEW, None) if (d / NEW).exists() else None
        keys = dict((new or {}).get("keys", {}))
        for site in sites:
            for kind in ("open", "type"):
                key = f"{kind}:{site}"
                keys[key] = {"n": 0, "last": 0, **keys.get(key, {}), "trusted": True}
        vault.write_json(d / NEW, {"keys": keys})
        (d / OLD).unlink(missing_ok=True)
