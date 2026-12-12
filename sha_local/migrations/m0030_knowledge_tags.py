# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Knowledge entries have tags (SPEC §3.4): each entry without them gets an empty list."""

from __future__ import annotations

KNOWLEDGE = "knowledge.json"


def _files(vault):
    root = vault.root / "accounts"
    return sorted(root.glob(f"*/{KNOWLEDGE}")) if root.exists() else []


def _untagged(vault, f) -> bool:
    return any("tags" not in e for e in (vault.read_json(f, None) or {}).get("entries", []))


def needed(vault) -> bool:
    return any(_untagged(vault, f) for f in _files(vault))


def run(vault) -> None:
    for f in _files(vault):
        if _untagged(vault, f):
            data = vault.read_json(f)
            data["entries"] = [e if "tags" in e else {**e, "tags": []} for e in data["entries"]]
            vault.write_json(f, data)
