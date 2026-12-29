# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""The logs of web agents and of timed scheduled runs go: they were written and never read. Only the log of each
topic stays."""

from __future__ import annotations

KEPT = "topic.jsonl"


def _gone(vault) -> list:
    root = vault.root / "accounts"
    logs = root.glob("*/logs/*/*.jsonl") if root.exists() else []
    return [f for f in logs if f.name != KEPT]


def needed(vault) -> bool:
    return bool(_gone(vault))


def run(vault) -> None:
    for f in _gone(vault):
        f.unlink(missing_ok=True)
