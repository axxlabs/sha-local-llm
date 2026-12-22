# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""The work list of each topic (`rows.jsonl`) and the log of each sub-task go. The topic's own log and the logs of
its timed wakeups stay."""

from __future__ import annotations

KEPT = "topic.jsonl"
WAKE = "-wake.jsonl"


def _gone(vault) -> list:
    root = vault.root / "accounts"
    logs = root.glob("*/logs/*/*.jsonl") if root.exists() else []
    return [f for f in logs if f.name != KEPT and not f.name.endswith(WAKE)]


def needed(vault) -> bool:
    return bool(_gone(vault))


def run(vault) -> None:
    for f in _gone(vault):
        f.unlink(missing_ok=True)
