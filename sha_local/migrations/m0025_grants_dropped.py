# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Every topic's grants go (`grants/<topic>.json`, SPEC 5.3.16, 2026-12-07): their shown addresses came from whole
result texts, which held the calls' own arguments, so none of them can be told from one a page showed. The
shortened addresses, the opened hosts and the "always allow" keys go with them, as decided: one card brings each
back. Security trust is another file and stays."""

from __future__ import annotations

import shutil

GRANTS = "grants"


def _folders(vault):
    root = vault.root / "accounts"
    return [p / GRANTS for p in sorted(root.iterdir()) if (p / GRANTS).is_dir()] if root.exists() else []


def needed(vault) -> bool:
    return bool(_folders(vault))


def run(vault) -> None:
    for folder in _folders(vault):
        shutil.rmtree(folder)
