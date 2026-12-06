# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""The app's topic filter (SPEC §7.4 "Filter"): over the whole history, by topic, with counts."""

from __future__ import annotations

from sha_local import search, topics


def test_topics_match_by_content_and_title_with_counts(accounts):
    fe = accounts.create("Fe")
    a = topics.new(fe, title="Dinner with Natalia")
    b = topics.new(fe, title="Parcel")
    c = topics.new(fe, title="Café booking")
    for item in (
        {"t": "msg", "role": "me", "text": "Book the café on Friday", "topic": c},
        {"t": "msg", "role": "sha", "text": "Booked: Café Rouge, Friday 8pm", "topic": c},
        {"t": "act", "text": "Searched Google for cafe rouge", "topic": c},
        {"t": "msg", "role": "sha", "text": "Your parcel is out for delivery", "topic": b},
        {
            "t": "approval",
            "title": "Send this email?",
            "fields": [{"label": "To", "value": "natalia@x.com"}],
            "topic": a,
        },
        {
            "t": "approval",
            "title": "Sign in",
            "fields": [{"label": "Password", "value": "cafe1", "kind": "secret"}],
            "topic": b,
        },
    ):
        fe.transcript({"kind": "item", "item": {**item, "seq": fe.next_seq()}})
    assert search.matches(fe, "CAFE") == [{"topic": c, "count": 3}]  # accents and case don't matter
    assert search.matches(fe, "cafe friday") == []  # one phrase: both words apart don't match
    assert search.matches(fe, "  CAFÉ   on  ") == [{"topic": c, "count": 1}]  # ends trimmed, a run of spaces is one
    assert search.matches(fe, "cafe rouge") == [{"topic": c, "count": 2}]  # the phrase, in two items
    assert search.matches(fe, "natalia") == [{"topic": a, "count": 1}]  # a card's fields; its title matched too
    assert search.matches(fe, "dinner") == [{"topic": a, "count": 0}]  # the title alone: shown, no count
    assert search.matches(fe, "cafe1") == []  # never what was typed into a secret field
    assert search.matches(fe, "   ") == []


def test_a_phrase_matches_literally_as_the_app_does(accounts):
    fe = accounts.create("Fe")
    together = topics.new(fe, title="One")
    apart = topics.new(fe, title="Two")
    spaced = topics.new(fe, title="Three")
    for text, n in (
        ("Meet at São Paulo airport", together),
        ("Paulo said São is far, the airport too", apart),
        ("See São\n\t  PAULO soon", spaced),
    ):
        fe.transcript(
            {"kind": "item", "item": {"t": "msg", "role": "me", "text": text, "topic": n, "seq": fe.next_seq()}}
        )
    found = [{"topic": together, "count": 1}, {"topic": spaced, "count": 1}]
    assert search.matches(fe, "sao paulo") == found  # never the words apart; any run of spaces in the text
    assert search.matches(fe, "SÃO\u00a0 paulo") == found  # a run of any spaces in the query, as JavaScript's \s
    assert search.matches(fe, "paulo airport") == [{"topic": together, "count": 1}]
    assert search.matches(fe, "a.port") == []  # literal: no pattern characters


def test_phrase_and_fold_as_the_app():
    assert search.phrase_of("  Crème\t BRÛLÉE \u3000") == "creme brulee"
    assert search.phrase_of(" \ufeff ") == ""
    assert search.fold("Straße") == "straße"  # toLowerCase, not casefold
