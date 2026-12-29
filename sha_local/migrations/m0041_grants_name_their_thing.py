# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""An "always allow" of a send to no one named only its kind (`drive_edit`, `calendar`, `email_archive`), so it
covered every file, calendar and mailbox. Such a key now names the one thing it is for; the old ones go from every
topic's grants (`grants/<topic>.json`), and one card brings each back. `search` is a kind of its own and stays."""

from __future__ import annotations

GRANTS = "grants"
KEPT = "search"


def _bare(key: object) -> bool:
    return isinstance(key, str) and ":" not in key and key != KEPT


def _files(vault) -> list:
    root = vault.root / "accounts"
    return sorted(root.glob(f"*/{GRANTS}/*.json")) if root.exists() else []


def _old(vault, file) -> bool:
    return any(_bare(k) for k in (vault.read_json(file, None) or {}).get("allowed") or [])


def needed(vault) -> bool:
    return any(_old(vault, f) for f in _files(vault))


def run(vault) -> None:
    for file in _files(vault):
        data = vault.read_json(file, None) or {}
        if any(_bare(k) for k in data.get("allowed") or []):
            vault.write_json(file, {**data, "allowed": [k for k in data["allowed"] if not _bare(k)]})
