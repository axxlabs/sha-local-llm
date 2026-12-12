# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Security by destination (SPEC §5.7, 2026-11-30): one row per site, person or kind of change, with a trust
level, instead of one per kind of card. A site trusted to type is "write", trusted only to open "read"; a
trusted chat or address "message"; anything else trusted "allow". Counts add up per destination."""

from __future__ import annotations

FILE = "security.json"


def _accounts(vault):
    root = vault.root / "accounts"
    if not root.exists():
        return []
    return [
        p for p in sorted(root.iterdir()) if (p / FILE).exists() and "keys" in (vault.read_json(p / FILE, {}) or {})
    ]


def _places(key: str) -> list[tuple[str, str]]:
    kind, _, rest = key.partition(":")
    if kind == "open":
        return [(f"site:{rest}", "read")]
    if kind in ("type", "other"):
        return [(f"site:{rest}", "write")]
    if kind == "message":
        return [(f"chat:{rest}", "message")]
    if kind in ("email", "draft"):
        return [(f"email:{a}", "message") for a in rest.split(",") if a]
    if kind == "search":
        return [("search", "allow")]
    dest = {"calendar_change": "calendar"}.get(kind, kind)
    return [(dest, "allow")] + [(f"email:{a}", "message") for a in rest.split(",") if a]


RANK = {"ask": 0, "read": 1, "allow": 1, "message": 1, "write": 2}


def needed(vault) -> bool:
    return bool(_accounts(vault))


def run(vault) -> None:
    for d in _accounts(vault):
        keys = (vault.read_json(d / FILE, {}) or {}).get("keys", {})
        dests: dict = {}
        for key, v in keys.items():
            if not isinstance(v, dict):
                continue
            for dest, level in _places(key):
                e = dests.setdefault(dest, {"n": 0, "last": 0, "level": "ask"})
                e["n"] += int(v.get("n", 0))
                e["last"] = max(e["last"], int(v.get("last", 0)))
                if v.get("trusted") and RANK[level] > RANK[e["level"]]:
                    e["level"] = level
        vault.write_json(d / FILE, {"dests": dests})
