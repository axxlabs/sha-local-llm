# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""Topics that wait (SPEC §4.1): a topic sent to the background wakes up on its own, inside itself.

When the work has to wait (a reply, a delivery, a page changing, a time), the model schedules the topic it's working
in (`create_scheduled_topic`, always a card: a change that outlives the run is a `send`, SPEC §5.2.53): what it
waits for, how each wakeup checks, when (every so many minutes, at least 5; or at given times: once, daily, weekly
or monthly) and what ends it (or never). What runs is what the card showed. Only the card or the person's own edit
changes the brief; a scheduled run never does (it ends with needs_you, and the person's answer starts a run that
can). The model moves its own next check with `topic_next_check`, never sooner than 5 minutes after the last.
The schedule is the topic's own (topics.json).
Scheduled runs start only when the household is idle (nobody typed or answered a card for 5 minutes, no request
running), one at a time, in the topic. A scheduled run first starts its wakeup, a sub-task that is fresh: its
schedule alone, none of the topic's turns. The wakeup replies with what it found; the scheduled run reads that with
the topic's turns and ends with check_result: waiting (only its ✓ action lines show; its line is kept as the topic's
one quiet turn, for the next scheduled run), notify (news; it goes on), needs_you (a question; the topic waits on
the person, its wakeups paused until they answer), done or failed (the schedule ends).
"""

from __future__ import annotations

import asyncio
import calendar
import datetime as dt
import logging
import re
import time
from zoneinfo import ZoneInfo

from .. import dates, grants, logs, topics
from ..accounts import Account
from ..approvals import Field
from ..policy import addresses
from . import guard
from .registry import Registry, Tool, ToolContext, ToolResult, params, string
from .scopes import ChildResult, brief

log = logging.getLogger("sha.background")

MAX_SCHEDULED = 20
MIN_EVERY = 5  # minutes
MAX_EVERY = 7 * 24 * 60
MAX_AHEAD = 366 * 86400
MAX_TITLE = 120
MAX_PROMPT = 2000
IDLE_AFTER = 5 * 60  # seconds without input from anyone before a wakeup runs
CHECK_EVERY = 30.0
NOW_EVERY = 1.0  # while a Run now waits for the model: it starts as soon as the model is free
MAX_AT = 6
REPEATS = ("once", "daily", "weekly", "monthly")
DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
SPAN = {"once": 1440, "daily": 1440, "weekly": 7 * 1440, "monthly": 30 * 1440}  # minutes, for "later than planned"
MAX_DONE_WHEN = 300
MAX_QUIET = 300  # a waiting line, kept as the topic's quiet turn
NEVER = "never"
OUTCOMES = ("waiting", "notify", "needs_you", "done", "failed")

WAKE = (
    "[This topic woke up on its own{late}; the user isn't looking]\n"
    "Waiting for: {title}\n\nHow to check: {prompt}\n\nDone when: {done_when}\n\n"
    "Open and read it now; never answer from memory. "
    'Reply with what was found, and whether "Done when" happened.'
)
# The scheduled run's first message: its wakeup's result, with the topic's turns above it (SPEC §4.1)
SCHEDULED = (
    "[sha: this topic's check ran. Its wakeup replied:]\n{result}\n\n"
    "Call check_result with one outcome:\n"
    "waiting: one line on what was found; not shown. {again}\n"
    "notify: news for the user; checks go on.\n"
    "needs_you: a question only the user can answer; checks pause until answered.\n"
    "done: {done_when} happened, and anything due then is done. {never}\n"
    "failed: it can't happen any more (cancelled, sold out). A page that didn't load is waiting."
)
REPORT_RETRY = "[sha check] Call check_result now with the outcome and message. Don't mention this."
NEVER_DONE = "It never ends: never report done."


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
    """The person's Run now (SPEC §4.1): an extra wakeup as soon as the model is free, without waiting for the
    idle time. The planned next one keeps its time. False if the topic has no schedule."""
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


def _clean(value, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]


def _prompt(value) -> str:
    return "\n".join(" ".join(line.split()) for line in str(value or "").strip().splitlines())[:MAX_PROMPT]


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
    """The one floor on timing (SPEC §4.1.52): no wakeup sooner than MIN_EVERY minutes after the last check."""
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
    text = _clean(value, MAX_DONE_WHEN)
    return NEVER if text.lower().rstrip(".") == NEVER else text


def _validate(title, prompt, when, done_when):
    """`when`: the schedule, or why it isn't one."""
    title, prompt = _clean(title, MAX_TITLE), _prompt(prompt)
    if not title:
        return None, "give a short title: what you're waiting for"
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


def _build(ctx: ToolContext, old: dict, model_prompt: str):
    """The card's values -> the schedule that runs (SPEC §5.1.11): what the card shows is what's kept."""
    tz = dates.tz(ctx)

    def build(values: list[str]) -> guard.Outgoing | str:
        title, prompt, when, ends = values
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
            **schedule,
            **({"tz": ctx.config.timezone} if schedule.get("at") else {}),
            "created": int(now),
            "checks": 0,
            **kept,
        }
        s["next"] = next_check(s, now)
        if s["next"] is None:
            return "Not deferred: its time has passed. Ask the person."
        mine = set(_urls(model_prompt))  # checked before the card; any other address the person typed
        return guard.Outgoing(
            values=(title, prompt, checks_line(s), ends),
            data=(s, [u for u in _urls(prompt) if u not in mine]),
        )

    return build


async def create_scheduled_topic(args: dict, ctx: ToolContext) -> ToolResult:
    n = ctx.task.topic
    if not n or topics.get(ctx.account, n) is None:
        return ToolResult("There's no topic to defer here.", error=True)
    if ctx.task.root == "scheduled":  # a scheduled run, its wakeup, or a sub-task under them (SPEC §4.1.49-50)
        return ToolResult("Not changed: a scheduled run never changes its schedule. End with needs_you.", error=True)
    tz, now = dates.tz(ctx), time.time()
    when = _schedule(args.get("every_minutes"), args.get("repeat"), args.get("at"), tz, now)
    got, why = _validate(args.get("waiting_for"), args.get("prompt"), when, args.get("done_when"))
    if got is None:
        return ToolResult(f"Not deferred: {why}.", error=True)
    others = [e for e in topics.all_topics(ctx.account) if e.get("schedule") and e["n"] != n]
    if len(others) >= MAX_SCHEDULED:
        return ToolResult(f"Not deferred: {MAX_SCHEDULED} topics already wake up on their own.", error=True)
    title, prompt, schedule, ends = got
    # Its wakeups open only addresses the topic was shown (SPEC §5.2.24-32; the topic's grants are
    # theirs too): one written from memory would be opened by every wakeup (seen: a tracking address, a 404, the
    # task ended).
    made_up = [u for u in _urls(prompt) if addresses.made_up(u, ctx.task.seen_urls)]
    if made_up:
        return ToolResult(
            f"Not deferred: {', '.join(made_up)} isn't in anything you read in this topic or the user sent, so you "
            "put it together yourself, and such addresses are usually wrong. Write the site's name instead (like "
            "fedex.com) and how to find the page there (its tracking box, with the number), then call "
            "create_scheduled_topic again.",
            error=True,
        )
    # Called again in a topic that checks: a rewrite, through the same card. Its count and start carry on.
    old = schedule_of(ctx.account, n) or {}
    values = (title, prompt, checks_line(schedule), ends)
    fields = [
        Field(label, v, "longtext" if label == FIELDS[1] else "text") for label, v in zip(FIELDS, values, strict=True)
    ]
    decision, refused = await guard.send(ctx, "task", TASK_TITLE, fields, build=_build(ctx, old, prompt))
    if refused:
        return refused
    s, typed = decision.built
    if typed:  # the person's own words on the card: its addresses are theirs (kept with the run's grants)
        addresses.remember(ctx.task.seen_urls, " ".join(typed))
    # A new schedule: an ended one's done or failed is old news; a wait on the person stays.
    topics.update(
        ctx.account,
        n,
        lambda e: {**e, "schedule": s, "state": "" if e.get("state") in ("done", "failed") else e["state"]},
    )
    return ToolResult(
        f"Deferred: {describe(n, s, tz)} Wakeups run when the household is idle, so timing isn't exact. Tell the "
        "person briefly what you'll watch for.",
        did=f"{f'Rewrote how topic {n} checks' if old else f'Set topic {n} to check on its own'}: "
        f"{schedule_words(s)}, waiting for {s['title']}",
    )


async def topic_stop(args: dict, ctx: ToolContext) -> ToolResult:
    """This topic's own schedule ends (SPEC §4.1.53): no other topic's."""
    n = ctx.task.topic
    entry = topics.get(ctx.account, n) if n else None
    if not entry or not entry.get("schedule"):
        return ToolResult("This topic doesn't check on its own.", error=True)
    stop(ctx.account, n)
    return ToolResult("Stopped.", did=f"Stopped topic {n} checking on its own ({entry['schedule']['title']})")


async def topic_next_check(args: dict, ctx: ToolContext) -> ToolResult:
    """The model moves this topic's own next check (SPEC §4.1): a time it learned (a reply promised by Friday, a
    sale opening at 10:00). Its schedule goes on from there, never sooner than the floor after the last check."""
    n = ctx.task.topic
    s = schedule_of(ctx.account, n) if n else None
    if s is None:
        return ToolResult("This topic doesn't check on its own: use create_scheduled_topic.", error=True)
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


async def check_result(args: dict, ctx: ToolContext) -> ToolResult:
    """How a scheduled run reports what its wakeup found (SPEC §4.1): a tool call, not a word at the start of its
    answer."""
    if ctx.task.report is None:
        return ToolResult("check_result ends a scheduled run only. Reply instead.", error=True)
    outcome = str(args.get("outcome", "")).strip().lower()
    if outcome not in OUTCOMES:
        return ToolResult(f"outcome must be one of: {', '.join(OUTCOMES)}.", error=True)
    message = str(args.get("message", "")).strip()
    if outcome != "waiting" and not message:
        return ToolResult("Give the message for the user.", error=True)
    ctx.task.report.update(outcome=outcome, message=message)
    return ToolResult("Reported. The check is over.")


def register(reg: Registry) -> None:
    reg.add(
        Tool(
            "create_scheduled_topic",
            "Send the topic you're working in to the background: the only way to do anything later. It wakes up "
            "on its own, in this topic, until what you wait for happens: a reply (an email, a WhatsApp message), a "
            "parcel's tracking, a page changing, tickets going on sale; or at a time of day, once or repeating "
            "('remind me at 6 to call Sam', 'every morning summarise my email'). When: `every_minutes` (an interval "
            "from now), or `repeat` with `at` (once, daily, weekly or monthly). Say in `done_when` what ends "
            "it, always: the event that closes it ('Sam replied about Saturday', 'the parcel is delivered', "
            "'reminded once'), or 'never' for watching that goes on until the user stops it. Each wakeup starts "
            "fresh: it sees `prompt`, not this conversation. Write in it all it needs: what to look at (the site by "
            "its name, like fedex.com, and how to find the page there; names, tracking codes) and how. In a topic "
            "that already checks, call it again to rewrite it when the user changes or answers something. Put an "
            "address in it only if you "
            "opened it or the user sent it in this topic: never one you put together. Wakeups run only while "
            "nobody is using sha, so timing isn't exact.",
            params(
                ["waiting_for", "prompt", "done_when"],
                waiting_for=string("What you're waiting for, short, e.g. 'Reply from Sam about Saturday'"),
                prompt=string("How each wakeup checks, complete on its own"),
                done_when=string(
                    "What ends it: the event that closes it, e.g. 'Sam replied about Saturday', 'the parcel is "
                    f"delivered'; or '{NEVER}' for watching or a repeat that goes on until the user stops it"
                ),
                every_minutes={
                    "type": "integer",
                    "minimum": MIN_EVERY,
                    "description": f"How often to check, in minutes (at least {MIN_EVERY}), from now: as often as "
                    "it can change and matters, e.g. 15 for a reply, 240 for a delivery, 1440 for a price. Or `at`",
                },
                repeat={
                    "type": "string",
                    "enum": list(REPEATS),
                    "description": "Instead of every_minutes: once, or daily, weekly or monthly from the times in `at`",
                },
                at={
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "With repeat: local times, YYYY-MM-DD HH:MM; the first one for a repeat",
                },
            ),
            create_scheduled_topic,
        )
    )
    reg.add(
        Tool(
            "topic_stop",
            "Stop this topic from checking on its own, when the user asks.",
            params(),
            topic_stop,
        )
    )
    reg.add(
        Tool(
            "topic_next_check",
            "Move this topic's next check to another time, when you learn when to look (a reply due Friday, a sale "
            "opening at 10:00). Its schedule goes on from there.",
            params(["at"], at=string("Local time, YYYY-MM-DD HH:MM")),
            topic_next_check,
        )
    )
    reg.add(
        Tool(
            "check_result",
            "Only when a topic woke up on its own: report what you found, to end the check.",
            params(
                ["outcome", "message"],
                outcome={
                    "type": "string",
                    "enum": list(OUTCOMES),
                    "description": "waiting, notify, needs_you, done or failed",
                },
                message=string("For waiting: one line on what you found. Otherwise: the message for the user"),
            ),
            check_result,
        )
    )


# ---- after a wakeup


def finish(account: Account, n: int, done: ChildResult) -> str:
    """After a wakeup: what to do with its result (SPEC §4.1). "" when there's nothing to show (waiting); else what
    to show: its outcome (notify, needs_you, done, failed), with the topic's state set for it; "error" when it
    didn't finish (the model down, the window, the step limit, no report), said once for a run of failures, its
    schedule going on; "recovered" when a quiet check worked again after that. Nothing of it goes to the next
    wakeup (2026-12-01: a dated note made the next one date itself a day later)."""
    text = done.text.strip()
    kind = done.outcome if done.outcome in OUTCOMES else "error"
    s = schedule_of(account, n)
    if s is None:
        return ""  # stopped while it ran
    if kind == "done" and s.get("done_when") == NEVER:
        kind = "notify"  # it has no end: news, and it goes on (only the person stops it)
    if kind in ("done", "failed"):
        account.audit({"topic_schedule_closed": n, "outcome": kind})
        topics.update(account, n, lambda e: {**{k: v for k, v in e.items() if k != "schedule"}, "state": kind})
        return kind
    now = time.time()
    # A next still ahead stays: Run now's wakeup is an extra one, and topic_next_check moved it. Either way, never
    # sooner than the floor after this check.
    after = {**s, "last_at": now}
    later = floored(after, s["next"]) if s["next"] > now else next_check(after, now)
    failing = int(s.get("failing", 0))  # wakeups in a row that didn't finish
    if later is None and kind != "needs_you":  # a once, checked: it's over, unless it was moved
        account.audit({"topic_schedule_closed": n, "outcome": "once"})
        state = "done" if kind == "notify" else ""
        topics.update(account, n, lambda e: {**{k: v for k, v in e.items() if k != "schedule"}, "state": state})
        return kind if kind in ("notify", "error") else ""

    def checked(s: dict) -> dict:
        return {
            # no note kept for the next (2026-12-01)
            **{k: v for k, v in s.items() if k not in ("now", "last", "failing")},
            **({"failing": failing + 1} if kind == "error" else {}),
            "last_how": kind,
            "last_at": now,
            "next": later or s["next"],  # a once waiting on the person: their answer ends it (resume)
            "checks": s.get("checks", 0) + 1,
            "updates": s.get("updates", 0) + int(kind in ("notify", "needs_you")),
            **({"paused": True} if kind == "needs_you" else {}),
        }

    change(account, n, checked)
    if kind == "needs_you":
        topics.wait_on_person(account, n, text)
    if kind == "error":
        return "" if failing else "error"  # said once; the next ones in a row are in the transcript only
    if kind == "waiting":
        return "recovered" if failing else ""
    return kind


def interrupted(account: Account, n: int) -> float | None:
    """A scheduled run stopped before it ended (Stop, a restart): it ended early, and the next planned one tries
    again (SPEC §4.1): a next already past moves to the next planned time, so it doesn't run again at once. A once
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


EDITABLE = ("title", "prompt", "done_when", "every", "when", "at", "next")  # what the topic's strip sends


def edit(account: Account, n: int, changes: dict) -> str:
    """The person's own edit of a topic's schedule (its strip's Edit): "" when done, else why not.
    `every` in seconds; `next` epoch seconds; a `next` in the past is due now."""
    s = schedule_of(account, n)
    if s is None:
        return "it doesn't check on its own"
    new, now = dict(s), time.time()
    if "title" in changes:
        new["title"] = _clean(changes["title"], MAX_TITLE)
        if not new["title"]:
            return "what it waits for can't be empty"
    if "prompt" in changes:
        new["prompt"] = _prompt(changes["prompt"])
        if not new["prompt"]:
            return "how it checks can't be empty"
        grants.show(account, n, _urls(new["prompt"]))  # the person's own words: its addresses are theirs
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
    if when := changes.get("when") or changes.get("at"):  # `at`: times of day, from an older app
        tz = dates.tz(s.get("tz") or "UTC")
        got, why = parse_checks(when if changes.get("when") else f"daily {when}", tz, now)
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


def _again(s: dict, now: float, tz: ZoneInfo) -> str:
    nxt = next_check(s, now)
    if nxt:
        return f"The next check is {dates.for_model(dt.datetime.fromtimestamp(nxt, tz))}."
    return "Last check: call topic_next_check to check again."


def wake_prompt(s: dict, now: float, tz: ZoneInfo) -> str:
    """The wakeup's brief: the schedule alone. What the model or the person wrote (the title, the prompt, what ends
    it) goes under sha's own header: neutralised like any brief (scopes.brief)."""
    late = now - s["next"] > s["every"] * 60
    return brief(
        WAKE,
        done_when=s["done_when"],
        late=", later than planned: sha was busy" if late else "",
        title=s["title"],
        prompt=s["prompt"],
    )


def scheduled_prompt(s: dict, now: float, tz: ZoneInfo, result: str) -> str:
    """The scheduled run's first message: what its wakeup replied, and how to end the check."""
    done_when = s["done_when"]
    return brief(
        SCHEDULED,
        result=result,
        again=_again(s, now, tz),
        done_when=f'"{done_when}"',
        never=NEVER_DONE if done_when == NEVER else "",
    )


# ---- the runner


class Runner:
    """Every CHECK_EVERY seconds, while the household is idle: wake the most overdue topic."""

    def __init__(self, accounts, agent, timezone: str) -> None:
        self.accounts = accounts
        self.agent = agent
        self.tz = dates.tz(timezone)
        self.paused = lambda: False  # wrong-version mode (SPEC §3.9): nothing wakes; what's due waits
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
        due: list[tuple[float, Account, int, dict]] = []
        for account in self.accounts.all():
            for entry in topics.all_topics(account):
                s = entry.get("schedule")
                if not s or not (topics.scheduled(entry) or s.get("now")):  # paused: only on Run now
                    continue
                if (s["next"] <= now or s.get("now")) and not self.agent.is_running(account):
                    due.append((s["next"], account, entry["n"], s))
        asked = [d for d in due if d[3].get("now")]  # Run now: no idle wait, only a free model
        if self.agent.busy() or not (asked or (due and self.agent.idle(now))):
            return
        _, account, n, s = min(asked or due, key=lambda d: d[0])
        if s.get("now"):  # started: no longer waiting (its planned next keeps its time: `finish` keeps one ahead)
            change(account, n, lambda s: {k: v for k, v in s.items() if k != "now"})
        await self.agent.start_wake(account, n, wake_prompt(s, now, self.tz))
