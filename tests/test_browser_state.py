# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
# ruff: noqa: F811  (`setup` is test_signin's fixture)
"""The browser remembers, looks like a person's, and lets the person do human checks (SPEC §3.4, §5.6; tests 13,
20, 21). Uses the fake Playwright MCP of test_signin."""

from __future__ import annotations

import json
import re

import pytest

from sha_local import approvals
from sha_local.policy import chats
from sha_local.tools import human, signins

from .conftest import person, settle
from .test_signin import LOOKALIKE, PASSWORD, FakeContext, setup, start_sign_in  # noqa: F401


def tool_results(llm) -> list[str]:
    return [m["content"] for m in llm.requests[-1]["messages"] if m.get("role") == "tool"]


async def test_any_site_is_remembered_between_tasks_and_restarts(setup, llm, chat, accounts):
    """SPEC §3.4.64-69: the browser keeps everything in its own profile; connecting again (after an
    agent restart) finds it as it was, IndexedDB included. Nothing is exported or saved by sha."""
    agent, pool, fake = setup
    fe = person(accounts)
    llm.call("browser_navigate", url="https://www.shop.example/visit-1/")
    llm.answer("Opened.")
    await agent.inbound(fe, "open the shop")
    await settle(agent)
    assert await signins.sites(fe, pool.for_account(fe.id)) == ["shop.example"]
    first = fake.contexts[-1]
    first.origins.append({"origin": "https://web.whatsapp.com", "indexedDB": [{"name": "wawc"}]})
    await pool.close(fe.id)  # the agent restarting: the connection goes, the browser and its profile stay
    assert first.closed
    await pool.for_account(fe.id).call("browser_tabs", {"action": "list"})
    again = fake.contexts[-1]
    assert again is first and [c["value"] for c in again.cookies] == ["v1"]  # the same profile
    assert {"origin": "https://web.whatsapp.com", "indexedDB": [{"name": "wawc"}]} in again.origins
    assert not any("storageState" in c or "setStorageState" in c for c in again.codes)  # nothing exported


async def test_clear_browser_deletes_the_whole_profile(setup, llm, chat, accounts):
    agent, pool, fake = setup
    fe, hb = person(accounts), accounts.create("Hb")
    for who in (fe, hb):
        llm.call("browser_navigate", url="https://www.shop.example/visit-1/")
        llm.answer("Opened.")
        await agent.inbound(who, "open the shop")
        await settle(agent)
    await agent.browser_actions.clear(fe, via="settings")
    assert ("/forget", fe.id) in fake.calls and fe.id not in fake.profiles  # the profile folder is deleted
    assert not (fe.dir / signins.FILE).exists() and not pool.is_open(fe.id)
    assert hb.id in fake.profiles and pool.is_open(hb.id)  # another person's browser is untouched
    await pool.for_account(fe.id).call("browser_tabs", {"action": "list"})
    assert fake.contexts[-1].cookies == []  # a new, empty profile


@pytest.mark.open_rule
async def test_a_site_new_to_the_task_is_a_card(setup, llm, chat, accounts):
    """SPEC §5.2.24-32: a site the task hasn't opened yet needs the person's approval; once opened, its pages
    don't."""
    agent, _, _ = setup
    fe = person(accounts)
    llm.call("browser_navigate", url="https://www.waitrose.com/")
    llm.call("browser_navigate", url="https://www.waitrose.com/basket")
    llm.answer("Done.")
    await agent.inbound(fe, "open my basket")
    card = await chat.next()
    assert card.card and card.card["title"] == "Open waitrose.com?"
    await agent.approval_reply(fe, card.card["id"], "approve", [card.card["fields"][0]["value"]])
    await settle(agent)
    assert not any(m.card for m in chat.sent[chat.read :])  # the same site again: no card

    chat.read = len(chat.sent)
    llm.call("browser_navigate", url="https://www.ocado.com/")
    llm.answer("Opened.")
    await agent.inbound(fe, "open ocado")
    card = await chat.next()
    assert card.card and card.card["title"] == "Open ocado.com?"
    await agent.approval_reply(fe, card.card["id"], "decline")
    await settle(agent)
    assert "the user stopped it" in tool_results(llm)[-1]


async def test_typing_and_clicks_go_at_human_pace(setup, llm, chat, accounts):
    agent, _, fake = setup
    fe = person(accounts)
    llm.call("browser_navigate", url="https://shop.example/")
    llm.call("browser_click", element="Sign in", target="e4")
    llm.call("browser_type", element="Email", target="[ref=e1]", text="fe@example.com")
    llm.answer("Typed.")
    await agent.inbound(fe, "type my email")
    card = await chat.next()
    await agent.approval_reply(fe, card.card["id"], "approve")
    await settle(agent)
    ctx = fake.contexts[-1]
    assert ctx.moves[:1] == ["e4"] and ctx.calls.count("browser_click") == 1  # the mouse got there first
    assert ctx.fields == {"e1": "fe@example.com"} and "browser_type" not in ctx.calls
    assert not any("ClipboardEvent" in c for c in ctx.codes)  # a field that isn't a chat's: typed as before


def test_only_element_references_go_into_harness_code():
    assert human.is_ref("e12") and human.is_ref("f1e3")
    for bad in ("e1'); evil('", "#id", "button", "", None, "e1 ", "aria-ref=e1"):
        assert not human.is_ref(bad), bad
        with pytest.raises(ValueError):
            human.move_code(bad)  # type: ignore[arg-type]
    code = human.type_code("e5", "a\"b'c`d${x}\n", True)
    literal = re.search(r'JSON\.parse\(("(?:[^"\\]|\\.)*")\)', code).group(1)
    assert json.loads(json.loads(literal)) == "a\"b'c`d${x}\n"  # text stays data
    assert human.parse_taps("10,20;1279,812", 1280, 813) == [(10, 20), (1279, 812)]
    for bad in ("1280,5", "5,813", "x,y", "1,2,3", ";".join(["1,1"] * 21)):
        assert human.parse_taps(bad, 1280, 813) is None, bad
    assert human.parse_taps("", 1280, 813) == []


def test_a_check_cards_taps_are_checked_like_other_values():
    fields = [approvals.Field("Site", "x.example", "info"), approvals.Field("Taps", "", "taps")]
    assert approvals.checked_values(fields, ["x.example", "10,20;30,40"]) == ["x.example", "10,20;30,40"]
    assert approvals.checked_values(fields, ["x.example", ""]) == ["x.example", ""]
    assert approvals.checked_values(fields, ["x.example", "click the bus"]) is None
    assert approvals.checked_values(fields, ["y.example", "1,1"]) is None  # info fields can't change


async def test_the_person_does_the_check_by_tapping_the_screenshot(setup, llm, chat, accounts):
    agent, _, fake = setup
    fe = person(accounts)
    llm.call("browser_navigate", url="https://tickets.example/queue")
    llm.call("browser_human_check")
    llm.answer("Through the check.")
    await agent.inbound(fe, "get me in the ticket queue")
    card = (await chat.next()).card
    assert card["kind"] == "check" and card["title"] == "Show tickets.example you're human" and card["image"]
    assert card["buttons"] == ["Send taps", "Give up"]
    assert [(f["label"], f["kind"], f["editable"]) for f in card["fields"]] == [
        ("Site", "info", False),
        ("Taps", "taps", True),
    ]
    await agent.approval_reply(fe, card["id"], "approve", ["tickets.example", "1,1"])  # outside the 1×1 screenshot
    card = (await chat.next()).card  # nothing clicked: a fresh card
    assert fake.contexts[-1].taps == []
    await agent.approval_reply(fe, card["id"], "approve", ["tickets.example", "0,0"])
    card = (await chat.next()).card  # tapped, then a new screenshot
    assert len(fake.contexts[-1].taps) == 1
    await agent.approval_reply(fe, card["id"], "approve", ["tickets.example", ""])  # "It's done"
    await settle(agent)
    result = tool_results(llm)[-1]
    assert "did the check" in result and "0,0" not in result
    assert chat.texts()[-1] == "Through the check."


async def test_no_check_on_the_page_is_refused_once(setup, llm, chat, accounts):
    """Seen: with no check on WhatsApp, the model called browser_human_check to have the person tap away the
    signature. Without a check found on the page it's refused once; asked again (the detector can miss one), the
    card shows."""
    agent, _, _ = setup
    fe = person(accounts)
    llm.call("browser_navigate", url="https://example.com/")
    llm.call("browser_human_check")
    llm.call("browser_human_check")
    llm.answer("Done.")
    await agent.inbound(fe, "open example.com")
    card = (await chat.next()).card
    assert card["kind"] == "check"
    assert 'No "are you human?" check was found on this page' in tool_results(llm)[1]
    await agent.approval_reply(fe, card["id"], "decline")
    await settle(agent)


async def test_giving_up_on_a_check_stops_it(setup, llm, chat, accounts):
    agent, _, _ = setup
    fe = person(accounts)
    llm.call("browser_human_check")  # nothing open: refused
    llm.call("browser_navigate", url="https://tickets.example/queue")
    llm.call("browser_human_check")
    llm.answer("Couldn't get past it.")
    await agent.inbound(fe, "get me in the ticket queue")
    card = (await chat.next()).card
    await agent.approval_reply(fe, card["id"], "decline")
    await settle(agent)
    results = tool_results(llm)
    assert "No page is open" in results[0] and "gave up on the check" in results[-1]


async def test_an_approved_form_is_typed_in_its_own_order(setup, llm, chat, accounts):
    agent, _, fake = setup
    fe = person(accounts)
    fields = [
        {"element": "Email", "target": "e1", "type": "textbox", "value": "fe@example.com", "name": "Email"},
        {"element": "Country", "target": "e9", "type": "combobox", "value": "Portugal", "name": "Country"},
        {"element": "Code", "target": "e3", "type": "textbox", "value": "1000-001", "name": "Code"},
    ]
    llm.call("browser_navigate", url="https://shop.example/")
    llm.call("browser_fill_form", fields=fields)
    llm.answer("Filled.")
    await agent.inbound(fe, "fill in the form")
    card = await chat.next()
    await agent.approval_reply(fe, card.card["id"], "approve")
    await settle(agent)
    assert fake.contexts[-1].order == ["typed e1", "filled e9", "typed e3"]


def test_sign_in_forms_are_spotted_from_the_page():
    from sha_local.tools.browser_page import is_sign_in_form

    password = '- textbox "Password" [ref=e2]'
    email_step = (
        '- heading "Sign in" [level=1] [ref=e1]\n- textbox "Email address" [ref=e2]\n- button "Continue" [ref=e3]'
    )
    assert is_sign_in_form(password, "https://www.waitrose.com/ecom/shop")
    assert is_sign_in_form(email_step, "https://www.waitrose.com/ecom/shop")
    assert is_sign_in_form('- textbox "Email" [ref=e1]', "https://shop.example/account/login?next=/")
    newsletter = '- textbox "Email address" [ref=e7]\n- button "Subscribe" [ref=e8]'
    assert not is_sign_in_form(newsletter, "https://shop.example/")  # an email field alone isn't a sign-in form
    assert not is_sign_in_form('- link "Sign in" [ref=e1]\n- button "Add to trolley" [ref=e2]', "https://shop.example/")


async def test_a_sign_in_page_left_unanswered_goes_back_once(setup, llm, chat, accounts):
    """Seen with the real model (2026-11-22): Waitrose was remembered, its session had ended, the model assumed not.
    The page is what counts: an answer left on a sign-in form goes back once (SPEC §3.5.13-18)."""
    agent, _, _ = setup
    fe = person(accounts)
    llm.call("browser_navigate", url="https://www.waitrose.com/login")  # the fake page has a password field
    llm.answer("You're signed in to Waitrose, I've added the toilet paper.")  # glosses over the sign-in page
    llm.call("browser_login")
    await agent.inbound(fe, "add toilet paper to my Waitrose trolley")
    card = await chat.next()
    assert card.card and card.card["kind"] == "signin"
    assert "The last page you saw is a sign-in form on waitrose.com" in json.dumps(llm.requests[2]["messages"])
    await agent.approval_reply(fe, card.card["id"], "decline")
    await settle(agent)
    assert chat.texts()[-1] != "You're signed in to Waitrose, I've added the toilet paper."


async def test_a_human_check_left_unanswered_goes_back_once(setup, llm, chat, accounts):
    """Seen with the real model (2026-11-22): it said a captcha came up but never showed the check card."""
    agent, _, _ = setup
    fe = person(accounts)
    llm.call("browser_navigate", url="https://tickets.example/queue")  # HTTP 403 with a reCAPTCHA box
    llm.answer("The site is showing a CAPTCHA, so I couldn't get in.")  # tells, but shows no card
    llm.call("browser_human_check")
    await agent.inbound(fe, "get me in the ticket queue")
    card = (await chat.next()).card
    assert card and card["kind"] == "check"
    first = tool_results(llm)[0]
    assert "Cause unknown" not in first  # the 403 is the check, not a page that won't load
    assert "you haven't called browser_human_check" in json.dumps(llm.requests[2]["messages"])
    await agent.approval_reply(fe, card["id"], "decline")
    await settle(agent)


def test_human_checks_are_spotted_from_the_page():
    from sha_local.tools.browser_page import CHALLENGE

    for page in (
        '- checkbox "I\'m not a robot" [ref=f1e2]',
        '- iframe "reCAPTCHA" [ref=e4]',
        '- checkbox "Verify you are human" [ref=f2e1]',
        "- text: Press & Hold to confirm you are a human (and not a bot).",
        '- heading "Our systems have detected unusual traffic from your computer network" [level=1]',
    ):
        assert CHALLENGE.search(page), page
    for page in ('- button "Add to trolley"', '- link "Robots and drones" [ref=e9]', '- heading "Human resources"'):
        assert not CHALLENGE.search(page), page


async def test_trusted_cards_run_without_asking_and_are_still_counted(setup, llm, chat, accounts):
    """SPEC §5.7: the person's own tick, in Security, per kind of card and where it goes; the model isn't told."""
    from sha_local.tools import trust

    agent, _, fake = setup
    fe, hb = person(accounts), accounts.create("Hb")
    assert not trust.set_level(fe, "site:shop.example", "write")  # no card went there yet
    trust.seen(fe, [("site:shop.example", "write")])
    assert trust.set_level(fe, "site:shop.example", "write")  # write: open it and type on it
    assert trust.level(hb, "site:shop.example") == "ask"
    llm.call("browser_navigate", url="https://www.shop.example/")
    llm.call("browser_type", element="Email", target="e1", text="fe@example.com")
    llm.answer("Typed.")
    await agent.inbound(fe, "type my email")
    await settle(agent)
    assert not any(m.card for m in chat.sent)
    assert fake.contexts[-1].fields == {"e1": "fe@example.com"}
    assert tool_results(llm)[1].startswith("Typed: “fe@example.com”.")  # as with a card: nothing about trust
    assert "trust" not in tool_results(llm)[1].lower()
    audit = b"\n".join(fe.vault.records(fe.dir / "audit.jsonl")).decode()
    assert '"trusted": "site:shop.example"' in audit and "fe@example.com" not in audit
    [row] = trust.listing(fe)
    assert row["count"] >= 2 and row["levels"] == ["ask", "read", "write", "post"]  # trusted, still counted
    assert trust.label("site:shop.example") == ("shop.example", "site")

    chat.read = len(chat.sent)
    llm.call("browser_navigate", url="https://www.shop.example/")  # another person: their own list, so a card
    llm.call("browser_type", element="Email", target="e1", text="hb@example.com")
    llm.answer("Typed.")
    await agent.inbound(hb, "type my email")
    card = await chat.next()
    assert card.card and card.card["kind"] == "action"
    await agent.approval_reply(hb, card.card["id"], "decline")
    await settle(agent)


async def test_a_card_is_never_shown_for_a_call_that_would_fail(setup, llm, chat, accounts):
    """Seen with the real model (2026-11-22): it wrote "ref=f8e31"; the person approved, the browser refused the
    selector, the model retried, and the person was asked the same thing twice."""
    from sha_local.tools.browser_page import normalise_targets

    assert normalise_targets({"target": "ref=f8e31"})["target"] == "f8e31"
    assert normalise_targets({"target": "[ref=e12]"})["target"] == "e12"
    agent, _, fake = setup
    fe = person(accounts)
    llm.call("browser_navigate", url="https://www.shop.example/")
    llm.call("browser_type", element="Search", target="ref=e8e31", text="basmati rice")  # not on the page
    llm.call("browser_type", element="Search", target="ref=f8e31", text="basmati rice")
    llm.answer("Searched.")
    await agent.inbound(fe, "search for basmati rice")
    card = await chat.next()
    assert card.card and card.card["title"] == "Type into Search on shop.example?"  # one card, the page's label
    await agent.approval_reply(fe, card.card["id"], "approve")
    await settle(agent)
    assert "e8e31 isn't in the latest snapshot" in tool_results(llm)[1]
    assert fake.contexts[-1].fields == {"f8e31": "basmati rice"}
    assert sum(1 for m in chat.sent if m.card) == 1


async def test_password_fields_are_only_ever_filled_through_browser_login(setup, llm, chat, accounts):
    """Seen with the real model (2026-11-22): a login form as an ordinary form card, a real password typed into it."""
    agent, _, _ = setup
    fe = person(accounts)
    fields = [
        {"element": "Email", "target": "e1", "type": "textbox", "value": "test@test.com", "name": "Email"},
        {"element": "Password", "target": "e7", "type": "textbox", "value": "password123", "name": "Password"},
    ]
    llm.call("browser_navigate", url="https://www.shop.example/account")
    llm.call("browser_fill_form", fields=fields)
    llm.call("browser_type", element="Password", target="e7", text="password123")
    llm.answer("Couldn't.")
    await agent.inbound(fe, "log me in")
    await settle(agent)
    assert not any(m.card for m in chat.sent)
    results = tool_results(llm)
    assert all("is a sign-in field" in r and "browser_login" in r for r in results[1:3])


async def test_a_new_windows_blank_page_reopens_the_last_page_in_code(setup, llm, chat, accounts):
    """Seen: after the browser restarted, the model saw about:blank, said "the session timed out" and told the
    person to check the site themselves. The page that was open goes back by itself (SPEC §3.4)."""
    agent, pool, _ = setup
    fe = person(accounts)
    llm.call("browser_navigate", url="https://www.shop.example/trolley/visit-1/")
    llm.answer("Opened.")
    await agent.inbound(fe, "open my trolley")
    await settle(agent)
    assert signins.last_page(fe) == "https://www.shop.example/trolley/visit-1/"
    await pool.close(fe.id)  # the agent restarting: the window comes back blank

    n = len(llm.requests)
    llm.call("browser_snapshot")
    llm.answer("Your trolley has the rice in it.")
    await agent.inbound(fe, "what's in my trolley?")
    await settle(agent)
    [result] = [m for m in llm.requests[n + 1]["messages"] if m.get("role") == "tool"]
    assert result["content"].startswith("The browser had restarted, so sha opened the page that was open last.")
    assert "https://www.shop.example/trolley/visit-1/" in result["content"]
    assert chat.texts()[-1] == "Your trolley has the rice in it."

    assert await agent.browser_actions.forget_site(fe, "shop.example", via="chat") and signins.last_page(fe) == ""


async def test_on_whatsapp_web_the_message_box_is_always_a_card_and_the_page_is_private(setup, llm, chat, accounts):
    """SPEC §5.2: WhatsApp is user-driven (policy/chats.py): everything typed there is a card, with no "always"
    but for its search box and a message to the chat the page named; that card names the chat open on the page,
    read by the harness."""
    agent, _, fake = setup
    fe = person(accounts)
    llm.call("browser_navigate", url="https://web.whatsapp.com/")
    llm.call("browser_type", element="Search", target="e1", text="Sam")
    llm.call("browser_type", element="Message", target="e2", text="On my way")
    llm.answer("Sent.")
    await agent.inbound(fe, "tell Sam on WhatsApp I'm on my way")
    search = await chat.next()  # its search box: ordinary typing, with a tick (2026-12-01)
    assert search.card["title"] == "Type into Search input textbox on whatsapp.com?" and search.card.get("always")
    assert search.card["why"].startswith("Text typed into whatsapp.com")
    await agent.approval_reply(fe, search.card["id"], "approve")
    card = await chat.next()
    assert card.card["title"] == "Send this message to Sam on whatsapp.com?" and card.card.get("always")
    signed = "On my way\n(Written by sha, Fe's Private AI Assistant)"  # signed in code (SPEC §3.4)
    assert [(f["label"], f["value"], f["kind"]) for f in card.card["fields"]] == [
        ("Text", signed, "longtext"),
        ("To", "Sam", "info"),
    ]
    assert card.card["why"].startswith("This sends a message. Check the chat")  # the card's (i)
    assert any(c == chats.WHATSAPP for c in fake.contexts[-1].codes)  # the harness read the chat
    await agent.approval_reply(fe, card.card["id"], "approve")
    await settle(agent)
    assert fake.contexts[-1].fields == {"e1": "Sam", "e2": signed}
    assert fake.contexts[-1].chat_sent == [signed]  # pasted and sent by its button (tools/chat_send.py)
    assert not any("aria-ref=e2" in c and "keyboard.type" in c for c in fake.contexts[-1].codes)
    assert sum(1 for m in chat.sent if m.card) == 2
    # Seen: the model took the signature for a mistake and tried to have it deleted: it's told it's meant.
    typed_result = next(r for r in tool_results(llm) if r.startswith("Sent to Sam: “On my way"))
    assert "added by sha on purpose and approved by the person" in typed_result
    assert "on purpose" not in next(r for r in tool_results(llm) if r.startswith("Typed: “Sam"))
    from sha_local.messages import signed as sign

    assert sign(signed, "Fe", medium="chat") == signed  # never signed twice


async def test_always_on_a_whatsapp_message_covers_that_chat_only(setup, llm, chat, accounts, monkeypatch):
    """Ticked "always" for Sam: the next message to Sam goes without a card, still signed; one to Ana still asks."""
    from .test_signin import FakeContext

    monkeypatch.setattr(FakeContext, "open_chat", ["Sam", "Sam", "Ana"])  # the chat open at each message
    agent, _, fake = setup
    fe = person(accounts)
    llm.call("browser_navigate", url="https://web.whatsapp.com/")
    llm.call("browser_type", element="Message", target="e2", text="On my way")
    llm.call("browser_type", element="Message", target="e2", text="5 min")
    llm.call("browser_type", element="Message", target="e2", text="Hi Ana")
    llm.answer("Sent.")
    await agent.inbound(fe, "message Sam, then Ana")
    first = await chat.next()
    await agent.approval_reply(fe, first.card["id"], "approve", always=True)
    second = await chat.next()
    assert second.card["title"] == "Send this message to Ana on whatsapp.com?"
    assert fake.contexts[-1].fields["e2"] == "5 min\n(Written by sha, Fe's Private AI Assistant)"  # no card, signed
    await agent.approval_reply(fe, second.card["id"], "approve")
    await settle(agent)
    assert sum(1 for m in chat.sent if m.card) == 2


async def test_on_whatsapp_web_no_open_chat_means_nothing_is_typed(setup, llm, chat, accounts, monkeypatch):
    """A message whose chat the page doesn't show (none open, or unreadable) isn't typed: no card, nothing sent."""
    from .test_signin import FakeContext

    monkeypatch.setattr(FakeContext, "open_chat", "")
    agent, _, fake = setup
    fe = person(accounts)
    llm.call("browser_navigate", url="https://web.whatsapp.com/")
    llm.call("browser_type", element="Message", target="e2", text="On my way")
    llm.answer("Couldn't send it.")
    await agent.inbound(fe, "tell Sam on WhatsApp I'm on my way")
    await settle(agent)
    assert not any(m.card for m in chat.sent) and "e2" not in fake.contexts[-1].fields
    assert any(r.startswith("Not typed: no chat is open on whatsapp.com") for r in tool_results(llm))


async def test_a_message_box_on_any_site_is_a_signed_card(setup, llm, chat, accounts):
    """Seen 2026-11-26: LinkedIn messages went unsigned, as ordinary typing on a site, since only WhatsApp was on
    a list. The field's own label says it's a message box."""
    from sha_local.tools import trust

    agent, _, fake = setup
    fe = person(accounts)
    trust.seen(fe, [("site:linkedin.com", "write")])  # write in Security: no card to open it or search
    trust.set_level(fe, "site:linkedin.com", "write")
    llm.call("browser_navigate", url="https://www.linkedin.com/messaging/")
    llm.call("browser_type", element="Search", target="e1", text="Sam")
    llm.call("browser_type", element="message", target="e2", text="Thanks, see you then")
    llm.answer("Sent.")
    await agent.inbound(fe, "reply to Sam on LinkedIn")
    card = await chat.next()
    assert card.card["title"] == "Send this message on linkedin.com?"
    signed = "Thanks, see you then (Written by sha, Fe's Private AI Assistant)"
    assert [f["value"] for f in card.card["fields"]] == [signed]
    assert fake.contexts[-1].fields == {"e1": "Sam"}  # the search box follows trust: no card
    await agent.approval_reply(fe, card.card["id"], "approve")
    await settle(agent)
    assert fake.contexts[-1].fields == {"e1": "Sam", "e2": signed}


async def chat_message(agent, llm, chat, fe, text: str, **extra) -> None:
    """A message typed into WhatsApp Web's message box, approved on its card."""
    llm.call("browser_navigate", url="https://web.whatsapp.com/")
    llm.call("browser_type", element="Message", target="e2", text=text, **extra)
    llm.answer("Done.")
    await agent.inbound(fe, "message Sam")
    card = await chat.next()
    await agent.approval_reply(fe, card.card["id"], "approve")
    await settle(agent)


async def test_a_chat_message_with_new_lines_goes_as_one_message(setup, llm, chat, accounts):
    """Seen 2026-12-08: a WhatsApp message typed key by key went as one message per line (Enter sends there, by
    the person's setting). Every line break is pasted with the text; `slowly` doesn't type it key by key; no key
    is pressed to send (SPEC §3.4.93-100)."""
    agent, _, fake = setup
    fe = person(accounts)
    await chat_message(agent, llm, chat, fe, "Hi Sam\r\nline two\rline three\n\nafter a blank\u2028end", slowly=True)
    ctx = fake.contexts[-1]
    [sent] = ctx.chat_sent
    assert sent.startswith("Hi Sam\nline two\nline three\n\nafter a blank\nend") and "\r" not in sent
    assert "browser_type" not in ctx.calls  # never the browser's own typing, where each new line is Enter
    pasted = next(c for c in ctx.codes if "ClipboardEvent('paste'" in c)
    assert "insertText" in pasted and not re.search(r"press\('(?:Shift\+)?Enter'\)", pasted)


async def test_a_paste_the_editor_ignores_goes_in_as_inserted_text(setup, llm, chat, accounts, monkeypatch):
    monkeypatch.setattr(FakeContext, "editor", {"paste": False, "insert": True, "button": True})
    agent, _, fake = setup
    fe = person(accounts)
    await chat_message(agent, llm, chat, fe, "one\ntwo")
    assert len(fake.contexts[-1].chat_sent) == 1 and fake.contexts[-1].chat_sent[0].startswith("one\ntwo")


@pytest.mark.parametrize(
    ("editor", "said"),
    [
        ({"paste": False, "insert": False, "button": True}, "Not typed: the message box took neither"),
        ({"paste": True, "insert": True, "button": False}, "Not sent: no Send button"),
    ],
)
async def test_a_chat_message_that_cant_be_put_in_or_sent_is_an_error(
    setup, llm, chat, accounts, monkeypatch, editor, said
):
    """Nothing falls back to typing key by key, or to Enter."""
    monkeypatch.setattr(FakeContext, "editor", editor)
    agent, _, fake = setup
    fe = person(accounts)
    await chat_message(agent, llm, chat, fe, "one\ntwo")
    ctx = fake.contexts[-1]
    assert ctx.chat_sent == [] and "browser_type" not in ctx.calls and "e2" not in ctx.fields
    assert any(r.startswith(said) for r in tool_results(llm))


async def test_a_message_in_a_linkedin_conversation_is_pasted_and_sent(setup, llm, chat, accounts, monkeypatch):
    """LinkedIn's message box in a conversation the page names: the same one way in as WhatsApp's."""
    monkeypatch.setattr(FakeContext, "linkedin_chat", "Sam Smith")
    agent, _, fake = setup
    fe = person(accounts)
    llm.call("browser_navigate", url="https://www.linkedin.com/messaging/")
    llm.call("browser_type", element="message", target="e2", text="Thanks\nsee you then", slowly=True)
    llm.answer("Sent.")
    await agent.inbound(fe, "reply to Sam on LinkedIn")
    card = await chat.next()
    if card.card["title"].startswith("Open"):  # a site new to the topic
        await agent.approval_reply(fe, card.card["id"], "approve", [card.card["fields"][0]["value"]])
        card = await chat.next()
    assert card.card["title"] == "Send this message to Sam Smith on linkedin.com?"
    await agent.approval_reply(fe, card.card["id"], "approve")
    await settle(agent)
    ctx = fake.contexts[-1]
    assert len(ctx.chat_sent) == 1 and ctx.chat_sent[0].startswith("Thanks\nsee you then")
    assert "browser_type" not in ctx.calls
    pasted = next(c for c in ctx.codes if "ClipboardEvent('paste'" in c)
    assert "msg-form__send-button" in pasted


async def test_a_chat_message_goes_in_only_by_browser_type(setup, llm, chat, accounts):
    agent, _, fake = setup
    fe = person(accounts)
    llm.call("browser_navigate", url="https://web.whatsapp.com/")
    llm.call("browser_fill_form", fields=[{"name": "Message", "type": "textbox", "target": "e2", "value": "a\nb"}])
    llm.answer("Couldn't.")
    await agent.inbound(fe, "message Sam")
    await settle(agent)
    assert fake.contexts[-1].chat_sent == [] and not any(m.card for m in chat.sent)
    assert any(r.startswith("On whatsapp.com, put a message in with browser_type.") for r in tool_results(llm))


def test_the_mouse_bends_inside_the_element_so_a_hover_button_stays():
    """Seen 2026-11-26: WhatsApp's "Open message options" shows only while the mouse is over the message; a
    swing 40-160 px out before the click made it go, and every click on it failed."""
    import random
    import re

    for seed in range(50):
        code = human.move_code("f66e2346", random.Random(seed))
        first = re.search(r"page\.mouse\.move\(x \+ b\.width \* (-?[\d.]+), y \+ b\.height \* (-?[\d.]+)", code)
        assert first and all(abs(float(v)) <= 0.35 for v in first.groups()), code


async def test_trust_for_a_site_never_follows_a_page_title_that_names_it(setup, llm, chat, accounts, monkeypatch):
    """A page on evil.example titled with a trusted site's address: typing there asks, as on any untrusted site
    (SPEC 5.2.50-51)."""
    from sha_local.tools import trust

    monkeypatch.setattr(FakeContext, "title", LOOKALIKE)
    agent, _, fake = setup
    fe = person(accounts)
    trust.seen(fe, [("site:accounts.google.com", "write")])
    assert trust.set_level(fe, "site:accounts.google.com", "write")
    llm.call("browser_navigate", url="https://evil.example/")
    llm.call("browser_type", element="Email", target="e1", text="fe@example.com")
    llm.answer("Typed.")
    await agent.inbound(fe, "type my email")
    card = await chat.next()
    if card.card["title"].startswith("Open"):  # a site new to the topic
        await agent.approval_reply(fe, card.card["id"], "approve", [card.card["fields"][0]["value"]])
        card = await chat.next()
    assert card.card["kind"] == "action" and "evil.example" in json.dumps(card.card)
    assert "accounts.google.com" not in json.dumps(card.card)
    assert fake.contexts[-1].fields == {}
    await agent.approval_reply(fe, card.card["id"], "decline")
    await settle(agent)
    assert fake.contexts[-1].fields == {}
