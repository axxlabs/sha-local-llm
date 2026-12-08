# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""Topics (SPEC §4.1, §7.4): the numbered threads of a person's chat, kept in `topics.json`.

Every chat item belongs to one topic (its `topic`, a number from 1, per person, never reused). A topic is opened by
the person (typing with it open in the app) or started by a message typed with every topic collapsed; sha can
send it to the background (a schedule: it wakes up on its own, inside the topic). This file is the one place a
topic's title, state and schedule live:

    {"next": N, "topics": {"<n>": {"n", "title", "first", "created", "last", "state", "seen", "news"?,
                                    "open_card"?, "question"?, "schedule"?, "shown_from"?, "cut"?}}}

`state`: "" (a plain topic), "waiting" (it waits on the person: a question or a card), "done" or "failed" (its
schedule ended). Scheduled isn't a state: a topic with a `schedule` not paused wakes on its own, whatever its state,
so one can wait on the person and keep checking (`scheduled()`).
`last`: when anything last happened in it (an item in it, or a change the app is told of: a card, a run's state, a
schedule's check); `news`: the number of its latest item new to the person (sha's message or card);
`open_card`: the card waiting on the person, written only by cards.py; `shown_from`: where the turns the model is
shown start, after the first exchange, once the topic was cut (context.fit_topic), and `cut`: how many hidden turns
the person was told of. The app is told every change with a `topic` item, and gets every topic at each sync: what
the screen shows now comes from here, never from the app's cache (SPEC §6.6).
"""

from __future__ import annotations

import time
from collections.abc import Callable
from contextvars import ContextVar

FILE = "topics.json"
STATES = ("", "waiting", "done", "failed")
MAX_TITLE = 60
MAX_QUESTION = 200

# The topic a run works in: every chat item published meanwhile belongs to it (SPEC §4.1).
TOPIC: ContextVar[int | None] = ContextVar("sha_topic", default=None)
# Told when a topic's title, state or schedule changes: the channel sends the app a `topic` item (SPEC §6.5).
WATCHERS: list[Callable[[object, dict], None]] = []


def load(account) -> dict:
    data = account.vault.read_json(account.dir / FILE, None) or {}
    return {"next": int(data.get("next", 1)), "topics": dict(data.get("topics") or {})}


def save(account, data: dict) -> None:
    account.vault.write_json(account.dir / FILE, data)


def get(account, n: int | None) -> dict | None:
    if not isinstance(n, int):
        return None
    return load(account)["topics"].get(str(n))


def all_topics(account) -> list[dict]:
    return sorted(load(account)["topics"].values(), key=lambda e: e["n"])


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


def update(account, n: int, fn: Callable[[dict], dict], quiet: bool = False) -> dict | None:
    """Change one topic, with no await between read and write. Returns it as it is now, or None if there's none.
    A change the app is told of is something that happened in the topic: its `last` moves to now (SPEC §7.4.10).
    `quiet`: the app isn't told and `last` stays (a mark, or its last activity, which the app sees in its items)."""
    data = load(account)
    entry = data["topics"].get(str(n))
    if entry is None:
        return None
    before = dict(entry)
    entry = fn(dict(entry))
    if entry == before:
        return entry
    told = not quiet and {k: v for k, v in entry.items() if k != "last"} != {
        k: v for k, v in before.items() if k != "last"
    }
    if told:
        entry["last"] = max(int(entry.get("last", 0)), int(time.time()))
    data["topics"][str(n)] = entry
    save(account, data)
    if told:
        for watcher in WATCHERS:
            watcher(account, entry)
    return entry


def route(account, wanted: object, first: int = 0) -> int:
    """The topic a message the person typed goes to: the one open in their app (`wanted`), or a new one when every
    topic was collapsed (SPEC §4.1.23-24)."""
    if isinstance(wanted, int) and not isinstance(wanted, bool) and get(account, wanted) is not None:
        return wanted
    return new(account, first)


def see(account, n: int, seq: int) -> int | None:
    """The person saw topic n up to item `seq` on one of their devices (SPEC §4.1.25-28): it only moves on. The new
    mark, or None if there's no such topic."""
    entry = update(account, n, lambda e: {**e, "seen": max(int(e.get("seen", 0)), seq)}, quiet=True)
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

    update(account, n, fn, quiet=True)


def touch(account, n: int, ts: float | None = None) -> None:
    """Something happened in topic n: it moves to the end of its day in the app (SPEC §7.4.10-25)."""
    stamp = int(time.time() if ts is None else ts)
    update(account, n, lambda e: {**e, "last": stamp}, quiet=True)


def set_title(account, n: int, title: str, named: bool = False) -> dict | None:
    """`named`: the person chose it (asked sha to rename the topic): the model's title at the end of each request no
    longer replaces it."""
    title = " ".join(title.split())[:MAX_TITLE]
    if not title:
        return get(account, n)
    return update(account, n, lambda e: {**e, "title": title, **({"named": True} if named else {})})


def set_prompt(account, n: int, parts: list[list], window: int, cache: dict | None = None) -> dict | None:
    """What the topic's latest request's last model call held, by part, the window it fits in, and its prompt
    tokens cached and read anew (`cache`: `cached`, `new`), for the bar's tip after a restart (SPEC §7.4.40-42,
    §7.4.128)."""
    prompt: dict = {"window": int(window), "parts": parts}
    for k in ("cached", "new"):
        v = (cache or {}).get(k)
        if isinstance(v, int) and v >= 0:
            prompt[k] = v
    return update(account, n, lambda e: {**{k: v for k, v in e.items() if k != "used"}, "prompt": prompt})


def wait_on_person(account, n: int, question: str) -> dict | None:
    """Its last answer needs the person's reply: it shows under Needs input, with the question's first line."""
    first = next((x.strip() for x in question.strip().splitlines() if x.strip()), "")[:MAX_QUESTION]
    return update(account, n, lambda e: {**e, "state": "waiting", "question": first})


def answered(account, n: int) -> dict | None:
    """The person wrote in it: it no longer waits on them, and a schedule's end is old news."""

    def fn(e: dict) -> dict:
        e = {k: v for k, v in e.items() if k != "question"}
        if e.get("state") in ("waiting", "done", "failed"):
            e["state"] = ""
        return e

    return update(account, n, fn)


def clear(account) -> None:
    """Every topic goes, and whatever they were checking on (Clear history, SPEC §3.8.10-15); numbers carry on."""
    save(account, {"next": load(account)["next"], "topics": {}})


def remove(account, n: int) -> dict | None:
    """Topic n goes from the list, with its schedule (the person's Delete topic). Returns it as it was."""
    data = load(account)
    gone = data["topics"].pop(str(n), None)
    if gone is not None:
        save(account, data)
    return gone


def scheduled(entry: dict) -> bool:
    """It wakes on its own: a schedule, not paused (whatever its state)."""
    s = entry.get("schedule")
    return bool(s) and not s.get("paused")


def active(account) -> list[dict]:
    """The topics that go on without the person in them: scheduled, or waiting on them."""
    return [e for e in all_topics(account) if scheduled(e) or e.get("state") == "waiting"]


def for_app(entry: dict) -> dict:
    """A topic as the app's `topic` item carries it (SPEC §6.5): its state and, if scheduled, when it wakes."""
    out = {
        "topic": entry["n"],
        "title": entry.get("title", ""),
        "state": entry.get("state", ""),
        "last": entry.get("last", 0),
        "seen": entry.get("seen", 0),
        "news": entry.get("news", 0),
        "open_card": entry.get("open_card"),  # always there: an app tells this computer by it (SPEC §6.6)
    }
    if entry.get("question"):
        out["question"] = entry["question"]
    if isinstance(entry.get("run"), dict):  # what runs in it now (SPEC §3.3 "Run state")
        out["run"] = entry["run"]
    if isinstance(entry.get("prompt"), dict):
        out["prompt"] = entry["prompt"]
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
            "checks": s.get("checks", 0),
            "paused": bool(s.get("paused")),
            **({"starting": True} if s.get("now") else {}),  # a Run now waiting for the model
        }
    return out


def context_lines(account) -> list[str]:
    """The active topics, for the model's <context> (SPEC §4.1.35-36)."""
    out = []
    for e in active(account):
        what = ", ".join(
            w
            for w, on in (("waiting on the user", e.get("state") == "waiting"), ("checking on its own", scheduled(e)))
            if on
        )
        out.append(f"- topic {e['n']}: {e.get('title') or '(untitled)'} ({what})")
    return out
