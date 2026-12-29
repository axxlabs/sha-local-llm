# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""What the household spent on the remote model today and this month, at list prices, and its caps.

One sum for the day and one for the month, in the household's time zone, kept in `spend.json` after each priced call,
so a restart keeps them. A lost file is rebuilt from the costs in every transcript. A call to a priced model does
not go out while a sum has reached its cap."""

from __future__ import annotations

import datetime as dt
import logging
import time
from collections.abc import Callable, Iterable
from pathlib import Path

from . import dates
from .vault import RestError, Vault

log = logging.getLogger("sha.spend")

SPEND_FILE = "spend.json"
CURRENCY = "EUR"
PERIODS = ("day", "month")
DEFAULT_CAPS = {"day": 3.0, "month": 30.0}
MAX_CAP = 100_000
NOTICE_SHARE = 0.8
DIGITS = 6
CAP_REACHED = {
    "day": "today's spending cap is reached. Raise it in Settings",
    "month": "this month's spending cap is reached. Raise it in Settings",
}
NEAR_CAP = {"day": "80% of today's spending cap is used.", "month": "80% of this month's spending cap is used."}


def valid_cap(value) -> bool:
    return value is None or (isinstance(value, int | float) and not isinstance(value, bool) and 0 < value <= MAX_CAP)


class Spend:
    def __init__(self, vault: Vault, path: Path, timezone: str, clock: Callable[[], float] = time.time) -> None:
        self.vault, self.path, self.clock = vault, path, clock
        self.zone = dates.tz(timezone)
        try:
            kept = vault.read_json(path) if path.exists() else None
        except (RestError, ValueError):
            kept = None
            log.warning("the spending sums are unreadable: they are counted again from the transcripts")
        self.lost = not isinstance(kept, dict)
        kept = kept if isinstance(kept, dict) else {}
        caps = kept.get("caps") if isinstance(kept.get("caps"), dict) else DEFAULT_CAPS
        self.caps: dict[str, float | None] = {p: caps.get(p) if valid_cap(caps.get(p)) else None for p in PERIODS}
        self.sums: dict[str, list] = {p: _sum(kept.get(p)) for p in PERIODS}
        self.noticed: set[str] = {str(k) for k in kept.get("noticed") or []}
        self.unsaid: list[str] = []

    def _periods(self, at: float | None = None) -> dict[str, str]:
        day = dt.datetime.fromtimestamp(self.clock() if at is None else at, self.zone).date().isoformat()
        return {"day": day, "month": day[:7]}

    def spent(self) -> dict[str, float]:
        now = self._periods()
        return {p: self.sums[p][1] if self.sums[p][0] == now[p] else 0.0 for p in PERIODS}

    def reached(self) -> str:
        spent = self.spent()
        return next((CAP_REACHED[p] for p in PERIODS if (cap := self.caps[p]) is not None and spent[p] >= cap), "")

    def add(self, cost: float) -> None:
        now, spent = self._periods(), self.spent()
        for p in PERIODS:
            self.sums[p] = [now[p], round(spent[p] + cost, DIGITS)]
            cap = self.caps[p]
            if cap is not None and self.sums[p][1] >= NOTICE_SHARE * cap and now[p] not in self.noticed:
                self.noticed = {k for k in self.noticed if k in now.values()} | {now[p]}
                self.unsaid.append(NEAR_CAP[p])
        self._save()

    def notices(self) -> list[str]:
        said, self.unsaid = self.unsaid, []
        return said

    def set_cap(self, period, value) -> bool:
        if period not in PERIODS or not valid_cap(value):
            return False
        self.caps[period] = float(value) if value is not None else None
        self._save()
        return True

    def frame(self) -> dict:
        spent = self.spent()
        periods = {
            p: {"spent": round(spent[p], 4), **({"cap": c} if (c := self.caps[p]) is not None else {})} for p in PERIODS
        }
        return {"currency": CURRENCY, **periods}

    def rebuild(self, costs: Iterable[tuple[float, float]]) -> None:
        """When the file was lost: the sums of today and this month from (time, cost) of each priced call."""
        if not self.lost:
            return
        now = self._periods()
        sums = dict.fromkeys(PERIODS, 0.0)
        for at, cost in costs:
            of = self._periods(at)
            for p in PERIODS:
                sums[p] += cost if of[p] == now[p] else 0.0
        self.sums = {p: [now[p], round(sums[p], DIGITS)] for p in PERIODS}
        self.lost = False
        self._save()

    def _save(self) -> None:
        self.vault.write_json(self.path, {"caps": self.caps, **self.sums, "noticed": sorted(self.noticed)})


def _sum(value) -> list:
    ok = isinstance(value, list) and len(value) == 2 and isinstance(value[0], str)
    return [value[0], float(value[1])] if ok and isinstance(value[1], int | float) else ["", 0.0]
