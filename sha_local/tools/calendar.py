# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Google Calendar through its REST API.

The same Google connection as email (tools/google.py): one OAuth client per computer, one token per person, looked
up from the account running the task. Reading is `read`; adding,
changing and deleting events are `send` actions, always shown to the person with the exact event.
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field, replace
from urllib.parse import quote

import httpx

from .. import dates, messages
from ..approvals import Field
from ..policy import recipients
from . import google, guard
from .registry import (
    PRIVATE_READ,
    TOPIC,
    Outside,
    Registry,
    Tool,
    ToolContext,
    ToolResult,
    bounded,
    integer,
    params,
    string,
)

API = "https://www.googleapis.com/calendar/v3"
OWN = {"", "primary", "main", "my calendar", "my own", "mine", "default", "your calendar", "personal"}
MAX_EVENTS = 2500
SEARCH_SPAN = dt.timedelta(days=365)  # a search with words and no end: this far either side of its start
FREE_SPAN = dt.timedelta(days=31)
NO_CALENDAR = (
    "The Google account of the user was connected before the calendar was available, so the connection does not "
    "allow the calendar. Tell the user to connect the account again in the app (Settings → Accounts → Add) and to "
    "allow the calendar on the page of Google. Do not suggest another way."
)


class NoCalendar(Exception):
    pass


async def api(ctx: ToolContext, method: str, path: str, conn: dict, **kw) -> dict:
    r = await google.request(ctx, method, API + path, conn, **kw)
    if r.status_code == 403 and "insufficient" in r.text.lower():
        raise NoCalendar
    r.raise_for_status()
    return r.json() if r.content else {}


async def call(ctx: ToolContext, method: str, path: str, conn: dict, **kw) -> dict | ToolResult:
    """The API call, or the result that explains why it couldn't be made."""
    try:
        return await api(ctx, method, path, conn, **kw)
    except google.NotConnected:
        return ToolResult(google.unavailable(ctx.account, google.EVENTS), error=True)
    except NoCalendar:
        return ToolResult(NO_CALENDAR, error=True)
    except httpx.HTTPStatusError as e:
        return ToolResult(f"Google Calendar answered HTTP {e.response.status_code}.", error=True)


# ---- which calendar: the account and the name the model gave, looked up in the person's own list, never an id


@dataclass(frozen=True)
class Cal:
    id: str
    name: str
    writable: bool = True
    conn: dict = field(default_factory=dict, compare=False)  # the connected account it's in
    of_others: bool = False

    @property
    def events(self) -> str:
        return f"/calendars/{quote(self.id, safe='')}/events"

    @property
    def account(self) -> str:
        return self.conn.get("email", "")

    @property
    def key(self) -> str:
        return f"{self.account}:{self.id}"

    @property
    def label(self) -> str:
        """For the person, on a card."""
        if self.id == "primary":
            return f"your calendar ({self.account})"
        return f"the “{self.name}” calendar ({self.account})"

    @property
    def where(self) -> str:
        """For the model: the calendar's name and its account."""
        return f"calendar “{self.name}”, account {self.account}"


def own(conn: dict) -> Cal:
    """The primary calendar of a connected account, named by its address."""
    return Cal("primary", conn["email"], True, conn)


def accounts(ctx: ToolContext, account) -> list[dict] | ToolResult:
    """The connections with the calendar: all of them, or the one whose address the model gave."""
    conns = google.connections(ctx.account, google.EVENTS)
    if not conns:
        return ToolResult(google.unavailable(ctx.account, google.EVENTS), error=True)
    wanted = " ".join(str(account or "").split())
    if not wanted:
        return conns
    conn = google.pick(ctx.account, wanted, google.EVENTS)
    if conn is None:
        return ToolResult(
            f"account “{wanted}” matches no connected account. The connected accounts are "
            f"{', '.join(c['email'] for c in conns)}.",
            error=True,
        )
    return [conn]


async def calendar_list_of(ctx: ToolContext, conn: dict) -> list | ToolResult:
    items, token = [], None
    while True:
        query = {"maxResults": 250} | ({"pageToken": token} if token else {})
        found = await call(ctx, "GET", "/users/me/calendarList", conn, params=query)
        if isinstance(found, ToolResult):
            return found
        items += found.get("items", [])
        if not (token := found.get("nextPageToken")):
            return items


async def calendars(ctx: ToolContext, conns: list[dict]) -> list[Cal] | ToolResult:
    """Every calendar of these accounts. An account given the events but not the list of calendars has its own
    calendar only."""
    cals: list[Cal] = []
    for conn in conns:
        if not google.granted(conn, google.CALENDARS):
            cals.append(own(conn))
            continue
        found = await calendar_list_of(ctx, conn)
        if isinstance(found, ToolResult):
            if len(conns) == 1:
                return found
            continue
        for c in found:
            if not (isinstance(c, dict) and c.get("id")):
                continue
            if c.get("primary"):
                cals.append(own(conn))
                continue
            title = c.get("summaryOverride") or c.get("summary") or c["id"]
            role = c.get("accessRole")
            cals.append(Cal(c["id"], title, role in ("owner", "writer"), conn, of_others=role != "owner"))
    return cals


async def which(ctx: ToolContext, args: dict) -> Cal | ToolResult:
    """The calendar of the `account` and `calendar` arguments: without a name, the account's own
    calendar; without an account, the first one's."""
    conns = accounts(ctx, args.get("account"))
    if isinstance(conns, ToolResult):
        return conns
    name = " ".join(str(args.get("calendar") or "").split())
    if name.lower() in OWN:
        return own(conns[0])
    cals = await calendars(ctx, conns)
    if isinstance(cals, ToolResult):
        return cals
    wanted = name.lower().removesuffix(" calendar").strip()
    for match in (
        [c for c in cals if c.name.lower() == wanted],
        [c for c in cals if wanted in c.name.lower()],
    ):
        if len(match) == 1:
            return match[0]
    return ToolResult(
        f"calendar “{name}” does not name exactly one of the {len(cals)} calendars. calendar_list names them.",
        error=True,
    )


FREE_FORM = (
    "free_from, free_to or free_minutes has a wrong form. free_from and free_to are times of day as HH:MM, with "
    "free_from before free_to. free_minutes is 1 or more."
)


def free_window(args: dict) -> tuple[dt.time, dt.time, int] | ToolResult | None:
    given = [args.get(k) for k in ("free_from", "free_to", "free_minutes")]
    if all(v is None for v in given):
        return None
    try:
        opens = dt.time.fromisoformat(str(given[0] or "00:00"))
        closes = dt.time.max if given[1] in (None, "24:00") else dt.time.fromisoformat(str(given[1]))
        minutes = 1 if given[2] is None else int(given[2])
    except (TypeError, ValueError):
        return ToolResult(FREE_FORM, error=True)
    return (opens, closes, minutes) if opens < closes and minutes >= 1 else ToolResult(FREE_FORM, error=True)


def free_time(
    busy: list[tuple[dt.datetime, dt.datetime]],
    start: dt.datetime,
    end: dt.datetime,
    window: tuple[dt.time, dt.time, int] | None = None,
) -> list[str]:
    out, day = [], start.replace(hour=0, minute=0, second=0, microsecond=0)
    while day < end:
        night = day + dt.timedelta(days=1)
        at, last, gaps = max(day, start), min(night, end), []
        if window:
            closes = night if window[1] == dt.time.max else day.replace(hour=window[1].hour, minute=window[1].minute)
            at, last = max(at, day.replace(hour=window[0].hour, minute=window[0].minute)), min(last, closes)
        for begins, ends in sorted(b for b in busy if b[1] > at and b[0] < last):
            if begins > at:
                gaps.append((at, begins))
            at = max(at, ends)
        if at < last:
            gaps.append((at, last))
        if window:
            gaps = [(a, b) for a, b in gaps if b - a >= dt.timedelta(minutes=window[2])]
        said = ", ".join(f"{a:%H:%M}-{'24:00' if b == night else format(b, '%H:%M')}" for a, b in gaps)
        out.append(f"Free {day:%a %Y-%m-%d}: {said or 'none'}")
        day = night
    return out


def timed(event: dict, tz) -> tuple[dt.datetime, dt.datetime] | None:
    ends = [event.get(k, {}).get("dateTime") for k in ("start", "end")]
    mine = next((a.get("responseStatus") for a in event.get("attendees", []) if a.get("self")), "")
    if not all(ends) or mine == "declined":
        return None
    begins, over = (dt.datetime.fromisoformat(v.replace("Z", "+00:00")).astimezone(tz) for v in ends)
    return begins, over


def read_only() -> ToolResult:
    return ToolResult("The calendar is read-only for the user.", error=True)


# ---- times


def to_api(when: dt.datetime | dt.date, tz) -> dict:
    if isinstance(when, dt.datetime):
        return {"dateTime": when.isoformat(), "timeZone": str(tz.key)}
    return {"date": when.isoformat()}


def from_api(value: dict, tz) -> str:
    if "date" in value:
        return value["date"]
    if not value.get("dateTime"):
        return "?"
    when = dt.datetime.fromisoformat(value.get("dateTime", "").replace("Z", "+00:00"))
    return dates.editable(when.astimezone(tz))


def day_field(start: str) -> Field:
    """Which day it is, on the card, in words: the person sees at once if it's the wrong one."""
    return Field("Day", dates.in_words(start), "info")


# The person's own answer to an invitation, on its line; an accepted one, or their own event, says nothing
ANSWERS = {"declined": "declined", "tentative": "replied maybe", "needsAction": "not replied"}


def describe(event: dict, tz) -> str:
    start, end = from_api(event.get("start", {}), tz), from_api(event.get("end", {}), tz)
    parts = [f"[{event.get('id', '')}] {event.get('summary', '(no title)')}: {start} to {end}"]
    if event.get("location"):
        parts.append(f"at {event['location']}")
    guests = [a.get("email", "") for a in event.get("attendees", []) if not a.get("self")]
    if guests:
        parts.append(f"with {', '.join(guests)}")
    mine = next((a.get("responseStatus", "") for a in event.get("attendees", []) if a.get("self")), "")
    if mine in ANSWERS:  # their own answer to an invitation (2026-12-01: declined events read as going)
        parts.append(ANSWERS[mine])
    return ", ".join(parts)


GUESTS = 5  # the Guests field of event_fields


def guests(values: list[str]) -> guard.Outgoing:
    """The one value of an event's guests: read once, as an email's recipients are."""
    found = recipients.read({"Guests": values[GUESTS]})
    shown = [*values[:GUESTS], recipients.render(found.found), *values[GUESTS + 1 :]]
    return guard.Outgoing(to=found.addresses, unread=found.unread, values=tuple(shown), data=found.addresses)


# ---- reading


async def calendar_list(args: dict, ctx: ToolContext) -> ToolResult:
    tz = dates.tz(ctx)
    start = dates.when_of(args.get("start"), tz)
    if start is None:
        return ToolResult(
            "start is not a date or a time. Give start as 'YYYY-MM-DD' or 'YYYY-MM-DD HH:MM', in local time.",
            error=True,
        )
    end = dates.when_of(args.get("end"), tz) if args.get("end") else None
    if isinstance(start, dt.date) and not isinstance(start, dt.datetime):
        start = dt.datetime.combine(start, dt.time(), tz)
    words = " ".join(str(args.get("query", "") or "").split())
    count = bounded(args, "max", 1, MAX_EVENTS, 25)
    if isinstance(count, ToolResult):
        return count
    window = free_window(args)
    if isinstance(window, ToolResult):
        return window
    if end is None and words:  # a search: a year either side (one day found nothing for "natalia", 2026-11-29)
        start, end = start - SEARCH_SPAN, start + SEARCH_SPAN
    elif end is None:
        end = start + dt.timedelta(days=1)
    elif not isinstance(end, dt.datetime):
        end = dt.datetime.combine(end + dt.timedelta(days=1), dt.time(), tz)  # through the end of that day
    query = {"timeMin": start.isoformat(), "timeMax": end.isoformat(), "singleEvents": "true"}
    query |= {"orderBy": "startTime", "maxResults": count}
    if words:
        query["q"] = words
    conns = accounts(ctx, args.get("account"))
    if isinstance(conns, ToolResult):
        return conns
    # Every calendar of every account unless one is named
    cals = await (which(ctx, args) if args.get("calendar") else calendars(ctx, conns))
    if isinstance(cals, ToolResult):
        return cals
    cals = cals if isinstance(cals, list) else [cals]
    rows, empty, failed, outside, cut, busy, read = [], [], [], [], [], [], []
    for cal in cals:
        found = await call(ctx, "GET", cal.events, cal.conn, params=query)
        if isinstance(found, ToolResult):
            if len(cals) == 1:
                return found
            failed.append(cal.where)
            continue
        events = found.get("items", [])
        for e in events:
            line = describe(e, tz)
            outside.append(Outside(line, kind="Event", name=f"Calendar: {e.get('summary', '')}"))
            read.append((f"event {e.get('id', '')}", from_api(e.get("start", {}), tz)))
            busy += filter(None, [timed(e, tz)])
            rows.append((from_api(e.get("start", {}), tz), f"{line}, {cal.where}"))
        if not events:
            empty.append(cal.where)
        if found.get("nextPageToken"):
            cut.append((from_api(events[-1].get("start", {}), tz), cal.where))
    out = [line for _, line in sorted(rows, key=lambda r: r[0])]
    span = f"from {dates.editable(start)} to {dates.editable(end)}"
    if empty:
        out.append(f"These calendars have no events {span}: " + "; ".join(empty) + ".")
    if failed:
        out.append("The call did not read these calendars: " + "; ".join(failed) + ".")
    if cut:
        out.append(
            f"The result does not hold all events of {'; '.join(w for _, w in cut)}. For the other events, give start "
            f"“{min(t for t, _ in cut)}” and end “{dates.editable(end)}”, or a higher max."
        )
    if not words and end - start <= FREE_SPAN:
        out += free_time(busy, start, end, window)
    return ToolResult("\n".join(out), outside=outside, read=read)


# ---- changing (a send: always a card)


def calendar_fields(cal: Cal) -> list[Field]:
    fields = [Field("Calendar", cal.name, "info")]
    if cal.of_others:
        fields.append(Field("Shared", "Yes: a calendar of other people, who will see the change", "info"))
    return fields


def event_fields(title, start, end, where, notes, guests) -> list[Field]:
    return [
        Field("What", title),
        Field("Starts", start),
        Field("Ends", end),
        Field("Where", where),
        Field("Notes", notes, "longtext"),
        Field("Guests", guests),
    ]


def event_body(values: list[str], tz, invited: tuple[str, ...]) -> dict | str:
    """The event from the card's values and the guests read from them, or what's wrong with them."""
    title, start_s, end_s, where, notes = (v.strip() for v in values[:5])
    start, end = dates.when_of(start_s, tz), dates.when_of(end_s, tz) if end_s else None
    if not title or start is None:
        return "the event has no title, or no start as 'YYYY-MM-DD HH:MM', or 'YYYY-MM-DD' for a whole day"
    if end is None:
        end = start + (dt.timedelta(hours=1) if isinstance(start, dt.datetime) else dt.timedelta(days=1))
    if type(end) is not type(start) or end <= start:
        return "the end is not after the start, or one of the two is a time and the other is a whole day"
    body = {"summary": title, "start": to_api(start, tz), "end": to_api(end, tz)}
    body |= {"location": where, "description": notes}
    body["attendees"] = [{"email": g} for g in invited]
    return body


async def calendar_add(args: dict, ctx: ToolContext) -> ToolResult:
    tz = dates.tz(ctx)
    start = dates.when_of(args.get("start"), tz)
    if start is None:
        return ToolResult(
            "start is not a time or a date. Give start as 'YYYY-MM-DD HH:MM' in local time, or 'YYYY-MM-DD' for a "
            "whole day.",
            error=True,
        )
    end = dates.when_of(args.get("end"), tz) if args.get("end") else None
    cal = await which(ctx, args)
    if isinstance(cal, ToolResult):
        return cal
    if not cal.writable:
        return read_only()
    fields = event_fields(
        " ".join(str(args.get("title", "")).split()),
        dates.editable(start),
        dates.editable(end) if end else "",
        " ".join(str(args.get("location", "") or "").split()),
        messages.signed(str(args.get("notes", "") or ""), medium="event"),
        str(args.get("guests", "") or "").strip(),
    )
    fields += [*calendar_fields(cal), day_field(fields[1].value)]
    invite = " and invite the guests" if fields[5].value else ""
    decision, refused = await guard.send(
        ctx,
        "calendar",
        f"Add this to {cal.label}{invite}?",
        fields,
        build=guests,
        card=cal.of_others,
        on=cal.key,
        covers=f"new events in {cal.label}",
    )
    if refused:
        return refused
    body = event_body(decision.values, tz, decision.built)
    if isinstance(body, str):
        return ToolResult(f"The call added no event: {body}. Ask the user.", error=True)
    sends = "all" if body["attendees"] else "none"
    made = await call(ctx, "POST", cal.events, cal.conn, params={"sendUpdates": sends}, json=body)
    if isinstance(made, ToolResult):
        return made
    told = "; invitations sent." if sends == "all" else "."
    return ToolResult(
        f"The call added the event with the id [{made.get('id', '')}]{told}",
        did=f"Added: {describe(made, tz)}, {cal.where}{told}",
    )


async def _event(ctx: ToolContext, args: dict) -> tuple[Cal, dict] | ToolResult:
    """The event and its calendar, read from Google: the card shows what's really there. Looked for in the calendar
    named; when it isn't there, in every calendar of theirs (seen: an event in "Family" moved with no calendar
    named got "not found", and the model added a copy instead)."""
    event_id = str(args.get("id", ""))
    if not re.fullmatch(r"[A-Za-z0-9_\-]{1,1024}", event_id):
        return ToolResult(
            "id is not the id of an event. Give the id exactly as a result of calendar_list gives it.", error=True
        )
    cal = await which(ctx, args)
    if isinstance(cal, ToolResult):
        return cal
    event = await call(ctx, "GET", f"{cal.events}/{event_id}", cal.conn)
    if isinstance(event, ToolResult) and "HTTP 404" in event.text:
        conns = accounts(ctx, "")
        everywhere = await calendars(ctx, conns) if isinstance(conns, list) else []
        for other in everywhere if isinstance(everywhere, list) else []:
            if other.id == cal.id and other.conn == cal.conn:
                continue
            found = await call(ctx, "GET", f"{other.events}/{event_id}", other.conn)
            if not isinstance(found, ToolResult) and found.get("status") != "cancelled":
                cal, event = other, found
                break
    if isinstance(event, ToolResult):
        if "HTTP 404" in event.text:
            return ToolResult(
                "No calendar of the user has an event with this id. Do not add a new event.",
                error=True,
            )
        return event
    if not cal.writable:
        return read_only()
    return cal, event


async def calendar_update(args: dict, ctx: ToolContext) -> ToolResult:
    tz = dates.tz(ctx)
    found = await _event(ctx, args)
    if isinstance(found, ToolResult):
        return found
    cal, event = found

    def new(key: str, current: str) -> str:
        value = args.get(key)
        return current if value in (None, "") else " ".join(str(value).split())

    current_guests = ", ".join(a.get("email", "") for a in event.get("attendees", []) if not a.get("self"))
    start = dates.when_of(args.get("start"), tz) if args.get("start") else None
    end = dates.when_of(args.get("end"), tz) if args.get("end") else None
    if (args.get("start") and start is None) or (args.get("end") and end is None):
        return ToolResult(
            "start or end is not a time or a date. Give start and end as 'YYYY-MM-DD HH:MM' in local time, or "
            "'YYYY-MM-DD' for a whole day.",
            error=True,
        )
    fields = event_fields(
        new("title", event.get("summary", "")),
        dates.editable(start) if start else from_api(event.get("start", {}), tz),
        dates.editable(end) if end else from_api(event.get("end", {}), tz),
        new("location", event.get("location", "")),
        messages.signed(str(args["notes"]), medium="event")
        if args.get("notes")
        else str(event.get("description", "") or "").strip(),
        new("guests", current_guests),
    )
    fields += [*calendar_fields(cal), day_field(fields[1].value)]
    title = f"Change “{event.get('summary', 'this event')}”?"

    def all_told(values: list[str]) -> guard.Outgoing:
        kept = guests(values)
        to = tuple(dict.fromkeys([*kept.to, *current_guests.split(", ")])) if current_guests else kept.to
        return replace(kept, to=to)

    decision, refused = await guard.send(
        ctx,
        "calendar",
        title,
        fields,
        what="calendar_change",
        build=all_told,
        card=cal.of_others,
        on=f"{cal.key}:{event['id']}",
        covers=f"“{event.get('summary', 'this event')}”",
    )
    if refused:
        return refused
    body = event_body(decision.values, tz, decision.built)
    if isinstance(body, str):
        return ToolResult(f"The call changed no event: {body}. Ask the user.", error=True)
    sends = "all" if body["attendees"] or current_guests else "none"
    done = await call(ctx, "PATCH", f"{cal.events}/{event['id']}", cal.conn, params={"sendUpdates": sends}, json=body)
    if isinstance(done, ToolResult):
        return done
    told = "; guests were told." if sends == "all" else "."
    return ToolResult(f"The call changed the event{told}", did=f"Changed: {describe(done, tz)}, {cal.where}{told}")


async def calendar_delete(args: dict, ctx: ToolContext) -> ToolResult:
    tz = dates.tz(ctx)
    found = await _event(ctx, args)
    if isinstance(found, ToolResult):
        return found
    cal, event = found
    guests = [a.get("email", "") for a in event.get("attendees", []) if not a.get("self")]
    fields = [Field("Event", describe(event, tz).split("] ", 1)[-1], "info"), *calendar_fields(cal)]
    if guests:
        fields.append(Field("Guests told", ", ".join(guests), "info"))
    told = guard.Outgoing(to=tuple(guests)) if guests else guard.Outgoing()
    _, refused = await guard.send(
        ctx,
        "calendar_delete",
        f"Delete this event from {cal.label}?",
        fields,
        build=lambda values: told,
        card=cal.of_others,
        on=f"{cal.key}:{event['id']}",
        covers=f"“{event.get('summary', 'this event')}”",
    )
    if refused:
        return refused
    done = await call(
        ctx, "DELETE", f"{cal.events}/{event['id']}", cal.conn, params={"sendUpdates": "all" if guests else "none"}
    )
    if isinstance(done, ToolResult):
        return done
    return ToolResult("The call deleted the event.", did=f"Deleted “{event.get('summary', '')}”, {cal.where}.")


WHEN = "local time 'YYYY-MM-DD HH:MM', or 'YYYY-MM-DD' for a whole day"
ACCOUNT_ARG = string("The address of the account; the first account when not given")
CALENDAR_ARG = string("The name of the calendar; the primary calendar of the account when not given")
EVENT_ACCOUNT = string("As calendar_list gives it")
EVENT_CALENDAR = string("As calendar_list gives it")


SOURCE = "calendar"


def register(reg: Registry) -> None:
    reg.add(
        Tool(
            "calendar_list",
            "List the events of the calendars of the user from start to end, each with its id, account and calendar. "
            "Without end, the range is 1 day. With query and without end, the range is 1 year before and 1 year "
            "after start. Without query and for a maximum of 31 days, the result also gives the free time of each "
            "day, with the weekday. free_from, free_to and free_minutes limit the free time to the ranges between "
            "the two times of day that are that long or longer.",
            params(
                ["start"],
                start=string("The start, as " + WHEN),
                end=string("The end, in the form of start; a date includes the whole day"),
                query=string("The words to find"),
                account=string("The address of the account; all accounts when not given"),
                calendar=string("The name of the calendar; all calendars when not given"),
                max=integer(f"The maximum number of events for each calendar, 1 to {MAX_EVENTS:,}; 25 when not given"),
                free_from=string("HH:MM"),
                free_to=string("HH:MM"),
                free_minutes=integer(),
            ),
            calendar_list,
        ),
        PRIVATE_READ,
        SOURCE,
    )
    reg.add(
        Tool(
            "calendar_add",
            "Add an event to a calendar of the user. Each guest gets an invitation from the address of the account.",
            params(
                ["title", "start"],
                title=string(),
                start=string("The start, as " + WHEN),
                end=string(
                    "The end, in the form of start; when not given, 1 hour after start, or 1 day for a whole day"
                ),
                location=string(),
                notes=string(),
                guests=string("The email addresses of the guests, separated by commas"),
                account=ACCOUNT_ARG,
                calendar=CALENDAR_ARG,
            ),
            calendar_add,
        ),
        TOPIC,
        SOURCE,
    )
    reg.add(
        Tool(
            "calendar_update",
            "Change one event by its id, as a result of calendar_list gives it. Give only the arguments that change.",
            params(
                ["id"],
                id=string(),
                title=string(),
                start=string("The new start, as " + WHEN),
                end=string(),
                location=string(),
                notes=string(),
                guests=string("The whole new list of guests, separated by commas"),
                account=EVENT_ACCOUNT,
                calendar=EVENT_CALENDAR,
            ),
            calendar_update,
        ),
        TOPIC,
        SOURCE,
    )
    reg.add(
        Tool(
            "calendar_delete",
            "Delete one event by its id, as a result of calendar_list gives it.",
            params(
                ["id"],
                id=string(),
                account=EVENT_ACCOUNT,
                calendar=EVENT_CALENDAR,
            ),
            calendar_delete,
        ),
        TOPIC,
        SOURCE,
    )
