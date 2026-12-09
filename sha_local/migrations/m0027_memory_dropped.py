# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""The memory is gone (SPEC §3.5.39-42: About me instead). Each account's facts (`memory.json`, approved on a card:
the file never held anything else) go into its About me text, one a line, after what is there and not twice; then
the file goes, with each topic's memory entry (`topics` in `context.json`) and the trust set for memory cards in
Security.

About me holds ABOUT_CHARS (the field refuses more, never cuts): facts that don't fit stay out, whole, the oldest
first, and the journal says how many."""

from __future__ import annotations

import logging
import unicodedata

log = logging.getLogger("sha.migrations")

MEMORY = "memory.json"
CONTEXT = "context.json"
SECURITY = "security.json"
RULES = "rules.json"
CARDS = ("memory", "forget")  # the memory cards' Security destinations
ABOUT_CHARS = 2_000  # accounts.RULES_CHARS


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


def with_facts(about: str, facts: list) -> tuple[str, int]:
    """About me with the facts after it, a blank line between, a line already there not added again. The facts in
    their stored order; when they don't all fit, the newest (`updated`, then stored order) until the next doesn't.
    The text, and how many facts were left out."""
    have = {line.strip() for line in about.split("\n")}
    new: list[tuple[int, str, str]] = []  # (stored order, updated, text)
    for i, fact in enumerate(f for f in facts if isinstance(f, dict)):
        text = " ".join(unicodedata.normalize("NFC", str(fact.get("text", ""))).split())
        if text and text not in have:
            have.add(text)
            new.append((i, str(fact.get("updated", "")), text))
    room = ABOUT_CHARS - len(about) - (2 if about else 0)
    kept: list[tuple[int, str, str]] = []
    for item in sorted(new, key=lambda f: (f[1], f[0]), reverse=True):
        size = len(item[2]) + (1 if kept else 0)
        if size > room:
            break
        room -= size
        kept.append(item)
    if not kept:
        return about, len(new)
    lines = "\n".join(text for _, _, text in sorted(kept))
    return (f"{about}\n\n{lines}" if about else lines), len(new) - len(kept)


def run(vault) -> None:
    for d in _accounts(vault):
        facts = vault.read_json(d / MEMORY, []) if (d / MEMORY).exists() else []
        if isinstance(facts, list) and facts:
            rules = _read(vault, d / RULES) or {}
            about = str(rules.get("about") or "").strip()
            text, out = with_facts(about, facts)
            if text != about:
                vault.write_json(d / RULES, {"text": "", "wakeups": "", **rules, "about": text})
            if out:
                log.warning("storage migration 0027: %d memory fact(s) of account %s didn't fit About me", out, d.name)
        (d / MEMORY).unlink(missing_ok=True)
        if (context := _read(vault, d / CONTEXT)) is not None and "topics" in context:
            del context["topics"]
            vault.write_json(d / CONTEXT, context)
        security = _read(vault, d / SECURITY)
        dests = (security or {}).get("dests")
        if security is not None and isinstance(dests, dict) and any(k in dests for k in CARDS):
            security["dests"] = {k: v for k, v in dests.items() if k not in CARDS}
            vault.write_json(d / SECURITY, security)
