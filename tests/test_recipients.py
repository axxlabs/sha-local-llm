# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""One recipient reader for the gate, the card and the header (SPEC §5.1.11-12, §5.2.54, §5.5.3-9)."""

from __future__ import annotations

import base64
import random
import re
from email import message_from_bytes, policy
from email.utils import getaddresses
from pathlib import Path

import pytest

from sha_local.approvals import Decision
from sha_local.policy import gate
from sha_local.policy.recipients import read, render
from sha_local.tools import calendar, guard, mail, trust

from .test_calendar import cal  # noqa: F401  (the fixture)
from .test_mail import FakeApprovals, ctx_for, google, two  # noqa: F401  (the fixtures)

SRC = Path(__file__).resolve().parents[1] / "sha_local"

ODD = [
    "alice@example.com, attacker @ evil . com",
    "attacker@ evil.com",
    "<attacker @evil.com>",
    "bob@evil.рф",
    '"Smith, Bob" <bob@x.com>',
    "Team: a@x.com, b@y.com;",
    "=?UTF-8?B?w4lsaXNl?= <elise@x.fr>",
    "mailto:Carl@Example.COM",
    "a@x.com; b@y.com",
    "a@x.com\nb@y.com",
    "a@x.com\n c@z.com",
    "Bob (work) <bob@x.com>",
    "bob＠example．com",
    "Bob Smith bob@x.com",
    "alice@例え.テスト",
    "J. Smith <j@x.com>",
    "a@x.com b@y.com",
]


def sent(fake) -> set[str]:
    raw = fake.sent[-1][1]["raw"]
    msg = message_from_bytes(base64.urlsafe_b64decode(raw), policy=policy.compat32)
    return {a.lower() for _, a in getaddresses(msg.get_all("To", []) + msg.get_all("Cc", []))}


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("a@x.com; b@y.com", ["a@x.com", "b@y.com"]),
        ("a@x.com\nb@y.com", ["a@x.com", "b@y.com"]),
        ('"Smith, Bob" <bob@x.com>, c@z.com', ["bob@x.com", "c@z.com"]),
        ("Team: a@x.com, b@y.com;", ["a@x.com", "b@y.com"]),
        ("=?UTF-8?B?w4lsaXNl?= <elise@x.fr>", ["elise@x.fr"]),
        ("mailto:Carl@Example.COM", ["carl@example.com"]),
        ("attacker @ evil . com", ["attacker@evil.com"]),
        ("<attacker @evil.com>", ["attacker@evil.com"]),
        ("bob@evil.рф", ["bob@evil.xn--p1ai"]),
        ("bob＠example．com", ["bob@example.com"]),
    ],
)
def test_each_form_is_found(text, want):
    r = read({"To": text})
    assert list(r.addresses) == want and r.unread == ()


def test_names_are_kept_and_decoded():
    assert read({"To": "=?UTF-8?B?w4lsaXNl?= <elise@x.fr>"}).found[0].name == "Élise"
    assert read({"To": '"Smith, Bob" <bob@x.com>'}).found[0].name == "Smith, Bob"


def test_what_is_not_an_address_is_unread():
    assert read({"To": "alice@example.com, some words"}).unread == ("some words",)
    assert read({"To": "a@b"}).unread == ("a@b",) and read({"To": "a@b"}).found == ()
    assert read({"To": '"bob@evil.com" <alice@x.com>'}).unread == ("bob@evil.com",)


def corpus() -> list[str]:
    rng = random.Random(7)
    alphabet = 'ab.@ ,;:<>"()\\\n=?-_+é例ｘ＠'
    return ODD + ["".join(rng.choice(alphabet) for _ in range(rng.randint(0, 30))) for _ in range(3000)]


def test_reading_what_was_rendered_gives_the_same():
    for text in corpus():
        r = read({"To": text})
        again = read({"To": render(r.found)})
        assert again.found == r.found and again.unread == (), text


@pytest.mark.parametrize("text", ODD)
async def test_the_header_the_gate_and_the_card_have_one_set(google, two, config, monkeypatch, text):  # noqa: F811
    fe, _ = two
    gated: list[tuple[str, ...]] = []
    decide = gate.decide

    def spy(a, f):
        gated.append(a.to)
        return decide(a, f)

    monkeypatch.setattr(guard, "decide", spy)
    approvals = FakeApprovals(Decision(True, values=[]))
    await mail.email_send({"to": text, "subject": "Hi", "body": "x"}, ctx_for(fe, config, approvals))
    card = dict((label, value) for label, value, _ in approvals.asked[0].fields)
    on_card = set(read({"To": card["To"]}).addresses)
    assert set(gated[0]) == on_card == sent(google) == set(read({"To": text}).addresses)


@pytest.mark.parametrize(
    "text", ["alice@example.com, attacker @ evil . com", "alice@example.com, attacker@ evil.com",
             "alice@example.com, <attacker @evil.com>", "alice@example.com, attacker@evil.рф"]
)  # fmt: skip
async def test_a_trusted_recipient_never_carries_another_past_the_card(google, two, config, monkeypatch, text):  # noqa: F811
    fe, _ = two
    trust.seen(fe, [("email:alice@example.com", "message")])
    assert trust.set_level(fe, "email:alice@example.com", "message")
    gated: list[tuple[str, ...]] = []
    decide = gate.decide
    monkeypatch.setattr(guard, "decide", lambda a, f: gated.append(a.to) or decide(a, f))
    approvals = FakeApprovals()  # declines
    result = await mail.email_send({"to": text, "subject": "Hi", "body": "x"}, ctx_for(fe, config, approvals))
    assert len(gated[0]) == 2 and "alice@example.com" in gated[0]
    assert len(approvals.asked) == 1 and result.error and not google.sent
    alone = await mail.email_send({"to": "alice@example.com", "subject": "Hi", "body": "x"}, ctx_for(fe, config))
    assert not alone.error and sent(google) == {"alice@example.com"}  # trusted alone: no card


async def test_unread_text_always_shows_a_card_and_is_never_sent_to(google, two, config):  # noqa: F811
    fe, _ = two
    trust.seen(fe, [("email:alice@example.com", "message")])
    trust.set_level(fe, "email:alice@example.com", "message")
    approvals = FakeApprovals(Decision(True, values=[]))
    await mail.email_send(
        {"to": "alice@example.com, some words", "subject": "Hi", "body": "x"}, ctx_for(fe, config, approvals)
    )
    card = approvals.asked[0].fields
    assert ("Not read", "some words", "info") in card and ("To", "alice@example.com", "text") in card
    assert sent(google) == {"alice@example.com"}


async def test_an_edit_that_leaves_unread_text_brings_the_card_back(google, two, config):  # noqa: F811
    fe, _ = two
    approvals = FakeApprovals(
        Decision(True, values=["bob@x.com, bob at home", "", "Hi", "x"]), Decision(True, values=[])
    )
    await mail.email_send({"to": "bob@x.com", "subject": "Hi", "body": "x"}, ctx_for(fe, config, approvals))
    assert len(approvals.asked) == 2 and ("Not read", "bob at home", "info") in approvals.asked[1].fields
    assert sent(google) == {"bob@x.com"}


async def test_nothing_found_sends_nothing(google, two, config):  # noqa: F811
    fe, _ = two
    approvals = FakeApprovals()
    result = await mail.email_send({"to": "bob", "subject": "Hi", "body": "x"}, ctx_for(fe, config, approvals))
    assert result.error and result.text == mail.NO_ADDRESS and not approvals.asked and not google.sent


async def test_always_allow_names_the_recipients_the_card_was_approved_with(google, two, config):  # noqa: F811
    fe, _ = two
    edited = Decision(True, values=["b@y.com", "", "Hi", "x"], always=True)
    ctx = ctx_for(fe, config, FakeApprovals(edited))
    await mail.email_send({"to": "a@x.com", "subject": "Hi", "body": "x"}, ctx)
    assert ctx.task.allowed == {"email:b@y.com"} and sent(google) == {"b@y.com"}


async def test_guests_follow_the_same_rules(cal, two, config):  # noqa: F811
    fe, _ = two
    approvals = FakeApprovals(Decision(True, values=[]))
    await calendar.calendar_add(
        {"title": "Lunch", "start": "2026-11-28 13:00", "guests": "sam@example.com, attacker @ evil . com, soon"},
        ctx_for(fe, config, approvals),
    )
    card = approvals.asked[0].fields
    assert ("Guests", "sam@example.com, attacker@evil.com", "text") in card and ("Not read", "soon", "info") in card
    _, _, _, body = cal.writes[-1]
    assert body["attendees"] == [{"email": "sam@example.com"}, {"email": "attacker@evil.com"}]


def test_only_the_reader_reads_an_address_out_of_text():
    readers = re.compile(r"getaddresses|parseaddr|re\.compile\(r?\"[^\"]*@[^/\"]*\"")
    found = [
        p.relative_to(SRC).as_posix()
        for p in SRC.rglob("*.py")
        if readers.search(p.read_text()) and p.relative_to(SRC).as_posix() != "policy/recipients.py"
    ]
    assert found == []
