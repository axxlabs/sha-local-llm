# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Stored tool results go (SPEC §3.8): each account's `results/` folder, and the handles in the steps of its turns
(`context.json`), whose first lines stay as the step's result."""

from __future__ import annotations

import shutil

RESULTS = "results"
CONTEXT = "context.json"


def _accounts(vault):
    root = vault.root / "accounts"
    return [p for p in sorted(root.iterdir()) if p.is_dir()] if root.exists() else []


def _context(vault, d):
    data = vault.read_json(d / CONTEXT, None) if (d / CONTEXT).exists() else None
    return data if isinstance(data, dict) else None


def _steps(context):
    for turn in context.get("turns") or []:
        for step in turn.get("steps") or [] if isinstance(turn, dict) else []:
            if isinstance(step, dict) and "handle" in step:
                yield step


def needed(vault) -> bool:
    return any((d / RESULTS).exists() or any(_steps(_context(vault, d) or {})) for d in _accounts(vault))


def run(vault) -> None:
    for d in _accounts(vault):
        shutil.rmtree(d / RESULTS, ignore_errors=True)
        context = _context(vault, d)
        steps = list(_steps(context or {}))
        for step in steps:
            gist = str(step.pop("gist", "") or "")
            step.pop("handle")
            step.update(result=gist, cut=True)
        if steps:
            vault.write_json(d / CONTEXT, context)
