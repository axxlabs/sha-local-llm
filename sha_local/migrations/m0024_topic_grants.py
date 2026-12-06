# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""A topic's grants have their own file (`grants/<topic>.json`, SPEC §5.3 "A topic's grants", 2026-12-06): what the
person ticked "always allow" on was a topic's `allowed`, and the addresses its wakeups could open its schedule's
`links`. Both move there (`allowed`, and `shown`), next to what was already in the file, and leave topics.json."""

from __future__ import annotations

TOPICS = "topics.json"
GRANTS = "grants"


def _accounts(vault):
    root = vault.root / "accounts"
    return [p for p in sorted(root.iterdir()) if (p / TOPICS).exists()] if root.exists() else []


def _links(entry: dict) -> list[str]:
    return [u for u in (entry.get("schedule") or {}).get("links") or [] if isinstance(u, str)]


def _old(entry: dict) -> bool:
    return "allowed" in entry or "links" in (entry.get("schedule") or {})


def _entries(vault, d) -> dict:
    return (vault.read_json(d / TOPICS, None) or {}).get("topics") or {}


def needed(vault) -> bool:
    return any(_old(e) for d in _accounts(vault) for e in _entries(vault, d).values())


def run(vault) -> None:
    for d in _accounts(vault):
        data = vault.read_json(d / TOPICS, None) or {}
        entries = data.get("topics") or {}
        if not any(_old(e) for e in entries.values()):
            continue
        for key, entry in entries.items():
            if not _old(entry):
                continue
            allowed = [str(k) for k in entry.get("allowed") or []]
            links = _links(entry)
            if allowed or links:  # the grants first: a crash before topics.json is written loses nothing
                file = d / GRANTS / f"{int(entry.get('n', key))}.json"
                kept = vault.read_json(file, None) or {}
                kept["allowed"] = sorted({*(kept.get("allowed") or []), *allowed})
                kept["shown"] = list(dict.fromkeys([*links, *(kept.get("shown") or [])]))
                kept.setdefault("short", {})
                kept.setdefault("opened", [])
                vault.write_json(file, kept)
            entry = {k: v for k, v in entry.items() if k != "allowed"}
            if "schedule" in entry:
                entry["schedule"] = {k: v for k, v in entry["schedule"].items() if k != "links"}
            entries[key] = entry
        vault.write_json(d / TOPICS, {**data, "topics": entries})
