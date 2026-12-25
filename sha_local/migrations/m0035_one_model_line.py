# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""One model line: the local model is Bonsai 2 9B with 8 requests at once and its vision file in RAM, and the agents
have fixed models. A saved model choice becomes that line, and the saved choice of a model for each agent goes."""

from __future__ import annotations

MODEL_FILE = "model.json"
AGENTS_FILE = "agent-models.json"
LINE = {"model": "bonsai-2-9b-ptq1", "vision": "ram", "slots": "8"}


def _saved(vault):
    path = vault.root / MODEL_FILE
    return vault.read_json(path, None) if path.exists() else None


def needed(vault) -> bool:
    return (vault.root / AGENTS_FILE).exists() or _saved(vault) not in (None, LINE)


def run(vault) -> None:
    (vault.root / AGENTS_FILE).unlink(missing_ok=True)
    if _saved(vault) not in (None, LINE):
        vault.write_json(vault.root / MODEL_FILE, LINE)
