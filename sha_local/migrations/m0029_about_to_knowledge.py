# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""About me is gone (SPEC §3.8): each account's text (`about` in `rules.json`) goes into its knowledge database
(`knowledge.json`, tools/knowledge.py), one entry a non-empty line, the line as the value, after the entries there and
not twice; then `about` leaves `rules.json`, and the file goes when nothing is left in it."""

from __future__ import annotations

RULES = "rules.json"
KNOWLEDGE = "knowledge.json"


def _accounts(vault):
    root = vault.root / "accounts"
    return [p for p in sorted(root.iterdir()) if p.is_dir()] if root.exists() else []


def _rules(vault, d) -> dict | None:
    data = vault.read_json(d / RULES, None) if (d / RULES).exists() else None
    return data if isinstance(data, dict) and "about" in data else None


def needed(vault) -> bool:
    return any(_rules(vault, d) is not None for d in _accounts(vault))


def run(vault) -> None:
    for d in _accounts(vault):
        rules = _rules(vault, d)
        if rules is None:
            continue
        known = (vault.read_json(d / KNOWLEDGE, None) if (d / KNOWLEDGE).exists() else None) or {
            "last": 0,
            "entries": [],
        }
        last, entries = known["last"], list(known["entries"])
        have = {e["value"] for e in entries}
        for line in str(rules.get("about") or "").split("\n"):
            if (value := line.strip()) and value not in have:
                have.add(value)
                last += 1
                entries.append({"id": last, "value": value})
        if last != known["last"]:
            vault.write_json(d / KNOWLEDGE, {"last": last, "entries": entries})
        kept = {k: v for k, v in rules.items() if k != "about"}
        if any(kept.values()):
            vault.write_json(d / RULES, kept)
        else:
            (d / RULES).unlink()
