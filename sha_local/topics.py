# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Topics: the numbered threads of a person's chat, kept in `topics.json`.

Every chat item belongs to one topic (its `topic`, a number from 1, per person, never reused). A topic is opened by
the person (typing with it open in the app) or started by a message typed with every topic collapsed; sha can
send it to the background (a schedule: it wakes up on its own, inside the topic). This file is the one place a
topic's title, state and schedule live:

    {"next": N, "topics": {"<n>": {"n", "title", "first", "created", "last", "state", "seen", "news"?,
                                    "open_card"?, "schedule"?, "marked"?, "answers_since_title"?, "title_asks"?}}}

`state`: "" (a plain topic), "done" or "failed" (its schedule ended). Scheduled isn't a state: a topic with a
`schedule` not paused wakes on its own, whatever its state (`scheduled()`).
`last`: when anything last happened in it (an item in it, or a change the app is told of: a card, a run's state, a
schedule's check); `news`: the number of its latest item new to the person (sha's message or card);
`open_card`: the card waiting on the person, written only by cards.py. The app is told every change with a `topic`
item, and gets every topic at each sync: what the screen shows now comes from here, never from the app's cache.
"""

from __future__ import annotations

import asyncio
import copy
import json
import shutil
import time
from collections.abc import Callable
from contextvars import ContextVar
from pathlib import Path

FILE = "topics.json"
STEPS = "steps"
MAX_TITLE = 60
WRITE_WITHIN = 1.0  # seconds a change of a topic's last activity, seen mark, news or run's wait waits to be written

# The topic a run works in: every chat item published meanwhile belongs to it.
TOPIC: ContextVar[int | None] = ContextVar("sha_topic", default=None)
# Told when a topic's title, state or schedule changes: the channel sends the app a `topic` item.
WATCHERS: list[Callable[[object, dict], None]] = []


# Each account's topics.json as read once (this process is its only writer), and the accounts whose last change
# waits to be written, with the account to write it with.
KEPT: dict[Path, dict] = {}
UNWRITTEN: dict[Path, object] = {}
# Each topic's steps file (`steps/<n>.json`) as read once: its list of steps and the checkpoint of its counts.
STEPS_KEPT: dict[tuple[Path, int], dict] = {}


def load(account) -> dict:
    if account.dir not in KEPT:
        data = account.vault.read_json(account.dir / FILE, None) or {}
        KEPT[account.dir] = {"next": int(data.get("next", 1)), "topics": dict(data.get("topics") or {})}
    return KEPT[account.dir]


def save(account, data: dict, soon: bool = False) -> None:
    """`soon`: written within WRITE_WITHIN seconds with whatever changed meanwhile, or at the next save."""
    KEPT[account.dir] = data
    try:
        loop = asyncio.get_running_loop() if soon else None
    except RuntimeError:
        loop = None
    if loop is None:
        UNWRITTEN.pop(account.dir, None)
        account.vault.write(account.dir / FILE, _json(data))
    elif account.dir not in UNWRITTEN:
        UNWRITTEN[account.dir] = account
        loop.call_later(WRITE_WITHIN, write, account)


def _json(data: dict) -> bytes:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()


def write(account) -> None:
    """A change that waits, written now."""
    if UNWRITTEN.pop(account.dir, None) is not None and account.dir.exists():
        account.vault.write(account.dir / FILE, _json(KEPT[account.dir]))


def write_all() -> None:
    for account in list(UNWRITTEN.values()):
        write(account)


def get(account, n: int | None) -> dict | None:
    if not isinstance(n, int):
        return None
    return copy.deepcopy(load(account)["topics"].get(str(n)))


def all_topics(account) -> list[dict]:
    return sorted(copy.deepcopy(list(load(account)["topics"].values())), key=lambda e: e["n"])


def new(account, first: int = 0, title: str = "", now: float | None = None) -> int:
    """A new topic, its number given now."""
    data = load(account)
    n = data["next"]
    ts = int(time.time() if now is None else now)
    entry = {"n": n, "title": title[:MAX_TITLE], "first": first, "created": ts, "last": ts, "state": "", "seen": 0}
    data["topics"][str(n)] = entry
    data["next"] = n + 1
    save(account, data)
    for watcher in WATCHERS:
        watcher(account, entry)
    return n


def update(account, n: int, fn: Callable[[dict], dict], quiet: bool = False, soon: bool = False) -> dict | None:
    """Change one topic, with no await between read and write. Returns it as it is now, or None if there's none.
    A change the app is told of is something that happened in the topic: its `last` moves to now.
    `quiet`: the app isn't told and `last` stays (a mark, or its last activity, which the app sees in its items).
    `soon`: written within a second (`save`)."""
    data = load(account)
    entry = copy.deepcopy(data["topics"].get(str(n)))
    if entry is None:
        return None
    before = copy.deepcopy(entry)
    entry = fn(entry)
    if entry == before:
        return entry
    told = not quiet and {k: v for k, v in entry.items() if k != "last"} != {
        k: v for k, v in before.items() if k != "last"
    }
    if told:
        entry["last"] = max(int(entry.get("last", 0)), int(time.time()))
    data["topics"][str(n)] = entry
    save(account, data, soon=soon)
    entry = copy.deepcopy(entry)
    if told:
        for watcher in WATCHERS:
            watcher(account, entry)
    return entry


def route(account, wanted: object, first: int = 0) -> int:
    """The topic a message the person typed goes to: the one open in their app (`wanted`), or a new one when every
    topic was collapsed."""
    if isinstance(wanted, int) and not isinstance(wanted, bool) and get(account, wanted) is not None:
        return wanted
    return new(account, first)


VOICE_TITLE = "Voice"


def voice(account) -> int:
    """The person's one voice topic, where all that they say goes: made the first
    time, and again after they deleted it. Its title is its own: the model doesn't rename it."""
    for entry in all_topics(account):
        if entry.get("voice"):
            return entry["n"]
    n = new(account, first=account.seq + 1, title=VOICE_TITLE)
    update(account, n, lambda e: {**e, "voice": True, "named": True}, quiet=True)
    return n


def see(account, n: int, seq: int) -> int | None:
    """The person saw topic n up to item `seq` on one of their devices: it only moves on. The new
    mark, or None if there's no such topic."""
    entry = update(account, n, lambda e: {**e, "seen": max(int(e.get("seen", 0)), seq)}, quiet=True, soon=True)
    return None if entry is None else int(entry["seen"])


def item_shown(account, item: dict) -> None:
    """An item went out in its topic: whatever it is (a message, a card or its answer, a run's row, a ✓ line, a
    note), the topic's `last` moves to it, and sha's message or card moves its `news`."""
    n = item.get("topic")
    t = item.get("t")
    if t == "topic" or not isinstance(n, int) or isinstance(n, bool) or n <= 0:
        return
    news = t == "approval" or (
        t == "msg" and item.get("role") == "sha" and bool(str(item.get("text") or "").strip() or item.get("image"))
    )

    def fn(e: dict) -> dict:
        e = {**e, "last": max(int(e.get("last", 0)), int(item.get("ts", 0)))}
        if news:
            e = {**e, "news": max(int(e.get("news", 0)), int(item["seq"]))}
        return e

    update(account, n, fn, quiet=True, soon=True)


def touch(account, n: int, ts: float | None = None) -> None:
    """Something happened in topic n: it moves to the end of its day in the app."""
    stamp = int(time.time() if ts is None else ts)
    update(account, n, lambda e: {**e, "last": stamp}, quiet=True, soon=True)


def set_title(account, n: int, title: str, named: bool = False) -> dict | None:
    """`named`: the person chose it (asked sha to rename the topic): the model's title at the end of each request no
    longer replaces it."""
    title = " ".join(title.split())[:MAX_TITLE]
    if not title:
        return get(account, n)
    return update(account, n, lambda e: {**e, "title": title, **({"named": True} if named else {})})


def set_prompt(account, n: int, bar: dict, scale: float | None, quiet: bool = False) -> dict | None:
    """The topic's context bar as it stands (`bar`: its window, its tokens by part, its last call's prompt tokens
    cached and read anew, whether its request was refused as full), for after a restart. `scale`: the topic's ratio
    of counted to estimated tokens; None keeps the one it has."""
    prompt: dict = {"window": int(bar["window"]), "parts": bar["parts"]}
    for k in ("cached", "new"):
        v = bar.get(k)
        if isinstance(v, int) and v >= 0:
            prompt[k] = v
    if bar.get("full"):
        prompt["full"] = True
    kept = {"prompt": prompt, **({} if scale is None else {"scale": scale})}
    return update(account, n, lambda e: {**{k: v for k, v in e.items() if k != "used"}, **kept}, quiet=quiet)


def mark(account, n: int, marked: bool) -> dict | None:
    def fn(e: dict) -> dict:
        e = {k: v for k, v in e.items() if k != "marked"}
        return {**e, "marked": True} if marked else e

    entry = update(account, n, fn, quiet=True)
    if entry is not None:
        for watcher in WATCHERS:
            watcher(account, entry)
    return entry


def answered(account, n: int) -> dict | None:
    """The person wrote in it: a schedule's end is old news."""
    return update(account, n, lambda e: {**e, "state": ""} if e.get("state") in ("done", "failed") else e)


def clear(account) -> None:
    """Every topic goes, and whatever they were checking on (Clear history); numbers carry on."""
    save(account, {"next": load(account)["next"], "topics": {}})
    for key in [k for k in STEPS_KEPT if k[0] == account.dir]:
        del STEPS_KEPT[key]
    shutil.rmtree(account.dir / STEPS, ignore_errors=True)


def remove(account, n: int) -> dict | None:
    """Topic n goes from the list, with its schedule and its steps (the person's Delete topic). Returns it as it
    was."""
    data = load(account)
    gone = data["topics"].pop(str(n), None)
    if gone is not None:
        save(account, data)
        STEPS_KEPT.pop((account.dir, n), None)
        steps_file(account, n).unlink(missing_ok=True)
    return gone


def steps_file(account, n: int) -> Path:
    return account.dir / STEPS / f"{n}.json"


def kept_steps(account, n: int) -> dict:
    """Topic n's steps file as kept: `steps`, its last steps for the context bar, oldest first, and `spent`, the
    sums of its counts up to a place in its transcript (`at`: bytes and records)."""
    key = (account.dir, n)
    if key not in STEPS_KEPT:
        data = account.vault.read_json(steps_file(account, n), None) or {}
        STEPS_KEPT[key] = {
            "steps": list(data.get("steps") or []),
            **({"spent": data["spent"]} if "spent" in data else {}),
        }
    return STEPS_KEPT[key]


def steps(account, n: int) -> list[list]:
    """Topic n's last steps: the list itself, which the caller extends."""
    return kept_steps(account, n)["steps"]


def keep_steps(account, n: int, spent: dict | None = None) -> None:
    """Topic n's steps, and the checkpoint of its counts when given, written to its file."""
    if get(account, n) is None:
        return
    data = kept_steps(account, n)
    if spent is not None:
        data["spent"] = spent
    steps_file(account, n).parent.mkdir(mode=0o700, exist_ok=True)
    account.vault.write(steps_file(account, n), _json(data))


def forget_spent(account, n: int) -> None:
    """Topic n's transcript was rewritten: the checkpoint of its counts no longer applies."""
    data = kept_steps(account, n)
    if data.pop("spent", None) is not None:
        account.vault.write(steps_file(account, n), _json(data))


def scheduled(entry: dict) -> bool:
    """It wakes on its own: a schedule, not paused (whatever its state)."""
    s = entry.get("schedule")
    return bool(s) and not s.get("paused")


def is_voice(account, n: int | None) -> bool:
    return bool((get(account, n) or {}).get("voice"))


def for_app(account, entry: dict) -> dict:
    """A topic as the app's `topic` item carries it: its state and, if scheduled, when it wakes."""
    out = {
        "topic": entry["n"],
        "title": entry.get("title", ""),
        "state": entry.get("state", ""),
        "last": entry.get("last", 0),
        "seen": entry.get("seen", 0),
        "news": entry.get("news", 0),
        "open_card": entry.get("open_card"),
    }
    if entry.get("marked"):
        out["marked"] = True
    if entry.get("voice"):
        out["voice"] = True
    if isinstance(entry.get("run"), dict):  # what runs in it now
        out["run"] = entry["run"]
    if isinstance(entry.get("prompt"), dict):
        history = steps(account, entry["n"])
        out["prompt"] = {**entry["prompt"], **({"history": [list(p) for p in history]} if history else {})}
    s = entry.get("schedule")
    if s:
        out["schedule"] = {
            "waiting_for": s.get("title", ""),
            "prompt": s.get("prompt", ""),
            "done_when": s.get("done_when", ""),
            "every": s.get("every", 0) * 60,
            **({"at": s["at"]} if s.get("at") else {}),
            **({"repeat": s.get("repeat") or "daily"} if s.get("at") else {}),
            "next": s.get("next", 0),
            "paused": bool(s.get("paused")),
            **({"starting": True} if s.get("now") else {}),  # a Run now waiting for the model
        }
    return out
