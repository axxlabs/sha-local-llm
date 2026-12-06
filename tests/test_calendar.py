# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""Google Calendar (SPEC §3.4.49-51), against a fake Calendar API with two people's calendars."""

from __future__ import annotations

import json
import os
from urllib.parse import quote

import httpx
import pytest

from sha_local import messages
from sha_local.approvals import Decision
from sha_local.policy.gate import Action, Facts, decide
from sha_local.tools import calendar
from sha_local.tools import google as gapi

from .test_mail import FakeApprovals, call, ctx_for, two  # noqa: F401  (the fixture)

EVENTS = {
    "at-fe": {
        "ev1": {
            "id": "ev1",
            "summary": "Dentist",
            "start": {"dateTime": "2026-11-26T09:30:00Z"},
            "end": {"dateTime": "2026-11-26T10:00:00Z"},
            "location": "High St",
        }
    },
    "at-fe2": {"ev7": {"id": "ev7", "summary": "Team offsite", "start": {"date": "2026-11-26"}}},
    "at-hb": {"ev9": {"id": "ev9", "summary": "Haibo's private thing", "start": {"date": "2026-11-26"}}},
}
FAMILY = "fam123@group.calendar.google.com"
FAMILY_EVENTS = {"ev5": {"id": "ev5", "summary": "School play", "start": {"date": "2026-11-27"}}}
CALENDARS = [
    {"id": "fe@example.com", "summary": "fe@example.com", "accessRole": "owner", "primary": True},
    {"id": FAMILY, "summary": "Family", "accessRole": "writer"},
    {"id": "en.uk#holiday@group.v.calendar.google.com", "summary": "Holidays in the UK", "accessRole": "reader"},
]


WORK = {"id": "fe.work@example.com", "summary": "fe.work@example.com", "accessRole": "owner", "primary": True}


class FakeCalendar:
    def __init__(self, scoped: bool = True) -> None:
        self.scoped = scoped
        self.writes: list[tuple[str, str, dict, dict]] = []  # method, path, params, body
        self.reads: list[dict] = []  # each events search's params

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if str(request.url).startswith(gapi.TOKEN_URL):
            from urllib.parse import parse_qs

            token = {"rt-fe": "at-fe", "rt-fe2": "at-fe2", "rt-hb": "at-hb"}[
                parse_qs(request.content.decode())["refresh_token"][0]
            ]
            return httpx.Response(200, json={"access_token": token, "expires_in": 3600})
        box = EVENTS.get(request.headers.get("authorization", "").removeprefix("Bearer "))
        if box is None:
            return httpx.Response(401)
        if not self.scoped:  # a token from before the calendar was asked for
            return httpx.Response(403, json={"error": {"message": "Request had insufficient authentication scopes."}})
        params = dict(request.url.params)
        self.token = request.headers.get("authorization", "").removeprefix("Bearer ")
        if request.url.path == "/calendar/v3/users/me/calendarList":
            if self.token == "at-fe2":
                return httpx.Response(200, json={"items": [WORK]})
            return httpx.Response(200, json={"items": CALENDARS})
        raw = request.url.raw_path.decode().split("?")[0].removeprefix("/calendar/v3/calendars/")
        cal_id, _, path = raw.partition("/")
        path = "/" + path
        if cal_id == quote(FAMILY, safe=""):
            box = FAMILY_EVENTS
        elif cal_id != "primary":
            return httpx.Response(404)
        self.calendar = cal_id
        if path == "/events" and request.method == "GET":
            self.reads.append(params)
            q = params.get("q", "").lower()
            return httpx.Response(200, json={"items": [e for e in box.values() if q in json.dumps(e).lower()]})
        if path.startswith("/events/") and request.method == "GET":
            event = box.get(path.split("/")[2])
            return httpx.Response(200, json=event) if event else httpx.Response(404)
        body = json.loads(request.content) if request.content else {}
        self.writes.append((request.method, path, params, body))
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(200, json={"id": "new1", **body})


@pytest.fixture
def cal(monkeypatch):
    fake = FakeCalendar()
    monkeypatch.setattr(gapi, "TRANSPORT", httpx.MockTransport(fake))
    gapi._tokens.clear()
    return fake


async def test_reading_reaches_only_the_running_persons_calendar(cal, two, config):  # noqa: F811
    fe, hb = two
    ctx = ctx_for(fe, config)
    found = await call("calendar_list", {"start": "2026-11-26"}, ctx)
    assert "[ev1] Dentist" in found.text and "at High St" in found.text and "Haibo" not in found.text
    other = await call("calendar_list", {"start": "2026-11-26"}, ctx_for(hb, config))
    assert "Haibo's private thing" in other.text and "Dentist" not in other.text
    assert (await call("calendar_list", {"start": "next tuesday"}, ctx)).error


async def test_a_search_with_words_and_no_end_looks_a_year_either_side(cal, two, config):  # noqa: F811
    """SPEC §3.4: a search for "natalia" that looked at one day found nothing (2026-11-29)."""
    fe, _ = two
    await call("calendar_list", {"start": "2026-11-29", "query": "natalia"}, ctx_for(fe, config))
    assert cal.reads[-1]["timeMin"].startswith("2025-11-29") and cal.reads[-1]["timeMax"].startswith("2027-11-29")
    await call("calendar_list", {"start": "2026-11-29"}, ctx_for(fe, config))
    assert cal.reads[-1]["timeMin"].startswith("2026-11-29") and cal.reads[-1]["timeMax"].startswith("2026-11-30")
    await call("calendar_list", {"start": "2026-11-29", "end": "2026-12-05", "query": "x"}, ctx_for(fe, config))
    assert cal.reads[-1]["timeMax"].startswith("2026-12-06")  # an end given is kept


async def test_adding_is_always_a_card_and_what_was_approved_is_what_is_saved(cal, two, config):  # noqa: F811
    fe, _ = two
    edited = ["Dinner at Flat Iron", "2026-11-27 20:00", "", "Kings Cross", "Ref FI-77", ""]
    approvals = FakeApprovals(Decision(True, values=edited))
    result = await calendar.calendar_add(
        {"title": "Dinner", "start": "2026-11-27 19:30", "location": "Kings Cross", "notes": "Ref FI-77"},
        ctx_for(fe, config, approvals),
    )
    card = approvals.asked[0]
    assert card.kind == "calendar" and card.title == "Add this to your calendar (fe@example.com)?"
    assert card.fields[:3] == [
        ("What", "Dinner", "text"),
        ("Starts", "2026-11-27 19:30", "text"),
        ("Ends", "", "text"),
    ]
    method, path, params, body = cal.writes[0]
    assert (method, path, params["sendUpdates"]) == ("POST", "/events", "none")
    assert body["summary"] == "Dinner at Flat Iron" and body["start"]["dateTime"].startswith("2026-11-27T20:00")
    assert body["end"]["dateTime"].startswith("2026-11-27T21:00")  # an hour, when no end was given
    assert (
        "Added to your calendar (fe@example.com)" in result.text
        and "approv" not in result.text
        and "card" not in result.text
    )


async def test_guests_get_invitations_only_through_the_card(cal, two, config):  # noqa: F811
    fe, _ = two
    approvals = FakeApprovals()  # declines
    result = await calendar.calendar_add(
        {"title": "Lunch", "start": "2026-11-28 13:00", "guests": "sam@example.com"}, ctx_for(fe, config, approvals)
    )
    assert result.error and "the user stopped it" in result.text and not cal.writes
    assert approvals.asked[0].title == "Add this to your calendar (fe@example.com) and invite the guests?"
    good = ["Lunch", "2026-11-28 13:00", "", "", "", "sam@example.com"]
    await calendar.calendar_add({"title": "Lunch", "start": "x"}, ctx_for(fe, config, FakeApprovals()))
    await calendar.calendar_add(
        {"title": "Lunch", "start": "2026-11-28 13:00"}, ctx_for(fe, config, FakeApprovals(Decision(True, values=good)))
    )
    _, _, params, body = cal.writes[-1]
    assert params["sendUpdates"] == "all" and body["attendees"] == [{"email": "sam@example.com"}]
    bad = ["Lunch", "2026-11-28 13:00", "", "", "", "not an address"]
    refused = await calendar.calendar_add(
        {"title": "Lunch", "start": "2026-11-28 13:00"}, ctx_for(fe, config, FakeApprovals(Decision(True, values=bad)))
    )
    assert refused.error and len(cal.writes) == 1


async def test_changing_and_deleting_are_cards_on_the_real_event(cal, two, config):  # noqa: F811
    fe, _ = two
    change = FakeApprovals(
        Decision(True, values=["Dentist", "2026-11-26 11:00", "2026-11-26 11:30", "High St", "", ""])
    )
    await calendar.calendar_update({"id": "ev1", "start": "2026-11-26 11:00"}, ctx_for(fe, config, change))
    assert change.asked[0].title == "Change “Dentist”?" and change.asked[0].fields[0] == ("What", "Dentist", "text")
    assert cal.writes[0][:2] == ("PATCH", "/events/ev1")
    delete = FakeApprovals(Decision(True, values=["x"]))
    done = await calendar.calendar_delete({"id": "ev1"}, ctx_for(fe, config, delete))
    assert delete.asked[0].kind == "calendar_delete" and cal.writes[-1][:2] == ("DELETE", "/events/ev1")
    assert "Deleted “Dentist”" in done.text
    assert (await calendar.calendar_delete({"id": "ev9"}, ctx_for(fe, config))).error  # Haibo's: not Fe's
    assert (await calendar.calendar_delete({"id": "../x"}, ctx_for(fe, config))).error


async def test_a_connection_from_before_the_calendar_says_to_connect_again(monkeypatch, two, config):  # noqa: F811
    monkeypatch.setattr(gapi, "TRANSPORT", httpx.MockTransport(FakeCalendar(scoped=False)))
    gapi._tokens.clear()
    fe, _ = two
    result = await call("calendar_list", {"start": "2026-11-26"}, ctx_for(fe, config))
    assert result.error and "Connections → Add" in result.text and "again" in result.text


def test_calendar_changes_are_sends():
    """SPEC §5.2.17-23: a card, unless trusted in Security."""
    assert decide(Action("send"), Facts()).outcome == "card"
    assert "https://www.googleapis.com/auth/calendar.events" in gapi.SCOPES


async def test_the_calendar_is_chosen_by_the_name_the_person_used(cal, two, config):  # noqa: F811
    fe, _ = two
    ctx = ctx_for(fe, config)
    family = await call("calendar_list", {"start": "2026-11-27", "calendar": "family calendar"}, ctx)
    assert "School play" in family.text and "Family" in family.text and "Dentist" not in family.text
    approvals = FakeApprovals(Decision(True, values=["Bake sale", "2026-11-29", "", "", "", "", "Family"]))
    added = await calendar.calendar_add(
        {"title": "Bake sale", "start": "2026-11-29", "calendar": "Family"}, ctx_for(fe, config, approvals)
    )
    assert approvals.asked[0].title == "Add this to the “Family” calendar (fe@example.com)?"
    assert ("Calendar", "Family", "info") in approvals.asked[0].fields
    assert cal.calendar == quote(FAMILY, safe="") and "Added to the “Family” calendar (fe@example.com)" in added.text
    unknown = await call("calendar_list", {"start": "2026-11-27", "calendar": "Work"}, ctx)
    assert unknown.error and "“Family”" in unknown.text and "“Holidays in the UK”" in unknown.text
    holidays = FakeApprovals()
    ro = await calendar.calendar_add(
        {"title": "x", "start": "2026-11-29", "calendar": "holidays"}, ctx_for(fe, config, holidays)
    )
    assert ro.error and "read-only" in ro.text and not holidays.asked  # never a card for what can't be done
    moved = await calendar.calendar_delete(
        {"id": "ev5", "calendar": "Family"}, ctx_for(fe, config, FakeApprovals(Decision(True, values=["", ""])))
    )
    assert "Deleted “School play” from the “Family” calendar (fe@example.com)" in moved.text


async def test_with_two_accounts_both_calendars_show_and_each_is_chosen_by_its_address(cal, two, config):  # noqa: F811
    fe, _ = two
    gapi.add_connection(fe, "gmail", "fe.work@example.com", "rt-fe2", list(gapi.SCOPES))
    ctx = ctx_for(fe, config)
    both = await call("calendar_list", {"start": "2026-11-26"}, ctx)
    assert "Dentist" in both.text and "Team offsite" in both.text
    assert "your calendar (fe.work@example.com)" in both.text and "your calendar (fe@example.com)" in both.text
    approvals = FakeApprovals(Decision(True, values=["Offsite dinner", "2026-11-26 19:00", "", "", "", "", "x"]))
    await calendar.calendar_add(
        {"title": "Offsite dinner", "start": "2026-11-26 19:00", "calendar": "fe.work@example.com"},
        ctx_for(fe, config, approvals),
    )
    assert approvals.asked[0].title == "Add this to your calendar (fe.work@example.com)?"
    assert cal.token == "at-fe2" and cal.writes[-1][:2] == ("POST", "/events")
    family = await call("calendar_list", {"start": "2026-11-27", "calendar": "Family"}, ctx)  # found in the first
    assert "School play" in family.text and cal.token == "at-fe"


async def test_an_event_in_another_calendar_is_found_and_moved_not_copied(cal, two, config):  # noqa: F811
    """Seen: "move it to this Saturday" called calendar_update with no calendar; the event was in "Family", so it got
    "not found" and the model added a copy. Now it's looked for in every calendar of theirs."""
    fe, _ = two
    change = FakeApprovals(Decision(True, values=["School play", "2026-11-28", "", "", "", "", "Family", "x"]))
    await calendar.calendar_update({"id": "ev5", "start": "2026-11-28"}, ctx_for(fe, config, change))  # no calendar
    card = change.asked[0]
    assert card.title == "Change “School play”?" and ("Calendar", "Family", "info") in card.fields
    assert ("Day", "Saturday 28 November 2026", "info") in card.fields  # the day in words, on the card
    assert cal.writes[-1][:2] == ("PATCH", "/events/ev5") and cal.calendar == quote(FAMILY, safe="")
    missing = await calendar.calendar_update({"id": "nosuchevent"}, ctx_for(fe, config))
    assert missing.error and "don't add a new one" in missing.text
    listed = await call("calendar_list", {"start": "2026-11-27", "calendar": "Family"}, ctx_for(fe, config))
    assert "School play: 2026-11-27" in listed.text


def test_the_context_gives_today_with_its_weekday_and_no_list_of_days(tmp_path):
    """The model works out other days itself (SPEC §3.5.12, 2026-11-29)."""
    import datetime as dt
    from zoneinfo import ZoneInfo

    from sha_local import context
    from sha_local.accounts import Accounts
    from sha_local.vault import Vault

    acct = Accounts(Vault(tmp_path, os.urandom(32))).create("Fe")
    now = dt.datetime(2026, 11, 24, 15, 0, tzinfo=ZoneInfo("Europe/London"))  # a Tuesday
    block = context.context_block(acct, "Europe/London", "Home", now)
    assert "Today: 24/11/2026 (2026-11-24 in tools), a Tuesday (Europe/London)." in block
    assert "next 14 days" not in block and "Wed 25/11/2026" not in block


async def test_every_event_sha_creates_is_signed_in_its_notes(cal, two, config):  # noqa: F811
    fe, _ = two
    approvals = FakeApprovals()  # declines: only the card matters here
    await calendar.calendar_add({"title": "Dentist", "start": "2026-11-30 09:00"}, ctx_for(fe, config, approvals))
    await calendar.calendar_add(
        {"title": "Dinner", "start": "2026-11-30 19:00", "notes": "Ref FI-77"}, ctx_for(fe, config, approvals)
    )
    notes = [dict((label, value) for label, value, _ in a.fields)["Notes"] for a in approvals.asked]
    created = messages.signature("", "event")
    assert notes == [created, f"Ref FI-77\n\n{created}"]
    assert messages.signed(f"x\n\n{created}", medium="event") == f"x\n\n{created}"  # never twice


async def test_with_no_calendar_named_every_calendar_is_searched(cal, two, config):  # noqa: F811
    """Seen: "my meeting with Natalia" was on the Family calendar; searching only the own calendar said none."""
    fe, _ = two
    found = await call("calendar_list", {"start": "2026-11-27"}, ctx_for(fe, config))
    assert "School play" in found.text and "“Family” calendar" in found.text
    assert "Holidays in the UK" in found.text  # one the fake can't read is named, and the others still answer


def test_an_event_line_says_the_persons_own_answer():
    """2026-12-01: declined events were listed as if the person were going."""
    from zoneinfo import ZoneInfo

    from sha_local.tools.calendar import describe

    tz = ZoneInfo("Europe/London")
    when = {"start": {"date": "2026-12-02"}, "end": {"date": "2026-12-03"}}

    def invited(status):
        return {
            **when,
            "id": "e1",
            "summary": "Sync",
            "attendees": [
                {"email": "me@example.com", "self": True, "responseStatus": status},
                {"email": "sam@example.com", "responseStatus": "accepted"},
            ],
        }

    assert describe(invited("declined"), tz).endswith("with sam@example.com, declined")
    assert describe(invited("tentative"), tz).endswith("replied maybe")
    assert describe(invited("needsAction"), tz).endswith("not replied")
    assert describe(invited("accepted"), tz).endswith("with sam@example.com")
    assert describe({**when, "id": "e2", "summary": "Gym"}, tz) == "[e2] Gym: 2026-12-02 to 2026-12-03"


async def test_the_calendar_without_its_list_is_the_persons_own_one(monkeypatch, two, config):  # noqa: F811
    """SPEC §3.4: the events given but not the list of calendars: sha uses the person's own calendar and never asks
    Google for the list."""
    cal = FakeCalendar()
    monkeypatch.setattr(gapi, "TRANSPORT", httpx.MockTransport(cal))
    gapi._tokens.clear()
    fe, _ = two
    fe.vault.write_json(
        fe.dir / "mail.json",
        {
            "connections": [
                {"provider": "gmail", "email": "fe@example.com", "refresh_token": "rt-fe", "scopes": [gapi.EVENTS]}
            ]
        },
    )
    cals = await calendar.calendars(ctx_for(fe, config))
    assert [c.id for c in cals] == ["primary"]
