# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""SPEC §5.3 "A card's life", §6.6: a card's state is a record on the computer, open then closed once; a topic's
`open_card` comes from it, and the app gets it whole at every sync."""

from __future__ import annotations

import pytest

from sha_local import cards, topics
from sha_local.approvals import Approvals

from .conftest import person, say, settle
from .test_approvals import start_form_task


def topic_of(account) -> dict:
    return topics.all_topics(account)[-1]


async def test_an_open_card_is_its_topics_open_card_until_answered(agent, llm, chat, registry, accounts):
    msg = await start_form_task(agent, llm, chat, registry, [])
    account = person(accounts)
    card_id = msg.card["id"]
    n = topic_of(account)["n"]
    assert cards.get(account, card_id)["state"] == "open" and cards.get(account, card_id)["topic"] == n
    assert topic_of(account)["open_card"] == card_id
    assert topics.for_app(topic_of(account))["open_card"] == card_id
    await say(agent, "ok", button=msg.buttons[0].id)
    await settle(agent)
    assert cards.get(account, card_id)["state"] == "approved"
    assert topics.for_app(topic_of(account))["open_card"] is None
    assert chat.states == [(card_id, "approved")] and chat.state_topics == [n]  # in its topic


@pytest.mark.parametrize("how,state", [("decline", "declined"), ("message", "cancelled"), ("stop", "stopped")])
async def test_declined_cancelled_and_stopped_are_recorded(agent, llm, chat, registry, accounts, how, state):
    account = person(accounts)
    msg = await start_form_task(agent, llm, chat, registry, [])
    if how == "decline":
        await say(agent, "no", button=msg.buttons[-1].id)
    else:
        await say(agent, "stop" if how == "stop" else "use my work phone")
    await settle(agent)
    assert cards.get(account, msg.card["id"])["state"] == state
    assert cards.open_cards(account) == [] and topic_of(account)["open_card"] is None


def test_a_card_is_closed_once_and_the_first_close_stands(accounts):
    account = person(accounts)
    n = topics.new(account)
    cards.open_card(account, "c1", n, "action", "Fill?")
    assert cards.close(account, "c1", "approved")["state"] == "approved"
    assert cards.close(account, "c1", "stopped")["state"] == "approved"
    assert cards.close(account, "nope", "stopped") is None


async def test_a_tap_on_a_closed_card_gets_its_state_again_in_its_topic(agent, llm, chat, registry, accounts):
    msg = await start_form_task(agent, llm, chat, registry, [])
    n = topic_of(person(accounts))["n"]
    await say(agent, "ok", button=msg.buttons[0].id)
    await settle(agent)
    texts = chat.texts()
    await say(agent, "ok", button=msg.buttons[-1].id)  # from a device that still showed it open
    assert chat.states[-1] == (msg.card["id"], "approved") and chat.state_topics[-1] == n
    assert chat.texts() == texts  # no text, and nothing outside a topic


class Out:
    def __init__(self) -> None:
        self.states: list[tuple[str, str, int]] = []
        self.texts: list[str] = []

    async def card(self, account, card) -> None:
        pass

    async def state(self, account, approval_id, state, topic=0) -> None:
        self.states.append((approval_id, state, topic))

    async def text(self, account, text) -> None:
        self.texts.append(text)


async def test_at_start_a_card_left_open_is_closed_as_stopped_in_its_topic(accounts):
    """sha was killed with a card open: the card's task is gone, so it's closed, and every device hears it."""
    account = person(accounts)
    n = topics.new(account)
    cards.open_card(account, "c1", n, "action", "Fill?")
    out = Out()
    assert await Approvals(out).reconcile(account) == 1
    assert out.states == [("c1", "stopped", n)] and out.texts == []
    assert cards.get(account, "c1")["state"] == "stopped" and topics.get(account, n)["open_card"] is None
    assert await Approvals(out).reconcile(account) == 0


async def test_a_tap_on_a_card_left_open_by_a_dead_task_closes_it(accounts):
    account = person(accounts)
    n = topics.new(account)
    cards.open_card(account, "c1", n, "action", "Fill?")
    out = Out()
    await Approvals(out).answer(account, "c1", "approve")
    assert out.states == [("c1", "stopped", n)] and out.texts == []


def test_the_topic_record_has_what_the_screen_shows(accounts):
    """Order, unseen and the open card come from the topic's record, not from what the app keeps (SPEC §6.6)."""
    account = person(accounts)
    n = topics.new(account, now=100)
    topics.item_shown(account, {"t": "msg", "role": "me", "text": "hi", "topic": n, "seq": 5, "ts": 200})
    topics.item_shown(account, {"t": "act", "text": "did", "topic": n, "seq": 6, "ts": 300})
    topics.item_shown(account, {"t": "msg", "role": "sha", "text": "done", "topic": n, "seq": 7, "ts": 400})
    topics.item_shown(account, {"t": "msg", "role": "sha", "text": "", "topic": n, "seq": 8, "ts": 500})
    app = topics.for_app(topics.get(account, n))
    assert app["last"] == 500 and app["news"] == 7 and app["open_card"] is None


async def test_a_card_knows_the_run_and_the_item_that_raised_it(accounts):
    """After a restart the run is gone: the record still says which request or wakeup the card belonged to, and
    which item of its for_each."""
    from sha_local.accounts import TASK

    account = person(accounts)
    n = topics.new(account)
    cards.open_card(account, "c0", n, "action", "Outside a run?")
    run, item = TASK.set("ab12cd34ef56"), cards.ITEM.set(3)
    try:
        cards.open_card(account, "c1", n, "action", "Fill?")
    finally:
        TASK.reset(run)
        cards.ITEM.reset(item)
    assert "run" not in cards.get(account, "c0") and "item" not in cards.get(account, "c0")
    assert cards.get(account, "c1")["run"] == "ab12cd34ef56" and cards.get(account, "c1")["item"] == 3
    assert await Approvals(Out()).reconcile(account) == 2
    closed = cards.get(account, "c1")
    assert closed["state"] == "stopped" and closed["run"] == "ab12cd34ef56" and closed["item"] == 3
