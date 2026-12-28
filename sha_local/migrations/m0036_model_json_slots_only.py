# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""model.json keeps only the requests at once: the release names the reader's model, and the place of the vision file
and the reader's thinking are no longer settings."""

from __future__ import annotations

MODEL_FILE = "model.json"
KEPT = ("slots",)


def _saved(vault):
    path = vault.root / MODEL_FILE
    return vault.read_json(path, None) if path.exists() else None


def needed(vault) -> bool:
    saved = _saved(vault)
    return saved is not None and (not isinstance(saved, dict) or any(key not in KEPT for key in saved))


def run(vault) -> None:
    saved = _saved(vault)
    kept = {key: saved[key] for key in KEPT if key in saved} if isinstance(saved, dict) else {}
    vault.write_json(vault.root / MODEL_FILE, kept)
