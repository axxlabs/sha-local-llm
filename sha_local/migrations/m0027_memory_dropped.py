# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""The memory is gone. Each account's facts (`memory.json`, approved on a card: the file never held anything else) go
into its About me text (`about` in `rules.json`), one a line, after what is there and not twice; then the file goes,
with each topic's memory entry (`topics` in `context.json`) and the trust set for memory cards in Security. The next
script (0029) moves each line of About me into the knowledge database, so no fact is left out here."""

from __future__ import annotations

import unicodedata

MEMORY = "memory.json"
CONTEXT = "context.json"
SECURITY = "security.json"
RULES = "rules.json"
CARDS = ("memory", "forget")  # the memory cards' Security destinations


def _accounts(vault):
    root = vault.root / "accounts"
    return [p for p in sorted(root.iterdir()) if p.is_dir()] if root.exists() else []


def _read(vault, path):
    data = vault.read_json(path, None) if path.exists() else None
    return data if isinstance(data, dict) else None


def _old(vault, d) -> bool:
    context, security = _read(vault, d / CONTEXT), _read(vault, d / SECURITY)
    dests = (security or {}).get("dests") or {}
    return (d / MEMORY).exists() or "topics" in (context or {}) or any(k in dests for k in CARDS)


def needed(vault) -> bool:
    return any(_old(vault, d) for d in _accounts(vault))


def with_facts(about: str, facts: list) -> str:
    """About me with the facts after it, in their stored order, a blank line between, a line already there not added
    again."""
    have = {line.strip() for line in about.split("\n")}
    new = []
    for fact in (f for f in facts if isinstance(f, dict)):
        text = " ".join(unicodedata.normalize("NFC", str(fact.get("text", ""))).split())
        if text and text not in have:
            have.add(text)
            new.append(text)
    lines = "\n".join(new)
    return f"{about}\n\n{lines}" if about and lines else about or lines


def run(vault) -> None:
    for d in _accounts(vault):
        facts = vault.read_json(d / MEMORY, []) if (d / MEMORY).exists() else []
        if isinstance(facts, list) and facts:
            rules = _read(vault, d / RULES) or {}
            about = str(rules.get("about") or "").strip()
            text = with_facts(about, facts)
            if text != about:
                vault.write_json(d / RULES, {"text": "", "wakeups": "", **rules, "about": text})
        (d / MEMORY).unlink(missing_ok=True)
        if (context := _read(vault, d / CONTEXT)) is not None and "topics" in context:
            del context["topics"]
            vault.write_json(d / CONTEXT, context)
        security = _read(vault, d / SECURITY)
        dests = (security or {}).get("dests")
        if security is not None and isinstance(dests, dict) and any(k in dests for k in CARDS):
            security["dests"] = {k: v for k, v in dests.items() if k not in CARDS}
            vault.write_json(d / SECURITY, security)
