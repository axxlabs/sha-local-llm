# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""The welcome isn't a message any more (SPEC §7.4, 2026-12-01): sent with no topic, it stayed stuck in the app
as a topic of its own. The app says what sha is while there are no topics; this removes the stored one. It was an
account's first item, so the history now starts after it and devices drop their cached copy (§6.6)."""

from __future__ import annotations

import json

FILE = "transcript.jsonl"
# The exact text it had: this script keeps its own copy.
TEXT = (
    "Hi! I'm **sha**, a truly private personal assistant, running on your own computer. "
    "Ask me anything, or say **help**."
)


def _logs(vault):
    root = vault.root / "accounts"
    return [p / FILE for p in sorted(root.iterdir()) if (p / FILE).exists()] if root.exists() else []


def _is_welcome(raw: bytes) -> bool:
    try:
        item = json.loads(raw).get("item") or {}
    except (json.JSONDecodeError, AttributeError):
        return False
    return item.get("t") == "msg" and item.get("text") == TEXT and not item.get("topic")


def needed(vault) -> bool:
    return any(_is_welcome(r) for p in _logs(vault) for r in vault.records(p))


def run(vault) -> None:
    for path in _logs(vault):
        records = vault.records(path)
        kept = [r for r in records if not _is_welcome(r)]
        if len(kept) != len(records):
            vault.rewrite(path, kept)
