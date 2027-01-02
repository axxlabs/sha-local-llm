# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Topics that wait: a topic sent to the background wakes up on its own, inside itself.

When the work has to wait (a reply, a delivery, a page changing, a time), the model schedules the topic it's working
in (`create_scheduled_topic`, a card: a change that outlives the run is a `send`): what it
waits for, what each wakeup does, when (every so many minutes, at least 5; or at given times: once, daily, weekly
or monthly) and what ends it (or never). What runs is what the card showed. Only the card or the person's own edit
changes the brief; a wakeup never does. The model moves its own next check with `topic_next_check`, never sooner
than 5 minutes after the last. The schedule is the topic's own (topics.json).
A wakeup starts when it is due and its topic has no run, the most overdue first, one at each look. A schedule
with a watch runs its read calls first, with no model; the assistant runs, on the topic's log, only when what they
gave changed since the last check. A schedule without one runs the assistant in a log of its own, and its answer
goes to the topic. The computer (`ran`) writes the schedule's state.
"""

from __future__ import annotations

import asyncio
import calendar
import datetime as dt
import json
import logging
import re
import time
from zoneinfo import ZoneInfo

from .. import dates, grants, logs, messages, topics
from ..accounts import Account
from ..approvals import Field
from ..policy import addresses
from ..policy.gate import Action
from . import guard, trust
from .registry import (
    EXTRACT,
    FILTER,
    FROM,
    READING_PARAMS,
    TOPIC,
    Registry,
    Tool,
    ToolContext,
    ToolResult,
    brief_of,
    params,
    string,
)
from .scopes import brief

log = logging.getLogger("sha.background")

MAX_SCHEDULED = 20
MIN_EVERY = 5  # minutes
MAX_EVERY = 7 * 24 * 60
MAX_AHEAD = 366 * 86400
MAX_TITLE = 120
CHECK_EVERY = 30.0
NOW_EVERY = 1.0  # while a Run now waits for its topic's run to end
MAX_AT = 6
REPEATS = ("once", "daily", "weekly", "monthly")
DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
SPAN = {"once": 1440, "daily": 1440, "weekly": 7 * 1440, "monthly": 30 * 1440}  # minutes, for "later than planned"
NEVER = "never"
WAKE_RULES = (
    "End of the schedule reached or out of reach: topic_stop. Work that needs the user's reply: topic_pause, then "
    "ask. Nothing new: NONE. Else only what changed, the most important first.]"
)
WAKE = (
    "[This topic woke up on its own{late}. The user does not see this run.]\n"
    "Waiting for: {title}\n\nWhat to do: {prompt}\n\nDone when: {done_when}\n\n"
    "[sha: do the work now, from the sources, never from memory. " + WAKE_RULES
)
CHECKED = (
    "[This topic woke up on its own, check {n}. The user does not see this run. The watch gave:]\n\n{read}\n\n"
    "[sha: continue from these results, as the schedule and this topic say. " + WAKE_RULES
)
MAX_WATCH = 5
WATCH_FORM = f"watch: a list of 1 to {MAX_WATCH} read calls, each with tool, args and, when the tool has it, {EXTRACT}."
WATCHED_WEB = ("web_search", "web_open")
NOT_WATCHED = "watch: {tool} is not a read tool. A watch takes only read tools."
WATCH_CALL = "{tool} {args}"
WATCH_BRIEF = "\nbrief: {brief}"


def watch_of(value, ctx: ToolContext) -> list[dict] | str:
    if value in (None, []):
        return []
    if not isinstance(value, list) or len(value) > MAX_WATCH:
        return WATCH_FORM
    calls = []
    for call in value:
        tool, args = (call.get(k) for k in ("tool", "args")) if isinstance(call, dict) else ("", "")
        if not isinstance(tool, str) or not isinstance(args, dict | None):
            return WATCH_FORM
        reading = ctx.reading(tool)
        if reading is None or (tool.startswith("web_") and tool not in WATCHED_WEB):
            return NOT_WATCHED.format(tool=tool)
        if not reading:
            calls.append({"tool": tool, "args": args or {}})
            continue
        said = brief_of(call)
        if not said:
            return WATCH_FORM
        narrowing = {k: call[k].strip() for k in (FROM, FILTER) if isinstance(call.get(k), str) and call[k].strip()}
        calls.append({"tool": tool, "args": args or {}, "brief": _prompt(said), **narrowing})
    return calls


def watch_words(calls: list[dict]) -> list[str]:
    return [
        WATCH_CALL.format(tool=c["tool"], args=json.dumps(c["args"], ensure_ascii=False))
        + (WATCH_BRIEF.format(brief=c["brief"]) if c.get("brief") else "")
        for c in calls
    ]


# ---- the schedule, in its topic


def schedule_of(account: Account, n: int) -> dict | None:
    entry = topics.get(account, n)
    return (entry or {}).get("schedule")


def change(account: Account, n: int, fn) -> dict | None:
    """Change topic n's schedule (fn returns the new one, or None to end it). Returns the topic as it is now."""

    def edit(e: dict) -> dict:
        if not e.get("schedule"):
            return e
        s = fn(dict(e["schedule"]))
        if s is None:
            return {k: v for k, v in e.items() if k != "schedule"}
        return {**e, "schedule": s}

    return topics.update(account, n, edit)


def run_now(account: Account, n: int) -> bool:
    """The person's Run now: an extra wakeup at once. The planned next one keeps its time. False if the topic has
    no schedule."""
    if schedule_of(account, n) is None:
        return False
    change(account, n, lambda s: {**s, "now": True, "paused": False})
    return True


def stop(account: Account, n: int) -> dict | None:
    """The schedule ends (the person's Stop, or the model's topic_stop): the topic is a plain one again."""
    if schedule_of(account, n) is None:
        return None
    return change(account, n, lambda s: None)


def resume(account: Account, n: int) -> None:
    """The person answered in a topic whose wakeups waited on them: they go on, from now."""
    s = schedule_of(account, n)
    if s and s.get("paused"):
        nxt = next_check(s, time.time())
        if nxt is None:
            stop(account, n)  # a once whose time passed: the person's answer is the rest of it
        else:
            change(account, n, lambda s: {**s, "paused": False, "next": nxt})


def _urls(text: str) -> list[str]:
    return list(dict.fromkeys(u.rstrip(".,;:!?") for u in addresses.URL_IN_TEXT.findall(text or "")))


def every_words(minutes: int) -> str:
    if minutes % 1440 == 0:
        return "1 day" if minutes == 1440 else f"{minutes // 1440} days"
    if minutes % 60 == 0:
        return "1 hour" if minutes == 60 else f"{minutes // 60} hours"
    return f"{minutes} minutes"


def repeat_of(s: dict) -> str:
    """once, daily, weekly or monthly; "" for an interval. A schedule from before repeats with times is daily."""
    return s.get("repeat") or ("daily" if s.get("at") else "")


def schedule_words(s: dict) -> str:
    """'every 30 minutes', 'every day at 08:00 and 18:00', 'every week on Mon 08:00', 'once on 2026-12-24 09:00'."""
    repeat, times = repeat_of(s), " and ".join(s.get("at", []))
    if repeat == "daily":
        return f"every day at {times}"
    if repeat == "weekly":
        return f"every week on {times}"
    if repeat == "monthly":
        return "every month on day " + " and ".join(t.replace(" ", " at ") for t in s["at"])
    if repeat == "once":
        return f"once on {times}"
    return "every " + every_words(s["every"])


def checks_line(s: dict) -> str:
    """The schedule as one line, as the strip's Edit reads it back (parse_checks)."""
    repeat = repeat_of(s)
    return f"{repeat} {', '.join(s['at'])}" if repeat else f"every {s['every']} minutes"


def describe(n: int, s: dict, tz: ZoneInfo) -> str:
    nxt = dates.for_model(dt.datetime.fromtimestamp(s["next"], tz))
    return (
        f"topic {n}, waiting for {s['title']}: {schedule_words(s)}, done when: {s['done_when']}, next check {nxt}, "
        f"{s.get('checks', 0)} checks so far."
    )


# ---- validation


def _clean(value) -> str:
    return " ".join(str(value or "").split())


def _prompt(value) -> str:
    return "\n".join(" ".join(line.split()) for line in str(value or "").strip().splitlines())


def _every(value) -> tuple[int | None, str]:
    try:
        minutes = round(float(value))
    except (TypeError, ValueError):
        return None, "every_minutes must be a number of minutes"
    if minutes < MIN_EVERY:
        return None, f"check at most every {MIN_EVERY} minutes"
    if minutes > MAX_EVERY:
        return None, "check at least once a week"
    return minutes, ""


ITEM = re.compile(
    r"^(?:(?:(\d{4})-(\d{1,2})-(\d{1,2})|([a-z]{3})[a-z]*|(\d{1,2})(?:st|nd|rd|th)?)(?:[\s,]+|t)(?:at\s+)?)?"
    r"([01]?\d|2[0-3])[:h.]([0-5]\d)$"
)


def _day_fits(repeat: str, day: dt.date, on: str) -> bool:
    if repeat == "weekly":
        return DAYS[day.weekday()] == on
    if repeat == "monthly":  # the 31st is the last day in a shorter month
        return day.day == min(int(on), calendar.monthrange(day.year, day.month)[1])
    return True


def _next_of(repeat: str, item: str, tz: ZoneInfo, now: float) -> float | None:
    """An item's next time after now ("2026-12-24 09:00", "08:00", "Mon 08:00", "15 08:00"), or None."""
    *on, hm = item.split()
    h, m = (int(x) for x in hm.split(":"))
    if repeat == "once":
        when = dt.datetime.combine(dt.date.fromisoformat(on[0]), dt.time(h, m), tz).timestamp()
        return when if when > now + 30 else None
    today = dt.datetime.fromtimestamp(now, tz).date()
    for k in range(0, 63):
        day = today + dt.timedelta(days=k)
        if _day_fits(repeat, day, on[0] if on else ""):
            when = dt.datetime.combine(day, dt.time(h, m), tz).timestamp()
            if when > now + 30:
                return when
    return None


def _items(value) -> list[str]:
    items = value if isinstance(value, list) else re.split(r"[,;\n]+", str(value or ""))
    return [str(i).strip() for i in items if str(i).strip()]


def _when(repeat: str, value, tz: ZoneInfo, now: float) -> tuple[list[str] | None, str]:
    """The times for a repeat, each as it's kept: once "2026-12-24 09:00", daily "08:00", weekly "Mon 08:00",
    monthly "15 08:00"; None with why when one doesn't fit."""
    out = []
    for item in _items(value):
        m = ITEM.match(item.lower().removeprefix("at ").strip())
        if not m:
            return None, f"{item!r} isn't a time: give it as YYYY-MM-DD HH:MM"
        y, mo, d, name, dom, h, mi = m.groups()
        hm = f"{int(h):02d}:{mi}"
        try:
            date = dt.date(int(y), int(mo), int(d)) if y else None
        except ValueError:
            return None, f"{item!r} isn't a date"
        weekday = name.title() if name else DAYS[date.weekday()] if date else ""
        if name and weekday not in DAYS:
            return None, f"{item!r} isn't a day of the week"
        if repeat == "daily":
            out.append(hm)
        elif repeat == "weekly":
            if not weekday:
                return None, f"{item!r}: give the day, like YYYY-MM-DD HH:MM"
            out.append(f"{weekday} {hm}")
        elif repeat == "monthly":
            day = int(dom) if dom else date.day if date else 0
            if not 1 <= day <= 31:
                return None, f"{item!r}: give the day, like YYYY-MM-DD HH:MM"
            out.append(f"{day} {hm}")
        else:  # once: a time without a date is its next one
            if date is None:
                kind, on = ("weekly", weekday) if name else ("monthly", dom) if dom else ("daily", "")
                when = _next_of(kind, f"{on} {hm}".strip(), tz, now)
                date = dt.datetime.fromtimestamp(when, tz).date() if when else None
            if date is None:
                return None, f"{item!r} isn't a time"
            text = f"{date.isoformat()} {hm}"
            when = _next_of("once", text, tz, now)
            if when is None:
                return None, f"{text} has passed"
            if when > now + MAX_AHEAD:
                return None, f"{text} is more than a year away"
            out.append(text)
    if not out:
        return None, "give at least one time, as YYYY-MM-DD HH:MM"
    if len(set(out)) > MAX_AT:
        return None, f"at most {MAX_AT} times"
    return sorted(set(out)), ""


def _planned(s: dict, now: float) -> float | None:
    """Its next planned time after `now`: its next time (in its own time zone), or its interval; None when a once
    has no time left."""
    repeat = repeat_of(s)
    if not repeat:
        return now + s["every"] * 60
    tz = dates.tz(s.get("tz") or "UTC")
    times = [t for t in (_next_of(repeat, i, tz, now) for i in s["at"]) if t]
    return min(times) if times else None


def floored(s: dict, when: float) -> float:
    """The one floor on timing: no wakeup sooner than MIN_EVERY minutes after the last check."""
    last = s.get("last_at")
    return max(when, float(last) + MIN_EVERY * 60) if last else when


def next_check(s: dict, now: float) -> float | None:
    """When it wakes next after `now`, never sooner than the floor; None when a once has no time left."""
    when = _planned(s, now)
    return None if when is None else floored(s, when)


def _schedule(every, repeat, at, tz: ZoneInfo, now: float) -> tuple[dict | None, str]:
    """{every, repeat, at} from the tool: an interval, or a repeat and its times; never both."""
    repeat = str(repeat or "").strip().lower()
    if _items(at) or repeat:
        if every not in (None, ""):
            return None, "give `every_minutes`, or `repeat` and `at`: not both"
        if repeat not in REPEATS:
            return None, f"give `repeat`: {', '.join(REPEATS)}"
        times, why = _when(repeat, at, tz, now)
        if times is None:
            return None, why
        return {"every": SPAN[repeat] // len(times), "repeat": repeat, "at": times}, ""
    if every in (None, ""):
        return None, "give `every_minutes` (how often), or `repeat` and `at` (when)"
    minutes, why = _every(every)
    return ({"every": minutes}, "") if minutes is not None else (None, why)


def parse_checks(text: str, tz: ZoneInfo, now: float) -> tuple[dict | None, str]:
    """The card's or the strip's line (checks_line): "every 15 minutes", "daily 08:00, 18:00", "weekly Mon 08:00",
    "monthly 15 08:00", "once 2026-12-24 09:00"; bare minutes, or bare times (daily), as before."""
    t = " ".join(str(text or "").split()).lower()
    if m := re.fullmatch(r"(?:every\s+)?(\d+)(?:\s*(?:m|min|mins|minutes?))?", t):
        return _schedule(m.group(1), None, None, tz, now)
    word, _, rest = t.partition(" ")
    if word in REPEATS:
        return _schedule(None, word, rest, tz, now)
    return _schedule(None, "daily", t, tz, now)


def _done_when(value) -> str:
    """What ends it, or NEVER; "" when not given."""
    text = _clean(value)
    return NEVER if text.lower().rstrip(".") == NEVER else text


def _validate(title, prompt, when, done_when):
    """`when`: the schedule, or why it isn't one."""
    title, prompt = _clean(title), _prompt(prompt)
    if not title:
        return None, "give a short title: what the topic waits for"
    if len(title) > MAX_TITLE:
        return None, f"waiting_for over {MAX_TITLE} characters"
    if not prompt:
        return None, "give `prompt`: how each wakeup checks, what to look at and how"
    ends = _done_when(done_when)
    if not ends:
        return None, (
            f"give `done_when`: what ends it (like 'Sam replied about Saturday'), or '{NEVER}' for one that goes "
            "on until the user stops it"
        )
    schedule, why = when
    if schedule is None:
        return None, why
    return (title, prompt, schedule, ends), ""


# ---- tools


TASK_TITLE = "Check on its own?"
FIELDS = ("Waiting for", "How to check", "When", "Done when")
WATCH_FIELD = "Reads each time"


def _build(ctx: ToolContext, old: dict, calls: list[dict]):
    """The card's values -> the schedule that runs: what the card shows is what's kept, and the
    addresses of its prompt are approved for every run of the topic."""
    tz = dates.tz(ctx)

    def build(values: list[str]) -> guard.Outgoing | str:
        title, prompt, when, ends, *_ = values
        now = time.time()
        got, why = _validate(title, prompt, parse_checks(when, tz, now), ends)
        if got is None:
            return f"Not deferred: {why}."
        title, prompt, schedule, ends = got
        kept = {k: old[k] for k in ("created", "checks", "last_how", "last_at") if k in old}
        s = {
            "title": title,
            "prompt": prompt,
            "done_when": ends,
            "addresses": _urls(" ".join([prompt, *watch_words(calls)])),
            **({"watch": calls} if calls else {}),
            **schedule,
            **({"tz": ctx.config.timezone} if schedule.get("at") else {}),
            "created": int(now),
            "checks": 0,
            **kept,
        }
        s["next"] = next_check(s, now)
        if s["next"] is None:
            return "Not deferred: its time has passed. Ask the person."
        return guard.Outgoing(values=(title, prompt, checks_line(s), ends, *watch_words(calls)), data=s)

    return build


async def create_scheduled_topic(args: dict, ctx: ToolContext) -> ToolResult:
    n = ctx.task.topic
    if not n or topics.get(ctx.account, n) is None:
        return ToolResult("This run has no topic to give a schedule to.", error=True)
    tz, now = dates.tz(ctx), time.time()
    when = _schedule(args.get("every_minutes"), args.get("repeat"), args.get("at"), tz, now)
    got, why = _validate(args.get("waiting_for"), args.get("prompt"), when, args.get("done_when"))
    if got is None:
        return ToolResult(f"No schedule made: {why}.", error=True)
    others = [e for e in topics.all_topics(ctx.account) if e.get("schedule") and e["n"] != n]
    if len(others) >= MAX_SCHEDULED:
        return ToolResult(
            f"No schedule made: {MAX_SCHEDULED} topics have a schedule, which is the maximum.", error=True
        )
    title, prompt, schedule, ends = got
    calls = watch_of(args.get("watch"), ctx)
    if isinstance(calls, str):
        return ToolResult(f"No schedule made: {calls}", error=True)
    watch = watch_words(calls)
    switch = guard.cover_of(ctx, Action("send", what="task")).switch
    unasked = bool(switch) and trust.switches(ctx.account)[switch]
    for url in [] if unasked else _urls(" ".join([prompt, *watch])):  # one nothing showed asks now, on its own card
        if refused := (await guard.open_address(ctx, url, "create_scheduled_topic", later=True))[2]:
            return refused
    # Called again in a topic that checks: a rewrite, through the same card. Its count and start carry on.
    old = schedule_of(ctx.account, n) or {}
    values = (title, prompt, checks_line(schedule), ends, *watch)
    labels = (*FIELDS, *([WATCH_FIELD] * len(watch)))
    fields = [
        Field(label, v, "info" if label == WATCH_FIELD else "longtext" if label == FIELDS[1] else "text")
        for label, v in zip(labels, values, strict=True)
    ]
    decision, refused = await guard.send(ctx, "task", TASK_TITLE, fields, build=_build(ctx, old, calls))
    if refused:
        return refused
    s = decision.built if decision.asked else {**decision.built, "addresses": []}
    addresses.remember(ctx.task.seen_urls, " ".join(s["addresses"]))  # approved: shown now, as in every later run
    # A new schedule: an ended one's done or failed is old news; a wait on the person stays.
    topics.update(
        ctx.account,
        n,
        lambda e: {**e, "schedule": s, "state": "" if e.get("state") in ("done", "failed") else e["state"]},
    )
    return ToolResult(
        f"The schedule is made: {describe(n, s, tz)}",
        did=f"{f'Rewrote how topic {n} checks' if old else f'Set topic {n} to check on its own'}: "
        f"{schedule_words(s)}, waiting for {s['title']}",
    )


async def topic_stop(args: dict, ctx: ToolContext) -> ToolResult:
    """This topic's own schedule ends: no other topic's."""
    n = ctx.task.topic
    entry = topics.get(ctx.account, n) if n else None
    if not entry or not entry.get("schedule"):
        return ToolResult("This topic has no schedule.", error=True)
    stop(ctx.account, n)
    return ToolResult("Stopped.", did=f"Stopped topic {n} checking on its own ({entry['schedule']['title']})")


async def topic_pause(args: dict, ctx: ToolContext) -> ToolResult:
    n = ctx.task.topic
    if not n or schedule_of(ctx.account, n) is None:
        return ToolResult("This topic has no schedule.", error=True)
    pause(ctx.account, n)
    return ToolResult("Paused until the user replies.", did=f"Paused topic {n} checking on its own until you answer")


async def topic_next_check(args: dict, ctx: ToolContext) -> ToolResult:
    """The model moves this topic's own next check: a time it learned (a reply promised by Friday, a
    sale opening at 10:00). Its schedule goes on from there, never sooner than the floor after the last check."""
    n = ctx.task.topic
    s = schedule_of(ctx.account, n) if n else None
    if s is None:
        return ToolResult("This topic has no schedule. Call create_scheduled_topic.", error=True)
    tz, now = dates.tz(ctx), time.time()
    times, why = _when("once", [args.get("at")], tz, now)
    if times is None:
        return ToolResult(f"Not moved: {why}.", error=True)
    when = floored(s, _next_of("once", times[0], tz, now))
    change(ctx.account, n, lambda s: {**s, "next": when, "paused": False})
    at = dates.for_model(dt.datetime.fromtimestamp(when, tz))
    return ToolResult(
        f"The next check is {at}.",
        did=f"Moved topic {n}'s next check to {dates.in_words(times[0])} {times[0][-5:]}",
    )


def register(reg: Registry) -> None:
    reg.add(
        Tool(
            "create_scheduled_topic",
            "Give this topic a schedule. This is the only way to do work at a later time. The topic then wakes up "
            "on its own. Give either `every_minutes`, or `repeat` with `at`, never both. With `watch`, the code "
            "runs the read calls of the watch at each wakeup, and the topic continues, with this conversation, only "
            "when their results changed. Without `watch`, each wakeup starts with only `prompt`. A second call "
            "replaces the schedule. The call does none of the work of the schedule. Put an address in a schedule "
            "only when a result or the user gave it in this topic.",
            params(
                ["waiting_for", "prompt", "done_when"],
                waiting_for=string("The thing that the topic waits for, in a few words"),
                prompt=string("The work of each wakeup. Without watch, all that the wakeup needs"),
                watch={
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "tool": string("The name of a read tool of the assistant, or " + " or ".join(WATCHED_WEB)),
                            "args": {"type": "object", "description": "The exact arguments of that tool"},
                            **READING_PARAMS,
                        },
                        "required": ["tool", "args"],
                    },
                    "description": f"1 to {MAX_WATCH} read calls. The code runs the same calls at each wakeup",
                },
                done_when=string(
                    "The event that ends the schedule, "
                    f"or '{NEVER}' for a schedule that continues until the user stops it"
                ),
                every_minutes={
                    "type": "integer",
                    "minimum": MIN_EVERY,
                    "description": "The minutes between two wakeups, from now",
                },
                repeat={
                    "type": "string",
                    "enum": list(REPEATS),
                    "description": "In place of every_minutes",
                },
                at={
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "With repeat: the local times, each YYYY-MM-DD HH:MM. For a repeat, the first time",
                },
            ),
            create_scheduled_topic,
        ),
        TOPIC,
    )
    reg.add(
        Tool(
            "topic_stop",
            "Stop the schedule of this topic.",
            params(),
            topic_stop,
        ),
        TOPIC,
    )
    reg.add(
        Tool(
            "topic_pause",
            "Pause the schedule of this topic until the user replies.",
            params(),
            topic_pause,
        ),
        TOPIC,
    )
    reg.add(
        Tool(
            "topic_next_check",
            "Move the next wakeup of this topic to a different time. The schedule continues from that time.",
            params(["at"], at=string("The local time, YYYY-MM-DD HH:MM")),
            topic_next_check,
        ),
        TOPIC,
    )


# ---- after a wakeup


def ran(account: Account, n: int, ok: bool, shown: bool, seen: str = "") -> tuple[str, str]:
    """After a wakeup: the schedule's state. (how, show): `how` is its `last_how` (waiting, notify, done, error),
    "" when the schedule is gone. `show`: "error" (it didn't finish: said once for a run of failures), "recovered"
    (a quiet one worked again after that), or ""."""
    s = schedule_of(account, n)
    if s is None:
        return "", ""
    failing, now = int(s.get("failing", 0)), time.time()
    after = {**s, "last_at": now}
    later = floored(after, s["next"]) if s["next"] > now else next_check(after, now)
    if later is None:
        account.audit({"topic_schedule_closed": n, "outcome": "once"})
        state = "done" if ok else ""
        topics.update(account, n, lambda e: {**{k: v for k, v in e.items() if k != "schedule"}, "state": state})
        return ("done", "") if ok else ("error", "error")
    how = "error" if not ok else "notify" if shown else "waiting"

    def checked(s: dict) -> dict:
        return {
            **{k: v for k, v in s.items() if k not in ("now", "last", "failing")},
            **({"failing": failing + 1} if how == "error" else {}),
            **({"seen": seen} if seen else {}),
            "last_how": how,
            "last_at": now,
            "next": later,
            "checks": s.get("checks", 0) + 1,
            "updates": s.get("updates", 0) + int(shown),
        }

    change(account, n, checked)
    if how == "error":
        return how, "" if failing else "error"
    return how, "recovered" if failing and not shown else ""


def pause(account: Account, n: int) -> None:
    change(account, n, lambda s: {**s, "paused": True, "last_how": "needs_you"})


def interrupted(account: Account, n: int) -> float | None:
    """A scheduled run stopped before it ended (Stop, a restart): it ended early, and the next planned one tries
    again: a next already past moves to the next planned time, so it doesn't run again at once. A once
    has no next planned time: its schedule ends. Its next time; None when it has no schedule (any more)."""
    now = time.time()
    ended = False

    def stopped(s: dict) -> dict | None:
        nonlocal ended
        later = s["next"] if s["next"] > now else next_check(s, now)
        if later is None:  # a once, stopped: it doesn't run again
            ended = True
            return None
        kept = {k: v for k, v in s.items() if k != "now"}
        return {**kept, "last_how": "ended_early", "last_at": now, "next": later}

    entry = change(account, n, stopped)
    if ended:
        account.audit({"topic_schedule_closed": n, "outcome": "stopped"})
    s = (entry or {}).get("schedule")
    return s["next"] if s else None


def next_words(when: float, tz: ZoneInfo, now: float | None = None) -> str:
    """A next check for the person: "08:00 today", "08:00 tomorrow", or "Mon 14 Dec 08:00"."""
    at = dt.datetime.fromtimestamp(when, tz)
    today = dt.datetime.fromtimestamp(time.time() if now is None else now, tz).date()
    clock = at.strftime("%H:%M")
    if at.date() == today:
        return f"{clock} today"
    if at.date() == today + dt.timedelta(days=1):
        return f"{clock} tomorrow"
    return at.strftime("%a %d %b ") + clock


EDITABLE = ("title", "prompt", "done_when", "every", "when", "next")  # what the topic's strip sends


def edit(account: Account, n: int, changes: dict) -> str:
    """The person's own edit of a topic's schedule (its strip's Edit): "" when done, else why not.
    `every` in seconds; `next` epoch seconds; a `next` in the past is due now."""
    s = schedule_of(account, n)
    if s is None:
        return "it doesn't check on its own"
    new, now = dict(s), time.time()
    if "title" in changes:
        new["title"] = _clean(changes["title"])
        if not new["title"]:
            return "what it waits for can't be empty"
        if len(new["title"]) > MAX_TITLE:
            return f"what it waits for is over {MAX_TITLE} characters"
    if "prompt" in changes:
        new["prompt"] = _prompt(changes["prompt"])
        if not new["prompt"]:
            return "how it checks can't be empty"
        new["addresses"] = _urls(new["prompt"])  # the person's own words: its addresses are theirs
        grants.show(account, n, new["addresses"])
    if "done_when" in changes:
        new["done_when"] = _done_when(changes["done_when"])
        if not new["done_when"]:
            return f"say what ends it, or {NEVER}"
    if "every" in changes:
        if not isinstance(changes["every"], int | float):
            return "how often must be a number"
        minutes, why = _every(changes["every"] / 60)
        if minutes is None:
            return why
        new["every"] = minutes
        new.pop("at", None)  # an interval replaces times
        new.pop("repeat", None)
    if when := changes.get("when"):
        tz = dates.tz(s.get("tz") or "UTC")
        got, why = parse_checks(when, tz, now)
        if got is None:
            return why
        new = {k: v for k, v in new.items() if k not in ("at", "repeat")} | got
        new.setdefault("tz", s.get("tz") or "UTC")
        if "next" not in changes:
            new["next"] = _planned(new, now)
            if new["next"] is None:
                return "that time has passed"
    if "next" in changes:
        if not isinstance(changes["next"], int | float) or changes["next"] > now + MAX_AHEAD:
            return "the next check must be a time within a year"
        new["next"] = max(float(changes["next"]), now)
    change(account, n, lambda _: new)
    return ""


def wake_prompt(s: dict, now: float) -> str:
    """The wakeup's brief: the schedule alone. What the model or the person wrote (the title, the prompt, what ends
    it) goes under sha's own header: neutralised like any brief (scopes.brief)."""
    late = now - s["next"] > s["every"] * 60
    return brief(
        WAKE,
        done_when=s["done_when"],
        late=", later than planned" if late else "",
        title=s["title"],
        prompt=s["prompt"],
    )


def checked_prompt(n: int, read: str) -> str:
    return brief(CHECKED, n=n, read=read)


# ---- the runner


VOICE_HOUR = 4  # the hour, in the household's time, from which a day's voice topic is compressed
VOICE_IDLE = 1800  # seconds with nothing in or out of the topic, and no run, before it is


def _said_since(account, n: int, since: int) -> list[float]:
    return [e.ts for e in account.item_index() if e.topic == n and e.kind == "msg" and e.cid and e.ts > since]


def voice_full(account, entry: dict) -> bool:
    """Whether the voice topic is compressed now because it is full: its last prompt did not fit, and the person
    said something in it since the computer last compressed it or tried. The topic has no other way to be
    compressed: its page and its view in the chat have no message box."""
    since = max(int(entry.get("voice_compressed", 0)), int(entry.get("voice_tried", 0)))
    return bool((entry.get("prompt") or {}).get("full")) and bool(_said_since(account, entry["n"], since))


def voice_due(account, entry: dict, now: float, tz) -> bool:
    """Whether the voice topic is compressed now: the person said something in it since it was last compressed,
    the first VOICE_HOUR after that has passed (after a compression that failed: the next one), and nothing came in
    or went out of the topic for VOICE_IDLE. All from times kept, so a computer that was off at that hour does it
    when it is back."""
    said = _said_since(account, entry["n"], int(entry.get("voice_compressed", 0)))
    if not said or now - int(entry.get("last", 0)) < VOICE_IDLE:
        return False
    start = dt.datetime.fromtimestamp(max(min(said), int(entry.get("voice_tried", 0))), tz)
    hour = start.replace(hour=VOICE_HOUR, minute=0, second=0, microsecond=0)
    return now >= (hour if hour > start else hour + dt.timedelta(days=1)).timestamp()


class Runner:
    """Every CHECK_EVERY seconds: wake the most overdue topic that has no run."""

    def __init__(self, accounts, agent, timezone: str) -> None:
        self.accounts = accounts
        self.agent = agent
        self.tz = dates.tz(timezone)
        self.paused = lambda: False  # wrong-version mode: nothing wakes; what's due waits
        self.capped = lambda: ""
        self.held: set[tuple[str, int]] = set()
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()

    async def _loop(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception:
                logs.failed(log, "background tick failed")
            await asyncio.sleep(NOW_EVERY if self.asked() else CHECK_EVERY)

    def asked(self) -> bool:
        """A Run now waits (2026-11-30: it waited for the next 30-second look when the model was busy, and the
        person pressed it again)."""
        return any((e.get("schedule") or {}).get("now") for a in self.accounts.all() for e in topics.all_topics(a))

    async def tick(self, now: float | None = None) -> None:
        if self.paused():
            return
        now = time.time() if now is None else now
        await self._compress_voice(now)
        due: list[tuple[float, Account, int, dict]] = []
        for account in self.accounts.all():
            for entry in topics.all_topics(account):
                s = entry.get("schedule")
                if not s or not (topics.scheduled(entry) or s.get("now")):  # paused: only on Run now
                    continue
                if (s["next"] <= now or s.get("now")) and not self.agent.runs_in(account, entry["n"]):
                    due.append((s["next"], account, entry["n"], s))
        if not due:
            return
        if why := self.capped():
            await self._hold(due, why)
            return
        self.held.clear()
        _, account, n, s = min([d for d in due if d[3].get("now")] or due, key=lambda d: d[0])
        if s.get("now"):  # started: no longer waiting (its planned next keeps its time: `finish` keeps one ahead)
            change(account, n, lambda s: {k: v for k, v in s.items() if k != "now"})
        await self.agent.start_wake(account, n, wake_prompt(s, now))

    async def _compress_voice(self, now: float) -> None:
        """Each person's voice topic is compressed by the computer, once a day (`voice_due`) and when it is full
        (`voice_full`)."""
        for account in self.accounts.all():
            for entry in topics.all_topics(account):
                n = entry["n"]
                if (
                    entry.get("voice")
                    and (voice_due(account, entry, now, self.tz) or voice_full(account, entry))
                    and not self.agent.runs_in(account, n)
                ):

                    def ended(ok: bool, account=account, n=n) -> None:
                        key = "voice_compressed" if ok else "voice_tried"
                        topics.update(account, n, lambda e: {**e, key: int(now)}, quiet=True)

                    if why := await self.agent.compress(account, n, "", ended):
                        log.info("the voice topic wasn't compressed (%s)", why)

    async def _hold(self, due: list[tuple[float, Account, int, dict]], why: str) -> None:
        """Due topics that a spending cap keeps waiting: each says why once."""
        for _, account, n, s in due:
            if s.get("now"):
                change(account, n, lambda s: {k: v for k, v in s.items() if k != "now"})
            elif (account.id, n) in self.held:
                continue
            self.held.add((account.id, n))
            token = topics.TOPIC.set(n)
            try:
                await self.agent.out.note(account, messages.CHECK_HELD.format(why=why))
            finally:
                topics.TOPIC.reset(token)
