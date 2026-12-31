# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Live diagnostics for the app's header: the computer's CPU load and
temperature, memory, and the GPU's load, temperature and memory, read every few seconds while someone has the app
open. Read from the host's own counters: /proc and /sys (the container sees the host's), and NVIDIA's library
(NVML) for an NVIDIA GPU (the agent has the GPU device for that, as the model server does). The GPU's load is the
average of every sample since the last reading: nvidia-smi's one figure covers only the last moment, and the
model works in bursts, so it read 0% almost always (2026-11-26). Whatever can't be read is left out: a computer
without an NVIDIA GPU shows the CPU and memory only. Each reading also says what the model server holds
(`models.ModelChoice.load_info`)."""

from __future__ import annotations

import contextlib
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from pathlib import Path

from .vault import RestError, Vault

log = logging.getLogger("sha.diagnostics")

EVERY = 10.0  # seconds between readings while a device shows the app
CPU_SENSORS = ("k10temp", "zenpower", "coretemp", "cpu_thermal", "cpu-thermal")  # AMD, Intel, ARM boards
THERMAL_HOURS = 240
THERMAL_SAVE_EVERY = 60.0
THERMAL_SAVE_MEAN_EVERY = 600.0
RAM_SHORT_PERIOD = 60.0
RAM_SHORT_SHARE = 0.1
RAM_SHORT_DAYS = 7


class Reader:
    """Readings, each from the host's counters; the CPU's load is the change since the last reading."""

    def __init__(
        self,
        proc: Path = Path("/proc"),
        sys: Path = Path("/sys"),
        model: Callable[[], Awaitable[dict | None]] | None = None,
        busy: Callable[[], bool] = lambda: False,
        backends=None,
    ) -> None:
        self.proc, self.sys = proc, sys
        self.busy = busy
        self.backends = backends
        self.model = model  # what the model server holds, or None
        self._cpu: tuple[int, int] | None = None
        self._gpu = None  # NVML's handle for the first GPU, once it's opened; False: there's none
        self._gpu_since = 0  # microseconds: the last GPU sample already counted

    def cpu_load(self) -> int | None:
        """Percent busy across all cores since the last reading (None the first time)."""
        try:
            fields = [int(v) for v in (self.proc / "stat").read_text().splitlines()[0].split()[1:]]
        except (OSError, ValueError, IndexError):
            return None
        idle, total = fields[3] + (fields[4] if len(fields) > 4 else 0), sum(fields)
        before, self._cpu = self._cpu, (idle, total)
        if before is None or total <= before[1]:
            return None
        return round(100 * (1 - (idle - before[0]) / (total - before[1])))

    def cpu_temp(self) -> int | None:
        for mon in sorted((self.sys / "class" / "hwmon").glob("hwmon*")):
            with contextlib.suppress(OSError, ValueError):
                if (mon / "name").read_text().strip() in CPU_SENSORS:
                    return round(int((mon / "temp1_input").read_text()) / 1000)
        return None

    def memory(self) -> tuple[float, float] | None:
        """Used and total, in GB (used: what isn't available, so caches don't count)."""
        try:
            info = dict(
                (k, int(v.split()[0]))
                for k, v in (ln.split(":", 1) for ln in (self.proc / "meminfo").read_text().splitlines())
            )
            total, free = info["MemTotal"], info["MemAvailable"]
        except (OSError, ValueError, KeyError):
            return None
        return round((total - free) / 1024**2, 1), round(total / 1024**2, 1)

    def ram_stalled(self) -> int | None:
        try:
            some = next(ln for ln in (self.proc / "pressure" / "memory").read_text().splitlines() if ln[:5] == "some ")
            return int(some.rsplit("total=", 1)[1])
        except (OSError, ValueError, IndexError, StopIteration):
            return None

    def _nvml(self):
        if self._gpu is None:
            try:
                import pynvml

                pynvml.nvmlInit()
                self._gpu = pynvml.nvmlDeviceGetHandleByIndex(0)
            except Exception:
                log.info("no NVIDIA GPU readings: the panel shows the CPU and memory")
                self._gpu = False
        return self._gpu or None

    def gpu_temp(self) -> int | None:
        handle = self._nvml()
        if handle is None:
            return None
        import pynvml

        try:
            return pynvml.nvmlDeviceGetTemperature(handle, pynvml.NVML_TEMPERATURE_GPU)
        except Exception:
            return None

    def gpu(self) -> dict | None:
        handle = self._nvml()
        if handle is None:
            return None
        import pynvml

        try:
            since = self._gpu_since or int((time.time() - EVERY) * 1_000_000)
            _, samples = pynvml.nvmlDeviceGetSamples(handle, pynvml.NVML_GPU_UTILIZATION_SAMPLES, since)
            values = [x.sampleValue.uiVal for x in samples if x.timeStamp > since]
            if samples:
                self._gpu_since = max(x.timeStamp for x in samples)
            load = round(sum(values) / len(values)) if values else pynvml.nvmlDeviceGetUtilizationRates(handle).gpu
            temp = pynvml.nvmlDeviceGetTemperature(handle, pynvml.NVML_TEMPERATURE_GPU)
            mem = pynvml.nvmlDeviceGetMemoryInfo(handle)
        except Exception:
            log.debug("no GPU reading this time")
            return None
        return {
            "load": load,
            "temp": temp,
            "mem": round(mem.used / 1024**3, 1),
            "mem_total": round(mem.total / 1024**3, 1),
        }

    async def read(self) -> dict:
        """One reading, as sent to the app: {"t": "stats", "cpu": {...}, "mem": {...}, "gpu": {...}, "model": {...}}."""
        out: dict = {"t": "stats"}
        cpu = {k: v for k, v in (("load", self.cpu_load()), ("temp", self.cpu_temp())) if v is not None}
        if cpu:
            out["cpu"] = cpu
        if mem := self.memory():
            out["mem"] = {"used": mem[0], "total": mem[1]}
        local = self.backends is None or self.backends.uses_local
        if local and (gpu := self.gpu()):
            out["gpu"] = gpu
        if local and self.model is not None and (model := await self.model()):
            out["model"] = model
            if self.backends is not None:
                seats = self.backends.local.seats
                model["in_use"] = {"used": seats.peak_since_asked(), "total": seats.size()}
        if self.backends is not None and (remote := self.backends.stats()):
            out["remote"] = remote
        if self.backends is not None and self.backends.priced:
            out["spend"] = self.backends.spend.frame()
        if self.busy():
            out["busy"] = True
        return out


class RamPressure:
    def __init__(
        self,
        vault: Vault,
        path: Path,
        clock: Callable[[], float] = time.time,
        elapsed: Callable[[], float] = time.monotonic,
    ) -> None:
        self.vault, self.path, self.clock, self.elapsed = vault, path, clock, elapsed
        self.readings: deque[tuple[float, int]] = deque()
        try:
            self.days = {int(day) for day in vault.read_json(path, [])}
        except (RestError, ValueError, TypeError):
            self.days = set()
            log.warning("the days short of RAM are unreadable, starting with none")

    def add(self, stalled: int | None) -> None:
        if stalled is None:
            self.readings.clear()
            return
        now = self.elapsed()
        self.readings.append((now, stalled))
        while len(self.readings) > 2 and now - self.readings[1][0] >= RAM_SHORT_PERIOD:
            self.readings.popleft()
        since, before = self.readings[0]
        period = now - since
        day = int(self.clock() // 86400)
        if period < RAM_SHORT_PERIOD or stalled - before < RAM_SHORT_SHARE * period * 1_000_000 or day in self.days:
            return
        self.days = {d for d in self.days | {day} if d > day - RAM_SHORT_DAYS}
        self.vault.write_json(self.path, sorted(self.days))
        log.warning("short of RAM: programs waited %.1f s of the last %.0f s", (stalled - before) / 1_000_000, period)

    def short_days(self) -> int:
        day = int(self.clock() // 86400)
        return sum(day - RAM_SHORT_DAYS < d <= day for d in self.days)


class Thermal:
    def __init__(self, vault: Vault, path: Path, clock: Callable[[], float] = time.time) -> None:
        self.vault, self.path, self.clock = vault, path, clock
        self.hours: dict[int, list] = {}
        self._save_after: float | None = None
        self._saved_at = 0.0
        try:
            for h, *row in vault.read_json(path, []):
                self.hours[int(h)] = row if len(row) == 8 else [row[0], row[1], None, None, row[2], row[3], None, None]
        except (RestError, ValueError, TypeError, IndexError) as e:
            self.hours = {}
            log.warning("temperature history unreadable, starting with none: %s", e)

    def add(self, cpu: int | None, gpu: int | None) -> None:
        now = self.clock()
        hour = int(now // 3600)
        for at, value in ((0, cpu), (4, gpu)):
            if value is None:
                continue
            row = self.hours.setdefault(hour, [None, None, 0, 0] * 2)
            self._save_after = min(self._save_after or THERMAL_SAVE_MEAN_EVERY, THERMAL_SAVE_MEAN_EVERY)
            if row[at] is None or value < row[at]:
                row[at], self._save_after = value, THERMAL_SAVE_EVERY
            if row[at + 1] is None or value > row[at + 1]:
                row[at + 1], self._save_after = value, THERMAL_SAVE_EVERY
            if row[at + 3] is not None:
                row[at + 2] += value
                row[at + 3] += 1
        for old in [h for h in self.hours if h <= hour - THERMAL_HOURS]:
            del self.hours[old]
        if self._save_after is not None and now - self._saved_at >= self._save_after:
            self.vault.write_json(self.path, [[h, *row] for h, row in sorted(self.hours.items())])
            self._save_after, self._saved_at = None, now

    def frame(self) -> dict:
        hour = int(self.clock() // 3600)
        out: dict = {"t": "thermal", "hour": hour}
        for name, at in (("cpu", 0), ("gpu", 4)):
            rows = [self.hours.get(h) for h in range(hour - THERMAL_HOURS + 1, hour + 1)]
            bars = [
                [row[at], row[at + 1], round(row[at + 2] / row[at + 3]) if row[at + 3] else None]
                if row and row[at] is not None
                else None
                for row in rows
            ]
            if any(bars):
                out[name] = bars
        return out
