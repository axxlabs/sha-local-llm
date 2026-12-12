# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Seen (SPEC §4.1.25-28): each topic keeps how far the person saw it. A topic from before has everything up to
now marked seen, so no old topic shows a dot the day this comes in."""

from __future__ import annotations

TOPICS = "topics.json"
ACCOUNT = "account.json"


def _accounts(vault):
    root = vault.root / "accounts"
    return [p for p in sorted(root.iterdir()) if (p / TOPICS).exists()] if root.exists() else []


def needed(vault) -> bool:
    for d in _accounts(vault):
        data = vault.read_json(d / TOPICS, None) or {}
        if any("seen" not in e for e in (data.get("topics") or {}).values()):
            return True
    return False


def run(vault) -> None:
    for d in _accounts(vault):
        data = vault.read_json(d / TOPICS, None) or {}
        found = data.get("topics") or {}
        if not any("seen" not in e for e in found.values()):
            continue
        seq = int((vault.read_json(d / ACCOUNT, None) or {}).get("seq", 0))
        data["topics"] = {k: e if "seen" in e else {**e, "seen": seq} for k, e in found.items()}
        vault.write_json(d / TOPICS, data)
