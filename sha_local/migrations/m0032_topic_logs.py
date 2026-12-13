# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Each topic's turns (`context.json`) become the start of its log (`logs/<topic>/topic.jsonl`), as what was stored
for them, then `context.json` goes."""

from __future__ import annotations

import datetime as dt
import json

from ..dates import tz
from ..markers import neutralise

CONTEXT = "context.json"
NOT_KEPT = "[result not kept]"
RESULT_CUT = "[sha: result cut. Its start:]"
NOTES = "[sha's notes from this request:\n{text}]"


def _accounts(vault):
    root = vault.root / "accounts"
    return [p for p in sorted(root.iterdir()) if p.is_dir() and (p / CONTEXT).exists()] if root.exists() else []


def _zone() -> str:
    from ..config import HOME_CONFIG, Config

    for path in (None, HOME_CONFIG):
        try:
            return Config.load(path).timezone
        except Exception:
            continue
    return "UTC"


def _time(turn: dict) -> float:
    stamp = turn.get("t", turn.get("ts"))
    if isinstance(stamp, int | float):
        return float(stamp)
    try:
        return dt.datetime.fromisoformat(str(stamp)).timestamp()
    except ValueError:
        return 0.0


def _date_line(t: float, zone: str) -> str:
    if not t:
        return ""
    when = dt.datetime.fromtimestamp(t, tz(zone))
    return (
        f"Date: {when.strftime('%d/%m/%Y %H:%M')} ({when.strftime('%Y-%m-%d')} in tools), a {when.strftime('%A')} "
        f"({zone}).\n"
    )


def _arguments(args: object) -> str:
    try:
        value = json.loads(str(args or "{}"))
    except ValueError:
        return "{}"
    return neutralise(json.dumps(value, ensure_ascii=False)) if isinstance(value, dict) else "{}"


def _result(step: dict) -> str:
    mine = [RESULT_CUT] if step.get("cut") else []
    lines = [str(step["result"])] if step.get("result") else []
    if not lines and not step.get("did"):
        mine = [NOT_KEPT]
        lines = [f"failed: {step['error']}"] if step.get("error") else []
    lines += [f"did: {d}" for d in step.get("did") or []]
    return "\n".join([*mine, *([neutralise("\n".join(lines))] if lines else [])])


def _steps(turn: dict, n: int) -> list[dict]:
    out: list[dict] = []
    pending: list[dict] = []
    for k, step in enumerate(s for s in turn.get("steps") or [] if isinstance(s, dict)):
        if step.get("kind") == "model" and step.get("calls"):
            ids = [f"h{n}s{k}c{c}" for c in range(len(step["calls"]))]
            calls = [
                {
                    "id": i,
                    "type": "function",
                    "function": {"name": c.get("name", ""), "arguments": _arguments(c.get("args"))},
                }
                for i, c in zip(ids, step["calls"], strict=True)
            ]
            reasoning = neutralise(str(step.get("reasoning") or ""))
            message = {"role": "assistant", "content": neutralise(str(step.get("text") or "")), "tool_calls": calls}
            pending = [{"role": "tool", "tool_call_id": i, "content": NOT_KEPT} for i in ids]
            out += [{**message, **({"reasoning_content": reasoning} if reasoning else {})}, *pending]
        elif step.get("kind") == "tool" and pending:
            pending.pop(0)["content"] = _result(step)
    return out


def _record(turn: dict) -> str:
    record = turn.get("record")
    if turn.get("steps") or not isinstance(record, list) or not record:
        return ""
    return "\n\n[sha's record of what this request did:\n" + "\n".join(f"- {d}" for d in record) + "]"


def _messages(turns: list[dict], zone: str) -> list[tuple[float, dict]]:
    out: list[tuple[float, dict]] = []
    for n, turn in enumerate(turns):
        t = _time(turn)
        if turn.get("role") != "assistant":
            out.append((t, {"role": "user", "content": _date_line(t, zone) + str(turn.get("content") or "")}))
            continue
        out += [(t, m) for m in _steps(turn, n)]
        if notes := str(turn.get("notes") or "").strip():
            out.append((t, {"role": "user", "content": NOTES.format(text=neutralise(notes))}))
        out.append((t, {"role": "assistant", "content": str(turn.get("content") or "") + _record(turn)}))
    while out and out[0][1]["role"] != "user":
        out.pop(0)
    return out


def needed(vault) -> bool:
    return bool(_accounts(vault))


def run(vault) -> None:
    zone = _zone()
    for d in _accounts(vault):
        data = vault.read_json(d / CONTEXT, None)
        turns = [t for t in (data or {}).get("turns") or [] if isinstance(t, dict)]
        for topic in dict.fromkeys(t.get("topic") for t in turns if isinstance(t.get("topic"), int) and t["topic"] > 0):
            mine = [t for t in turns if t.get("topic") == topic]
            records = [
                json.dumps({"ts": t, "message": m}, ensure_ascii=False).encode() for t, m in _messages(mine, zone)
            ]
            path = d / "logs" / str(topic) / "topic.jsonl"
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            vault.rewrite(path, records)
        (d / CONTEXT).unlink()
