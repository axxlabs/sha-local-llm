# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Google Calendar through its REST API (SPEC §3.4.49-51, §3.4.132-133).

The same Google connection as email (tools/google.py): one OAuth client per computer, one token per person, looked
up from the account running the task. Reading is `read`; adding,
changing and deleting events are `send` actions, always shown to the person with the exact event.
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field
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
    "The calendar isn't connected for this person yet: their Google connection was made before sha could use "
    "calendars. Tell them to connect again in the app (Settings → Accounts → Add) and allow the calendar "
    "on Google's page. Don't suggest any other way."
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
    conn: dict = field(default_factory=dict, compare=False)  # the connected account it's in (SPEC §3.4)

    @property
    def events(self) -> str:
        return f"/calendars/{quote(self.id, safe='')}/events"

    @property
    def account(self) -> str:
        return self.conn.get("email", "")

    @property
    def label(self) -> str:
        """For the person, on a card."""
        if self.id == "primary":
            return f"your calendar ({self.account})"
        return f"the “{self.name}” calendar ({self.account})"

    @property
    def where(self) -> str:
        """For the model: the calendar's name and its account (SPEC §3.4.132)."""
        return f"calendar “{self.name}”, account {self.account}"


def own(conn: dict) -> Cal:
    """The primary calendar of a connected account, named by its address."""
    return Cal("primary", conn["email"], True, conn)


def accounts(ctx: ToolContext, account) -> list[dict] | ToolResult:
    """The connections with the calendar (SPEC §3.4.46-48): all of them, or the one whose address the model gave."""
    conns = google.connections(ctx.account, google.EVENTS)
    if not conns:
        return ToolResult(google.unavailable(ctx.account, google.EVENTS), error=True)
    wanted = " ".join(str(account or "").split())
    if not wanted:
        return conns
    conn = google.pick(ctx.account, wanted, google.EVENTS)
    if conn is None:
        return ToolResult(f"No account “{wanted}”. The accounts: {', '.join(c['email'] for c in conns)}.", error=True)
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
            cals.append(Cal(c["id"], title, c.get("accessRole") in ("owner", "writer"), conn))
    return cals


async def which(ctx: ToolContext, args: dict) -> Cal | ToolResult:
    """The calendar of the `account` and `calendar` arguments (SPEC §3.4.133): without a name, the account's own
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
    names = "; ".join(c.where for c in cals) or "none"
    return ToolResult(f"No single calendar “{name}”. The calendars: {names}.", error=True)


FREE_FORM = "free_from and free_to: times of day as HH:MM, free_from before free_to. free_minutes: 1 or more."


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
    return ToolResult("That calendar is read-only for the user.", error=True)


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
    """The one value of an event's guests: read once, as an email's recipients are (SPEC §5.5.9)."""
    found = recipients.read({"Guests": values[GUESTS]})
    shown = [*values[:GUESTS], recipients.render(found.found), *values[GUESTS + 1 :]]
    return guard.Outgoing(to=found.addresses, unread=found.unread, values=tuple(shown), data=found.addresses)


# ---- reading


async def calendar_list(args: dict, ctx: ToolContext) -> ToolResult:
    tz = dates.tz(ctx)
    start = dates.when_of(args.get("start"), tz)
    if start is None:
        return ToolResult("Give start as 'YYYY-MM-DD' or 'YYYY-MM-DD HH:MM' (local time).", error=True)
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
    # Every calendar of every account unless one is named (SPEC §3.4.50)
    cals = await (which(ctx, args) if args.get("calendar") else calendars(ctx, conns))
    if isinstance(cals, ToolResult):
        return cals
    cals = cals if isinstance(cals, list) else [cals]
    rows, empty, failed, outside, cut, busy = [], [], [], [], [], []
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
            outside.append(Outside(line))  # the event as Google has it
            busy += filter(None, [timed(e, tz)])
            rows.append((from_api(e.get("start", {}), tz), f"{line}, {cal.where}"))
        if not events:
            empty.append(cal.where)
        if found.get("nextPageToken"):
            cut.append((from_api(events[-1].get("start", {}), tz), cal.where))
    out = [line for _, line in sorted(rows, key=lambda r: r[0])]
    span = f"from {dates.editable(start)} to {dates.editable(end)}"
    if empty:
        out.append(f"No events {span} in: " + "; ".join(empty) + ".")
    if failed:
        out.append("Couldn't read: " + "; ".join(failed) + ".")
    if cut:
        out.append(
            f"More events in {'; '.join(w for _, w in cut)}: start “{min(t for t, _ in cut)}” and end "
            f"“{dates.editable(end)}”, or a higher max."
        )
    if not words and end - start <= FREE_SPAN:
        out += free_time(busy, start, end, window)
    return ToolResult("\n".join(out), outside=outside)


# ---- changing (a send: always a card, SPEC §5.2)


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
        return "the event needs a title and a start ('YYYY-MM-DD HH:MM', or 'YYYY-MM-DD' for a whole day)"
    if end is None:
        end = start + (dt.timedelta(hours=1) if isinstance(start, dt.datetime) else dt.timedelta(days=1))
    if type(end) is not type(start) or end <= start:
        return "the end must be after the start, and both times or both whole days"
    body = {"summary": title, "start": to_api(start, tz), "end": to_api(end, tz)}
    body |= {"location": where, "description": notes}
    body["attendees"] = [{"email": g} for g in invited]
    return body


async def calendar_add(args: dict, ctx: ToolContext) -> ToolResult:
    tz = dates.tz(ctx)
    start = dates.when_of(args.get("start"), tz)
    if start is None:
        return ToolResult("Give start as 'YYYY-MM-DD HH:MM' (local time), or 'YYYY-MM-DD' for a whole day.", error=True)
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
    fields += [Field("Calendar", cal.name, "info"), day_field(fields[1].value)]
    invite = " and invite the guests" if fields[5].value else ""
    decision, refused = await guard.send(ctx, "calendar", f"Add this to {cal.label}{invite}?", fields, build=guests)
    if refused:
        return refused
    body = event_body(decision.values, tz, decision.built)
    if isinstance(body, str):
        return ToolResult(f"Not added: {body}. Ask the user.", error=True)
    sends = "all" if body["attendees"] else "none"
    made = await call(ctx, "POST", cal.events, cal.conn, params={"sendUpdates": sends}, json=body)
    if isinstance(made, ToolResult):
        return made
    told = "; invitations sent." if sends == "all" else "."
    return ToolResult(f"Added: [{made.get('id', '')}]{told}", did=f"Added: {describe(made, tz)}, {cal.where}{told}")


async def _event(ctx: ToolContext, args: dict) -> tuple[Cal, dict] | ToolResult:
    """The event and its calendar, read from Google: the card shows what's really there. Looked for in the calendar
    named; when it isn't there, in every calendar of theirs (seen: an event in "Family" moved with no calendar
    named got "not found", and the model added a copy instead)."""
    event_id = str(args.get("id", ""))
    if not re.fullmatch(r"[A-Za-z0-9_\-]{1,1024}", event_id):
        return ToolResult("Give the event's id, as the calendar read shows it.", error=True)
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
                "No event has that id in any of the user's calendars; don't add a new one.",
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
        return ToolResult("Give times as 'YYYY-MM-DD HH:MM' (local time), or 'YYYY-MM-DD' for a whole day.", error=True)
    fields = event_fields(
        new("title", event.get("summary", "")),
        dates.editable(start) if start else from_api(event.get("start", {}), tz),
        dates.editable(end) if end else from_api(event.get("end", {}), tz),
        new("location", event.get("location", "")),
        str(args.get("notes") or event.get("description", "") or "").strip(),
        new("guests", current_guests),
    )
    fields += [Field("Calendar", cal.name, "info"), day_field(fields[1].value)]
    title = f"Change “{event.get('summary', 'this event')}”?"
    decision, refused = await guard.send(ctx, "calendar", title, fields, what="calendar_change", build=guests)
    if refused:
        return refused
    body = event_body(decision.values, tz, decision.built)
    if isinstance(body, str):
        return ToolResult(f"Not changed: {body}. Ask the user.", error=True)
    sends = "all" if body["attendees"] or current_guests else "none"
    done = await call(ctx, "PATCH", f"{cal.events}/{event['id']}", cal.conn, params={"sendUpdates": sends}, json=body)
    if isinstance(done, ToolResult):
        return done
    told = "; guests were told." if sends == "all" else "."
    return ToolResult(f"Changed{told}", did=f"Changed: {describe(done, tz)}, {cal.where}{told}")


async def calendar_delete(args: dict, ctx: ToolContext) -> ToolResult:
    tz = dates.tz(ctx)
    found = await _event(ctx, args)
    if isinstance(found, ToolResult):
        return found
    cal, event = found
    guests = [a.get("email", "") for a in event.get("attendees", []) if not a.get("self")]
    fields = [Field("Event", describe(event, tz).split("] ", 1)[-1], "info"), Field("Calendar", cal.name, "info")]
    if guests:
        fields.append(Field("Guests told", ", ".join(guests), "info"))
    _, refused = await guard.send(ctx, "calendar_delete", f"Delete this event from {cal.label}?", fields)
    if refused:
        return refused
    done = await call(
        ctx, "DELETE", f"{cal.events}/{event['id']}", cal.conn, params={"sendUpdates": "all" if guests else "none"}
    )
    if isinstance(done, ToolResult):
        return done
    return ToolResult("Deleted.", did=f"Deleted “{event.get('summary', '')}”, {cal.where}.")


WHEN = "Local time 'YYYY-MM-DD HH:MM', or 'YYYY-MM-DD' for a whole day"
ACCOUNT_ARG = string("Optional: the account's address; the first account if not given")
CALENDAR_ARG = string("Optional: the calendar's name; the account's own calendar if not given")
EVENT_ACCOUNT = string("Optional: the event's account, as the calendar read shows it")
EVENT_CALENDAR = string("Optional: the event's calendar, as the calendar read shows it")


SOURCE = "calendar"


def register(reg: Registry) -> None:
    reg.add(
        Tool(
            "calendar_list",
            "Events of the user's Google calendars from start to end (one day without end; with query and no end, a "
            "year either side of start). Each event has its id, account and calendar. Then each day's free time, "
            "with its weekday: with free_from, free_to and free_minutes, only the free ranges between the two times "
            "of that length or more.",
            params(
                ["start"],
                start=string(WHEN),
                end=string("Optional, the same format; a date means through the end of that day"),
                query=string("Optional words to match"),
                account=string("Optional: the account's address; all accounts if not given"),
                calendar=string("Optional: the calendar's name; all calendars if not given"),
                max=integer(f"Events per calendar, 1-{MAX_EVENTS:,}; 25 if not given"),
                free_from=string("Optional: free time only from this time of day, HH:MM"),
                free_to=string("Optional: free time only to this time of day, HH:MM"),
                free_minutes=integer("Optional: free ranges of this many minutes or more"),
            ),
            calendar_list,
        ),
        PRIVATE_READ,
        SOURCE,
    )
    reg.add(
        Tool(
            "calendar_add",
            "Add an event to a calendar of the user. Guests get an invitation from the account's address.",
            params(
                ["title", "start"],
                title=string("What it is"),
                start=string(WHEN),
                end=string("Optional; an hour after the start (or one day) if not given"),
                location=string("Optional place or address"),
                notes=string("Optional details"),
                guests=string("Optional guests' email addresses, comma-separated"),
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
            "Change an event by its id, as the calendar read shows it; give only what changes.",
            params(
                ["id"],
                id=string("The event's id"),
                title=string("Optional new title"),
                start=string("Optional new start, " + WHEN),
                end=string("Optional new end"),
                location=string("Optional new place"),
                notes=string("Optional new details"),
                guests=string("Optional: the full new guest list, comma-separated"),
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
            "Delete an event by its id, as the calendar read shows it.",
            params(
                ["id"],
                id=string("The event's id"),
                account=EVENT_ACCOUNT,
                calendar=EVENT_CALENDAR,
            ),
            calendar_delete,
        ),
        TOPIC,
        SOURCE,
    )
