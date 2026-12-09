# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""The memory is gone (SPEC §3.5.39-42: About me instead). Each account's facts (`memory.json`) go, with each
topic's memory entry (`topics` in `context.json`) and the trust set for memory cards in Security. Deleted, not
exported: the person's call."""

from __future__ import annotations

MEMORY = "memory.json"
CONTEXT = "context.json"
SECURITY = "security.json"
CARDS = ("memory", "forget")  # the memory cards' Security destinations


def _accounts(vault):
    root = vault.root / "accounts"
    return [p for p in sorted(root.iterdir()) if p.is_dir()] if root.exists() else []


def _read(vault, path):
    data = vault.read_json(path, None) if path.exists() else None
    return data if isinstance(data, dict) else None


def _old(vault, d) -> bool:
    context, security = _read(vault, d / CONTEXT), _read(vault, d / SECURITY)
    dests = (security or {}).get("dests") or {}
    return (d / MEMORY).exists() or "topics" in (context or {}) or any(k in dests for k in CARDS)


def needed(vault) -> bool:
    return any(_old(vault, d) for d in _accounts(vault))


def run(vault) -> None:
    for d in _accounts(vault):
        (d / MEMORY).unlink(missing_ok=True)
        if (context := _read(vault, d / CONTEXT)) is not None and "topics" in context:
            del context["topics"]
            vault.write_json(d / CONTEXT, context)
        security = _read(vault, d / SECURITY)
        dests = (security or {}).get("dests")
        if security is not None and isinstance(dests, dict) and any(k in dests for k in CARDS):
            security["dests"] = {k: v for k, v in dests.items() if k not in CARDS}
            vault.write_json(d / SECURITY, security)
