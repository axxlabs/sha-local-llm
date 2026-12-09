# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""The context isn't a setting any more (SPEC §3.2.40): every request has 128k. The household's saved choice
(`model.json`) loses its `context`."""

from __future__ import annotations

FILE = "model.json"


def _saved(vault) -> dict | None:
    path = vault.root / FILE
    saved = vault.read_json(path, None) if path.exists() else None
    return saved if isinstance(saved, dict) and "context" in saved else None


def needed(vault) -> bool:
    return _saved(vault) is not None


def run(vault) -> None:
    if (saved := _saved(vault)) is not None:
        del saved["context"]
        vault.write_json(vault.root / FILE, saved)
