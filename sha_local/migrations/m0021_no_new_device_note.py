# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""A new device paired is a pop-up now, not a chat item (SPEC §6.4, §7.4, 2026-12-05): the note it used to be had
no topic and stayed stuck in the app as an "Untitled" topic. This removes the stored ones; notes in a topic stay."""

from __future__ import annotations

import json

FILE = "transcript.jsonl"
# The exact text it had: this script keeps its own copy.
TEXT = "A new device was paired with your account. If that wasn't you, revoke it in Settings → Your devices."


def _logs(vault):
    root = vault.root / "accounts"
    return [p / FILE for p in sorted(root.iterdir()) if (p / FILE).exists()] if root.exists() else []


def _is_notice(raw: bytes) -> bool:
    try:
        item = json.loads(raw).get("item") or {}
    except (json.JSONDecodeError, AttributeError):
        return False
    return item.get("t") == "note" and item.get("text") == TEXT and not item.get("topic")


def needed(vault) -> bool:
    return any(_is_notice(r) for p in _logs(vault) for r in vault.records(p))


def run(vault) -> None:
    for path in _logs(vault):
        records = vault.records(path)
        kept = [r for r in records if not _is_notice(r)]
        if len(kept) != len(records):
            vault.rewrite(path, kept)
