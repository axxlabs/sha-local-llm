# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
from __future__ import annotations

import asyncio
import contextlib
import itertools
from collections.abc import Callable
from dataclasses import dataclass, field

REQUEST, SCHEDULED, EXTRA = 1, 2, 3


@dataclass(eq=False)
class Claim:
    account: str = ""
    rank: int = REQUEST
    topic: int = 0
    waiting: Callable[[str], None] = field(default=lambda what: None, repr=False)
    whole: bool = False
    unit: int | None = None
    last: int | None = None


class Pool:
    def __init__(self, name: str, size: Callable[[], int] = lambda: 1) -> None:
        self.name = name
        self.size = size
        self.held: dict[int, Claim] = {}
        self.peak = 0
        self.whole: Claim | None = None
        self._queue: dict[Claim, tuple[int, asyncio.Future]] = {}
        self._arrival = itertools.count()

    def peak_since_asked(self) -> int:
        peak, self.peak = self.peak, len(self.held)
        return peak

    def holder(self, unit: int = 0) -> Claim | None:
        return self.held.get(unit)

    def holds(self, account: str) -> int:
        return sum(c.account == account for c in self.held.values())

    async def take(self, claim: Claim) -> int:
        if claim.unit is not None:
            return claim.unit
        if claim in self._queue:
            await asyncio.shield(self._queue[claim][1])
            return claim.unit
        granted = asyncio.get_running_loop().create_future()
        self._queue[claim] = (next(self._arrival), granted)
        self._grant()
        waited, said = not granted.done(), False
        try:
            if waited:
                claim.waiting(self.name)
                said = True
            await granted
        except BaseException:
            self._queue.pop(claim, None)
            if granted.done() and not granted.cancelled():
                self.give(claim)
            else:
                self._grant()
            if said:
                claim.waiting("")
            raise
        if waited:
            claim.waiting("")
        return claim.unit

    def give(self, claim: Claim) -> None:
        if claim.whole and self.whole is claim:
            self.whole = None
        elif claim.unit is not None and self.held.get(claim.unit) is claim:
            del self.held[claim.unit]
            claim.last = claim.unit
        claim.unit = None
        self._grant()

    @contextlib.asynccontextmanager
    async def exclusive(self):
        claim = Claim(rank=0, whole=True)
        await self.take(claim)
        try:
            yield
        finally:
            self.give(claim)

    def _grant(self) -> None:
        while self._queue and self.whole is None:
            for gone in [c for c, (_, f) in self._queue.items() if f.done()]:
                del self._queue[gone]
            if not self._queue:
                return
            claim = min(self._queue, key=lambda c: (c.rank, self.holds(c.account), self._queue[c][0]))
            if claim.whole:
                if self.held:
                    return
                self.whole, claim.unit = claim, -1
            else:
                free = [n for n in range(self.size()) if n not in self.held]
                if not free:
                    return
                claim.unit = claim.last if claim.last in free else free[0]
                self.held[claim.unit] = claim
                self.peak = max(self.peak, len(self.held))
            self._queue.pop(claim)[1].set_result(None)
