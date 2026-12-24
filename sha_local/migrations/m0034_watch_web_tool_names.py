# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""The calls of a schedule's watch name the web tools as they are now: `fetch_url` and `browser_navigate` are
`web_open`."""

from __future__ import annotations

TOPICS = "topics.json"
RENAMED = {"fetch_url": "web_open", "browser_navigate": "web_open"}


def _accounts(vault):
    root = vault.root / "accounts"
    return [p for p in sorted(root.iterdir()) if (p / TOPICS).exists()] if root.exists() else []


def _watch(entry: dict) -> list:
    return (entry.get("schedule") or {}).get("watch") or []


def _old(data: dict) -> bool:
    return any(call.get("tool") in RENAMED for e in (data.get("topics") or {}).values() for call in _watch(e))


def needed(vault) -> bool:
    return any(_old(vault.read_json(d / TOPICS, None) or {}) for d in _accounts(vault))


def run(vault) -> None:
    for d in _accounts(vault):
        data = vault.read_json(d / TOPICS, None) or {}
        if not _old(data):
            continue
        for entry in data["topics"].values():
            for call in _watch(entry):
                call["tool"] = RENAMED.get(call.get("tool"), call.get("tool"))
        vault.write_json(d / TOPICS, data)
