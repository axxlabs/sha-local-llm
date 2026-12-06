# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""A topic's title, memory and whether it waits for the person (SPEC §4.1, §7.4): asked at the end of each
request; which topic a message goes to is the person's choice, never the model's."""

from __future__ import annotations

from sha_local import messages, titles, topics

from .conftest import person, settle


def test_a_clean_title():
    assert titles.clean('"Waitrose order and Evri return."') == "Waitrose order and Evri return"
    assert titles.clean("Title: Lisbon trip\nmore") == "Lisbon trip"
    assert titles.clean("This is far too long to be a title for anything at all really") == ""
    assert titles.clean("[sha app]") == "" and titles.clean("") == ""


def test_the_reply_gives_title_waiting_and_memory():
    T = titles.Topic
    assert titles.parse("TITLE: Evri parcel tracking\nMEMORY: none") == T("Evri parcel tracking", "", False)
    assert titles.parse("**TITLE** - Flat Iron booking.").title == "Flat Iron booking"
    assert titles.parse("Lisbon trip").title == "Lisbon trip"
    assert titles.parse("TITLE: Evri parcel\nWAITING: no\nMEMORY:\n- Tracking H01\n- Collect 26/11/2026") == T(
        "Evri parcel", "- Tracking H01\n- Collect 26/11/2026", False
    )
    assert titles.parse("TITLE: Trip\n**WAITING:** Yes\n**MEMORY:** none") == T("Trip", "", True)
    # Not an answer to the question (seen 2026-12-04: a tool call written as text): no title, and no memory
    # line, so the memory the topic had stays (None), never emptied
    assert titles.parse('<tool>\n{"name": "browser_snapshot"}') == T("", None, False)
    assert titles.parse("Lisbon trip").memory is None


def test_the_question_quotes_the_message_and_never_asks_about_new_subjects():
    asked = titles.ask("ok, let's change topics.")
    assert "“ok, let's change topics.”" in asked and "TITLE:" in asked and "NEW" not in asked


async def test_a_question_waits_for_the_person_and_the_title_is_asked_at_the_end_of_the_cached_prompt(
    agent, llm, chat, accounts
):
    fe = person(accounts)
    llm.topic_reply = "TITLE: Flat Iron booking\nWAITING: yes\nMEMORY: none"
    llm.answer("There are two tables free tonight. Which one would you like?")
    await agent.inbound(fe, "book Flat Iron Friday")
    await settle(agent)
    n = chat.sent[-1].topic
    entry = topics.get(fe, n)
    assert entry["title"] == "Flat Iron booking" and entry["state"] == "waiting"
    assert entry["question"] == "There are two tables free tonight. Which one would you like?"
    asked = llm.titles[0]
    assert asked[: len(llm.requests[-1]["messages"])] == llm.requests[-1]["messages"]  # same prefix: cached
    assert asked[-2] == {"role": "assistant", "content": "There are two tables free tonight. Which one would you like?"}
    assert "Reply with one line only" not in str(fe.load_context())  # never part of the conversation
    # The person answers in the topic: it no longer waits on them.
    llm.topic_reply = "TITLE: Flat Iron booking\nWAITING: no\nMEMORY: none"
    llm.answer("Booked the window table.")
    await agent.inbound(fe, "the window one", topic=n)
    await settle(agent)
    assert topics.get(fe, n)["state"] == "" and "question" not in topics.get(fe, n)
    assert chat.sent[-1].topic == n


async def test_a_task_that_stopped_stays_open_and_isnt_titled(agent, llm, chat, accounts, monkeypatch):
    fe = person(accounts)

    async def broken(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(agent, "solve", broken)
    await agent.inbound(fe, "do the thing")
    await settle(agent)
    assert chat.sent[-1].text == messages.FAILED
    assert topics.get(fe, chat.sent[-1].topic)["title"] == ""


async def test_each_topic_sees_only_its_own_turns(agent, llm, chat, accounts):
    """A request sees its own topic only (SPEC §4.1.35-36): another topic's messages aren't in view."""
    fe = person(accounts)
    llm.answer("The parcel is at the depot.")
    await agent.inbound(fe, "where is my evri parcel")
    await settle(agent)
    parcel = chat.sent[-1].topic
    llm.answer("Sunny, 24°C.")
    await agent.inbound(fe, "weather in Lisbon?")
    await settle(agent)
    lisbon = chat.sent[-1].topic
    assert lisbon != parcel
    llm.answer("It should arrive tomorrow.")
    await agent.inbound(fe, "and when will it arrive?", topic=parcel)
    await settle(agent)
    seen = str(llm.requests[-1]["messages"])
    assert "evri parcel" in seen and "Lisbon" not in seen


async def test_a_reply_that_isnt_one_keeps_the_topics_title_and_memory_and_a_name_the_person_chose_stays(
    agent, llm, chat, accounts
):
    """Seen 2026-12-04: the model answered the title question with a tool call as text; the topic was titled
    "<tool>" and its memory emptied. And asked to rename the topic, it said it couldn't."""
    from sha_local import context

    fe = person(accounts)
    llm.topic_reply = "TITLE: Waitrose trolley\nWAITING: no\nMEMORY:\n- Trolley: rice, foil"
    llm.answer("Added.")
    await agent.inbound(fe, "add rice and foil to my waitrose trolley")
    await settle(agent)
    n = chat.sent[-1].topic
    llm.topic_reply = '<tool>\n{"name": "browser_snapshot"}'
    llm.answer("Done.")
    await agent.inbound(fe, "and milk", topic=n)
    await settle(agent)
    assert topics.get(fe, n)["title"] == "Waitrose trolley"
    assert context.topic_memory(fe, n) == "- Trolley: rice, foil"
    # The person asks for a name: the tool sets it, and the model's titles no longer replace it.
    llm.call("topic_rename", title="Waitrose")
    llm.answer("Renamed.")
    llm.topic_reply = "TITLE: Waitrose milk and rice\nWAITING: no\nMEMORY: none"
    await agent.inbound(fe, "rename this topic to Waitrose", topic=n)
    await settle(agent)
    assert topics.get(fe, n)["title"] == "Waitrose" and topics.get(fe, n)["named"] is True
