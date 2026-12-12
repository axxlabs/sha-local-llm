# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Each Google connection keeps the permissions it was granted (SPEC §3.4.46-48, 2026-12-03: the person
chooses what to give). Connections from before were made only with every box ticked, so they get all six."""

from __future__ import annotations

FILE = "mail.json"
ALL = (
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/calendar.events",
    "https://www.googleapis.com/auth/calendar.calendarlist.readonly",
    "https://www.googleapis.com/auth/drive",
)  # this script's own copy: what connecting asked for until 2026-12-03


def _files(vault):
    root = vault.root / "accounts"
    return [p / FILE for p in sorted(root.iterdir()) if (p / FILE).exists()] if root.exists() else []


def _without(vault, path) -> bool:
    data = vault.read_json(path, {}) or {}
    return any(isinstance(c, dict) and "scopes" not in c for c in data.get("connections", []))


def needed(vault) -> bool:
    return any(_without(vault, p) for p in _files(vault))


def run(vault) -> None:
    for path in _files(vault):
        if not _without(vault, path):
            continue
        data = vault.read_json(path, {}) or {}
        data["connections"] = [
            {**c, "scopes": list(ALL)} if isinstance(c, dict) and "scopes" not in c else c
            for c in data.get("connections", [])
        ]
        vault.write_json(path, data)
