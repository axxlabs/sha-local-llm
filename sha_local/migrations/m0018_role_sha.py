# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""The rename to sha (SPEC §3.8.32-37, 2026-12-01): the assistant's messages in the history say role "sha", not
"aha"."""

from __future__ import annotations

import json

FILE = "transcript.jsonl"


def _logs(vault):
    root = vault.root / "accounts"
    return [p / FILE for p in sorted(root.iterdir()) if (p / FILE).exists()] if root.exists() else []


def _renamed(node) -> bool:
    changed = False
    if isinstance(node, dict):
        if node.get("role") == "aha":
            node["role"] = "sha"
            changed = True
        for v in node.values():
            changed = _renamed(v) or changed
    elif isinstance(node, list):
        for v in node:
            changed = _renamed(v) or changed
    return changed


def _records(vault, path):
    out, changed = [], False
    for raw in vault.records(path):
        try:
            entry = json.loads(raw)
        except json.JSONDecodeError:
            out.append(raw)
            continue
        if _renamed(entry):
            changed = True
            raw = json.dumps(entry, ensure_ascii=False).encode()
        out.append(raw)
    return out, changed


def needed(vault) -> bool:
    return any(_records(vault, p)[1] for p in _logs(vault))


def run(vault) -> None:
    for path in _logs(vault):
        records, changed = _records(vault, path)
        if changed:
            vault.rewrite(path, records)
