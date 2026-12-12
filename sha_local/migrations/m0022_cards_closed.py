# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Cards' states are records now (`cards.json`, SPEC §5.3.10-15). A card in the transcript that never got a
state (its task was killed with it open) is closed as stopped: its `approval_state` goes in its topic, and it's
recorded with every other card's state, for a tap on it later. The topic-less "That approval isn't open any more."
messages a tap on such a card got go: they showed as an "Untitled" topic."""

from __future__ import annotations

import json
import logging
import time

log = logging.getLogger("sha.migrations")

TRANSCRIPT = "transcript.jsonl"
CARDS = "cards.json"
ACCOUNT = "account.json"
TOPICS = "topics.json"
# The exact text it had: this script keeps its own copy.
STALE = "That approval isn't open any more."


def _accounts(vault):
    root = vault.root / "accounts"
    return [p for p in sorted(root.iterdir()) if (p / TRANSCRIPT).exists()] if root.exists() else []


def _item(raw: bytes) -> dict | None:
    try:
        entry = json.loads(raw)
    except json.JSONDecodeError:
        return None
    item = entry.get("item") if isinstance(entry, dict) and entry.get("kind") == "item" else None
    return item if isinstance(item, dict) else None


def _is_stale_text(item: dict | None) -> bool:
    return bool(item) and item.get("t") == "msg" and item.get("text") == STALE and not item.get("topic")


def _scan(vault, d) -> tuple[list[dict], dict[str, str], int]:
    """The cards, the states they got, and how many stale texts there are."""
    cards, states, stale = [], {}, 0
    for raw in vault.records(d / TRANSCRIPT):
        item = _item(raw)
        if item is None:
            continue
        if item.get("t") == "approval" and isinstance(item.get("id"), str):
            cards.append(item)
        elif item.get("t") == "approval_state" and isinstance(item.get("id"), str):
            states[item["id"]] = str(item.get("state", ""))
        elif _is_stale_text(item):
            stale += 1
    return cards, states, stale


def needed(vault) -> bool:
    for d in _accounts(vault):
        cards, states, stale = _scan(vault, d)
        if stale or any(c["id"] not in states for c in cards) or (cards and not (d / CARDS).exists()):
            return True
    return False


def run(vault) -> None:
    closed = removed = 0
    for d in _accounts(vault):
        cards, states, _ = _scan(vault, d)
        records = vault.records(d / TRANSCRIPT)
        kept = [r for r in records if not _is_stale_text(_item(r))]
        removed += len(records) - len(kept)
        if len(kept) != len(records):
            vault.rewrite(d / TRANSCRIPT, kept)
        account = vault.read_json(d / ACCOUNT, None) or {}
        seq, now = int(account.get("seq", 0)), int(time.time())
        for c in cards:
            if c["id"] in states:
                continue
            seq += 1
            topic = c.get("topic")
            item = {"t": "approval_state", "id": c["id"], "state": "stopped", "seq": seq, "ts": now}
            if isinstance(topic, int) and topic > 0:
                item["topic"] = topic
            stamp = time.strftime("%Y-%m-%dT%H:%M:%S%z")
            vault.append(d / TRANSCRIPT, json.dumps({"ts": stamp, "kind": "item", "item": item}).encode())
            states[c["id"]] = "stopped"
            closed += 1
        if seq != int(account.get("seq", 0)):
            vault.write_json(d / ACCOUNT, {**account, "seq": seq})
        known = (vault.read_json(d / CARDS, None) or {}).get("cards") or {}
        for c in cards:
            if c["id"] in known:
                continue
            topic = c.get("topic") if isinstance(c.get("topic"), int) else 0
            known[c["id"]] = {"id": c["id"], "topic": topic, "kind": c.get("kind", ""), "title": c.get("title", "")}
            known[c["id"]].update({"state": states[c["id"]], "opened": int(c.get("ts", 0)), "closed": now})
        vault.write_json(d / CARDS, {"cards": known})
        # No card is open now: a topic's `open_card` from before this file can't be.
        data = vault.read_json(d / TOPICS, None)
        if data and any(e.get("open_card") for e in (data.get("topics") or {}).values()):
            data["topics"] = {k: {**e, "open_card": None} for k, e in data["topics"].items()}
            vault.write_json(d / TOPICS, data)
    log.info("storage migration 0022: closed %d card(s), removed %d stale message(s)", closed, removed)
