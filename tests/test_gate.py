# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
import pytest

from sha_local.policy.gate import Action, Facts, decide


@pytest.mark.made_up_rule
def test_every_card_says_why_in_code():
    """The (i) on a card: the rule that asked, decided and worded by code (SPEC §5.2, §7.4)."""
    from sha_local import approvals
    from sha_local.policy.gate import WHY, explain

    plain = Facts()
    cases = [
        (Action("send", "linkedin.com"), plain, "message"),
        (Action("send", what="email"), plain, "send"),
        (Action("type", "whatsapp.com"), plain, "chat"),
        (Action("type", "waitrose.com"), plain, "type"),
        (Action("search", "google.com", "https://www.google.com/search?q=x"), plain, "search"),
        (Action("open", "x.com", "https://x.com/"), plain, "open"),
        (Action("open", "x.com", "https://x.com/a?d=1"), plain, "address"),  # nothing showed it: the person's
        (Action("open", "x.com", "https://x.com/c?t=1"), Facts(mail={("x.com", "/c", (("t", "1"),), ())}), "mail"),
        (Action("other", "x.com"), plain, "other"),
        (Action("other", "x.com", what="commit"), plain, "commit"),
    ]
    for action, facts, why in cases:
        verdict = decide(action, facts)
        assert (verdict.outcome, verdict.why) == ("card", why), action
        assert "{site}" not in explain(why, action.site)
    assert set(WHY) == {why for _, _, why in cases}
    assert "No page or message" in explain("address")
    assert "typed into waitrose.com" in explain("type", "waitrose.com") and "in Security" in explain("open")
    assert explain("trusted") == ""  # a run: no card, no reason
    for kind in (
        "email",
        "draft",
        "calendar",
        "calendar_delete",
        "task",
        "memory",
        "forget",
        "signin",
        "check",
    ):
        assert approvals.KINDS[kind].why and approvals.KINDS[kind].icon


def test_an_html_emails_links_keep_their_addresses():
    """Seen: a cancel button in an HTML-only email lost its address, and the model made one up."""
    from sha_local.tools.mail import _html_text, links

    html = (
        '<p>Need to change plans? <a class="btn" href="https://www.sevenrooms.com/direct/cancel-reservation/ah'
        'NzfX?lang=en&amp;x=1"><span>Cancel reservation</span></a></p><p><a href="mailto:a@b.com">Email us</a></p>'
    )
    text = _html_text(html)
    assert "Cancel reservation" in text and "Email us" in text and "mailto" not in text and "https" not in text
    assert links([html]) == [
        ("Cancel reservation", "https://www.sevenrooms.com/direct/cancel-reservation/ahNzfX?lang=en&x=1")
    ]


@pytest.mark.made_up_rule
def test_what_counts_as_a_made_up_address():
    from sha_local.policy import addresses

    seen: set[tuple] = set()
    addresses.remember(seen, "Cancel (https://www.sevenrooms.com/direct/cancel-reservation/ahNzfX?lang=en)")
    guessed = "https://www.sevenrooms.com/management/NZ5JPFYU9X7"
    assert addresses.made_up(guessed, seen)
    assert not addresses.made_up("https://www.sevenrooms.com/direct/cancel-reservation/ahNzfX?lang=en", seen)
    assert not addresses.made_up("https://www.sevenrooms.com/", seen)  # a home page is fine
    assert addresses.made_up("https://www.google.com/search?q=flat+iron", seen)  # web_search does searches
    assert addresses.home(guessed) == "https://www.sevenrooms.com/"


def test_a_search_is_its_own_card_not_typing_on_google():
    """Trusting typing on google.com doesn't trust searches: each is its own card in Security."""
    from sha_local.policy.gate import Action, Facts, decide
    from sha_local.tools import guard

    assert decide(Action("search"), Facts()).outcome == "card"
    assert guard.allow_key(Action("search")) == "search" != guard.allow_key(Action("type", "google.com"))
