# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""A topic's work list: one row for each unit of work a helper does, kept with the topic's logs."""

from __future__ import annotations

import dataclasses
import json
import time
from dataclasses import dataclass, field

from .accounts import Account

FILE = "rows"
WAITING, RUNNING, DONE, ASKS, STOPPED = "waiting", "running", "done", "asks", "stopped"
ITEM_SHOWN = 60


@dataclass
class Row:
    n: int
    side: str
    do: str
    item: str
    texts: tuple[str, ...] = ()
    state: str = WAITING
    said: str = ""
    sources: list[str] = field(default_factory=list)
    did: list[str] = field(default_factory=list)
    log: str = ""
    address: str = ""
    seen: str = ""

    @property
    def told(self) -> str:
        head = f"{self.n}. {self.state}: {self.item[:ITEM_SHOWN]}"
        return "\n".join(filter(None, [head, self.said, *(f"Did: {d}" for d in self.did), *self.sources]))


def load(account: Account, topic: int) -> dict[int, Row]:
    if not topic:
        return {}
    kept = (json.loads(r)["row"] for r in account.vault.records(account.log_file(topic, FILE)))
    return {r["n"]: Row(**{**r, "texts": tuple(r["texts"])}) for r in kept}


def save(account: Account, topic: int, row: Row) -> None:
    if topic:
        line = json.dumps({"ts": time.time(), "row": dataclasses.asdict(row)}, ensure_ascii=False).encode()
        account.vault.append(account.log_file(topic, FILE), line)


def new(account: Account, topic: int, side: str, do: str, items: list[str], texts: tuple[str, ...]) -> list[Row]:
    last = max(load(account, topic), default=0)
    made = [Row(last + n, side, do, item, texts) for n, item in enumerate(items, 1)]
    for row in made:
        save(account, topic, row)
    return made
