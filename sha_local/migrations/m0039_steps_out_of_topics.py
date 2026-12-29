# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Each topic's last steps (`prompt.history` in `topics.json`) move to `steps/<topic>.json` as `steps`. The steps files
are written first, then `topics.json` without them: a run cut off between writes them again."""

from __future__ import annotations

TOPICS = "topics.json"
STEPS = "steps"


def _held(vault):
    root = vault.root / "accounts"
    for d in sorted(root.iterdir()) if root.exists() else []:
        data = vault.read_json(d / TOPICS, None) if (d / TOPICS).exists() else None
        if any(((e or {}).get("prompt") or {}).get("history") for e in ((data or {}).get("topics") or {}).values()):
            yield d, data


def needed(vault) -> bool:
    return next(_held(vault), None) is not None


def run(vault) -> None:
    for d, data in list(_held(vault)):
        for n, entry in data["topics"].items():
            prompt = entry.get("prompt") or {}
            if "history" in prompt:
                (d / STEPS).mkdir(mode=0o700, exist_ok=True)
                vault.write_json(d / STEPS / f"{n}.json", {"steps": prompt["history"]})
                entry["prompt"] = {k: v for k, v in prompt.items() if k != "history"}
        vault.write_json(d / TOPICS, data)
