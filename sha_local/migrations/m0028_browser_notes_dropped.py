# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""What sha kept beside each browser goes (SPEC §3.4, 2026-12-09): the last open page (`browser.json`), the last
searches (`searches/`), the shortened addresses of each topic's grants (`short`), and Security's LinkedIn chats
(`chat:<site>:<name>#<profile>`, with any link to them)."""

from __future__ import annotations

import shutil

NOTES = "browser.json"
SEARCHES = "searches"
GRANTS = "grants"
SECURITY = "security.json"


def _accounts(vault):
    root = vault.root / "accounts"
    return [p for p in sorted(root.iterdir()) if p.is_dir()] if root.exists() else []


def _grants(vault, d):
    return sorted((d / GRANTS).glob("*.json")) if (d / GRANTS).is_dir() else []


def _profiled(key: str) -> bool:
    return key.startswith("chat:") and "#" in key


def _dests(vault, d) -> dict:
    data = vault.read_json(d / SECURITY, None) if (d / SECURITY).exists() else None
    return data if isinstance(data, dict) else {}


def needed(vault) -> bool:
    for d in _accounts(vault):
        if (d / NOTES).exists() or (d / SEARCHES).exists():
            return True
        if any("short" in (vault.read_json(f, None) or {}) for f in _grants(vault, d)):
            return True
        if any(_profiled(k) for k in _dests(vault, d).get("dests") or {}):
            return True
    return False


def run(vault) -> None:
    for d in _accounts(vault):
        (d / NOTES).unlink(missing_ok=True)
        shutil.rmtree(d / SEARCHES, ignore_errors=True)
        for f in _grants(vault, d):
            data = vault.read_json(f, None) or {}
            if "short" in data:
                del data["short"]
                vault.write_json(f, data)
        data = _dests(vault, d)
        dests = data.get("dests") or {}
        if any(_profiled(k) for k in dests):
            kept = {k: v for k, v in dests.items() if not _profiled(k)}
            for k, v in kept.items():
                if isinstance(v, dict) and _profiled(str(v.get("as", ""))):
                    kept[k] = {x: y for x, y in v.items() if x != "as"}
            vault.write_json(d / SECURITY, {**data, "dests": kept})
