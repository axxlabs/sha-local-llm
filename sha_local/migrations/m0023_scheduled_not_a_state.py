# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Scheduled isn't a topic state any more (SPEC §4.1, 2026-12-06): a topic wakes on its own when it has a schedule
not paused, so it can wait on the person and keep checking. A topic stored as "scheduled" is a plain one ("")."""

from __future__ import annotations

TOPICS = "topics.json"


def _accounts(vault):
    root = vault.root / "accounts"
    return [p for p in sorted(root.iterdir()) if (p / TOPICS).exists()] if root.exists() else []


def _old(data: dict) -> bool:
    return any(e.get("state") == "scheduled" for e in (data.get("topics") or {}).values())


def needed(vault) -> bool:
    return any(_old(vault.read_json(d / TOPICS, None) or {}) for d in _accounts(vault))


def run(vault) -> None:
    for d in _accounts(vault):
        data = vault.read_json(d / TOPICS, None) or {}
        if not _old(data):
            continue
        data["topics"] = {
            k: {**e, "state": ""} if e.get("state") == "scheduled" else e for k, e in data["topics"].items()
        }
        vault.write_json(d / TOPICS, data)
