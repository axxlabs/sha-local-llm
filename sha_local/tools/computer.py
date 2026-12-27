# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
from __future__ import annotations

from collections.abc import Awaitable, Callable

from ..remote import LOCAL
from .registry import TOPIC, Registry, Tool, ToolContext, ToolResult, params

READ: Callable[[], Awaitable[tuple[dict, dict, dict]]] | None = None


def _gb(mib: float) -> str:
    return f"{mib / 1024:.1f} GB"


def _mb(mib: float) -> str:
    return f"{round(mib):,} MB"


def _part(name: str, now: dict, bars: list | None) -> str:
    out = [f"{now['load']}%" if "load" in now else "", f"{now['temp']} °C now" if "temp" in now else ""]
    if read := [bar for bar in bars or [] if bar]:
        out.append(f"lowest {min(b[0] for b in read)} °C, highest {max(b[1] for b in read)} °C in 10 days")
    return f"{name}: " + ", ".join(p for p in out if p)


def _model(m: dict, vram: float | None) -> list[str]:
    state = "" if m["state"] == "loaded" else f" ({m['state']})"
    out = [f"Model held: {m['id']}{state}" + (", CPU only" if m["device"] == "cpu" else "")]
    if layers := m.get("layers"):
        out.append(f"Layers in RAM: {layers['ram']} of {layers['total']}")
    if seats := m.get("in_use"):
        out.append(f"Slots in use: {seats['used']} of {seats['total']}")
    parts = {"Layers VRAM": "weights_mem", "Context VRAM": "context_mem", "Compute VRAM": "compute_mem"}
    out += [f"{label}: {_mb(m[key]['card'])}" for label, key in parts.items() if key in m]
    if vram is not None and all(key in m for key in parts.values()):
        out.append(f"Other VRAM: {_mb(vram * 1024 - sum(m[key]['card'] for key in parts.values()))}")
    if m.get("ngram"):
        out.append(f"N-grams: {_gb(m['ngram'])} RAM")
    return out


def _setting(name: str, entry: dict, show: Callable = str) -> str:
    want = f" (to {show(entry['want'])} when idle)" if "want" in entry else ""
    return f"{name}: {show(entry['value'])}{want}"


def _settings(listing: dict) -> list[str]:
    names = {c["id"]: c["name"] for c in listing["choices"]}
    out = [f"Model setting: {names.get(listing['current'], listing['current'])}"]
    if "vision" in listing:
        out.append(_setting("Read images in RAM", listing["vision"], lambda v: "On" if v == "ram" else "Off"))
    if "slots" in listing:
        out.append(_setting("Requests at once", listing["slots"]))
    if "cache" in listing:
        out.append(_setting("Prompt cache", listing["cache"], lambda v: f"{_gb(v)} RAM"))
        out[-1] += f", most {_gb(listing['cache']['max'])} RAM"
        if short := listing["cache"].get("short_days"):
            out.append(f"Short of RAM on {short} of the last 7 days")
    if "thinking" in listing:
        out.append(_setting("Reader thinking", listing["thinking"], str.capitalize))
    if remote := listing.get("remote"):
        out.append(
            "Agents: "
            + ", ".join(f"{a['name']} {'Local' if a['model'] == LOCAL else a['model']}" for a in remote["agents"])
        )
    return out


def text(stats: dict, thermal: dict, listing: dict) -> str:
    out = []
    if cpu := stats.get("cpu"):
        out.append(_part("CPU", cpu, thermal.get("cpu")))
    if gpu := stats.get("gpu"):
        out.append(_part("GPU", gpu, thermal.get("gpu")))
    if mem := stats.get("mem"):
        out.append(f"RAM: {mem['used']} GB of {mem['total']} GB")
    if gpu:
        out.append(f"VRAM: {gpu['mem']} GB of {gpu['mem_total']} GB")
    if model := stats.get("model"):
        out += _model(model, gpu["mem"] if gpu else None)
    else:
        out.append("Model held: none")
    return "\n".join(out + _settings(listing))


async def computer_state(args: dict, ctx: ToolContext) -> ToolResult:
    if READ is None:
        return ToolResult("The readings of the computer are not ready. Call computer_state again later.", error=True)
    return ToolResult(text(*await READ()))


def register(reg: Registry) -> None:
    reg.add(
        Tool(
            "computer_state",
            "Read the load, the temperatures, the RAM and the VRAM of this computer, the use of them by the local "
            "model, and the model settings.",
            params(),
            computer_state,
        ),
        TOPIC,
    )
