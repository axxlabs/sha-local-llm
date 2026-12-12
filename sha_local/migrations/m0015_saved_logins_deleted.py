# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Saved logins are gone (SPEC §5.8, 2026-11-30: "let's not save the credentials anymore"): staying signed in is the
browser's cookies. Each account's `logins.json`, the passwords it chose to save, is deleted unread."""

from __future__ import annotations

FILE = "logins.json"


def _files(vault):
    root = vault.root / "accounts"
    return [p / FILE for p in sorted(root.iterdir()) if (p / FILE).exists()] if root.exists() else []


def needed(vault) -> bool:
    return bool(_files(vault))


def run(vault) -> None:
    for f in _files(vault):
        f.unlink(missing_ok=True)
