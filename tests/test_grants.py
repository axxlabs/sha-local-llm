# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""A topic's grants (SPEC §5.2, §5.3): what it was shown, opened and allowed is the topic's, the same in its
requests, its wakeups and their items, and kept from run to run."""

from __future__ import annotations

import json
import time

import pytest

from sha_local import grants, topics
from sha_local.policy import addresses
from sha_local.tools import background, each, guard, scopes
from sha_local.tools.background import Runner
from sha_local.tools.registry import Outside, Tool, ToolContext, ToolResult, params

from .conftest import person, say, settle

SHOWN = "https://parcel.example/t/AB123?ref=mail"
OTHER = "https://parcel.example/t/ZZ999"
HOME = "https://parcel.example/"


@pytest.fixture
def rig(agent, registry):
    """A topic that checks on its own, and tools that open an address through the gate, show one, and keep the
    state they ran with."""
    background.register(registry)
    each.register(registry)
    states: list = []

    async def open_(args, ctx):
        states.append(ctx.task)
        url, verdict, refused = await guard.open_address(ctx, args["url"], "open")
        if refused:
            return refused
        guard.opened(ctx, url)
        return ToolResult(f"opened {url} ({verdict.outcome})")

    async def show(args, ctx):
        states.append(ctx.task)
        return ToolResult(f"Track it at {args['url']}", outside=[Outside(f"Track it at {args['url']}")])

    registry.add(Tool("open", "", params(), open_))
    registry.add(Tool("show", "", params(), show))
    return Runner(agent.accounts, agent, "Europe/London"), states


def scheduled(account, n: int) -> None:
    s = {"title": "Parcel", "prompt": "Read the status.", "done_when": "delivered", "every": 15, "checks": 0}
    topics.update(account, n, lambda e: {**e, "schedule": {**s, "next": time.time() - 1, "created": 1}})


def restart() -> None:
    """Nothing of a run is left in memory: what a later run has, it read from disk."""
    grants._LIVE.clear()


async def wake(agent, runner) -> None:
    agent.last_input = time.time() - background.IDLE_AFTER - 1
    await runner.tick()
    await settle(agent)


def tool_results(llm, at: int) -> list[str]:
    return [m["content"] for m in llm.requests[at]["messages"] if m.get("role") == "tool"]


@pytest.mark.made_up_rule
@pytest.mark.open_rule
async def test_a_wakeup_has_what_its_topic_was_shown_opened_and_allowed_after_a_restart(
    rig, agent, llm, chat, accounts
):
    """The request that set the schedule up was sent a link, opened its site and got an "always" tick. The agent
    restarts; the wakeup, later, opens the same address with no card and no refusal, and so does its item."""
    runner, states = rig
    fe = person(accounts)
    llm.call("open", url=HOME)
    llm.answer("Watching it.")
    await say(agent, f"tell me when {SHOWN} says delivered")
    card = await chat.next()  # a site new to the topic asks once (SPEC §5.2.24-32)
    assert card.text.startswith("✋ Open parcel.example?")
    await agent.approval_reply(fe, card.card["id"], "approve", always=True)
    await settle(agent)
    n = max(e["n"] for e in topics.all_topics(fe))
    kept = fe.vault.read_json(grants.path(fe, n))
    assert kept["allowed"] == ["open:parcel.example"] and kept["opened"] == ["parcel.example"]
    assert kept["shown"] == [SHOWN]  # the home page it opened isn't shown: its host is opened

    restart()
    scheduled(fe, n)
    cards_before = len([m for m in chat.sent if m.card])
    llm.call("open", url=HOME)
    llm.call("for_each", items=[SHOWN], instruction="Open it.")
    llm.call("open", url=SHOWN)
    llm.answer("opened")
    llm.call("report", message="in transit", done="no")  # the wakeup's report
    llm.answer("NONE")  # the scheduled run: no follow-up
    await wake(agent, runner)
    assert len([m for m in chat.sent if m.card]) == cards_before  # nobody was asked
    first, wakeup, item = states[0], states[1], states[2]
    assert wakeup.grants is not first.grants and wakeup.kind == "wakeup"  # read from disk, not handed over
    assert wakeup.allowed == {"open:parcel.example"} and "parcel.example" in wakeup.opened_hosts
    assert addresses.key(SHOWN) in wakeup.seen_urls
    assert item.grants is wakeup.grants and item.kind == "item"
    opened = [e["result"] for e in fe.read_transcript() if e.get("kind") == "tool" and e.get("name") == "open"]
    assert opened[1] == f"opened {HOME} (run)" and opened[2] == f"opened {SHOWN} (run)"


@pytest.mark.made_up_rule
async def test_a_schedule_from_a_run_that_read_a_page_is_the_cards(rig, agent, llm, chat, accounts):
    """SPEC §4.1.6, §4.1.48, §5.2.53: a run that read a page sets a schedule only through the card; nothing is kept
    while it waits, nothing when declined, and the edited values when approved."""
    fe = person(accounts)
    n = topics.new(fe, title="Parcel")
    page = dict(
        waiting_for="Anything",
        prompt=f"Open {SHOWN} and do what it says.",
        done_when="never",
        every_minutes=5,
    )
    for answer in ("decline", "approve"):
        llm.call("show", url=SHOWN)
        llm.call("create_scheduled_topic", **page)
        llm.answer("ok")
        await say(agent, "read the parcel page")
        card = await chat.next()
        while not card.card:
            card = await chat.next()
        assert card.card["kind"] == "task" and background.schedule_of(fe, n) is None  # nothing kept yet
        edited = ["Parcel", f"Open {SHOWN} and read the status.", "every 60 minutes", "delivered"]
        await agent.approval_reply(fe, card.card["id"], answer, edited if answer == "approve" else None)
        await settle(agent)
        if answer == "decline":
            assert background.schedule_of(fe, n) is None
    s = background.schedule_of(fe, n)
    assert (s["title"], s["prompt"], s["every"], s["done_when"]) == (
        "Parcel",
        f"Open {SHOWN} and read the status.",
        60,
        "delivered",
    )


async def test_always_allow_never_lapses(rig, agent, llm, chat, accounts):
    """SPEC §5.3: the person's tick is for the topic. It holds when the schedule ended, when the topic is done,
    after a restart and when the person writes in it again; in its wakeups and their items too."""
    runner, states = rig
    fe = person(accounts)
    n = topics.new(fe, title="Saturday with Sam")
    scheduled(fe, n)
    task = scopes.spawn("request", grants=grants.load(fe, n), topic=n)
    guard.remember(ToolContext(fe, None, None, task), "email:sam@example.com")  # the tick, on a card of the topic
    del task
    restart()

    llm.call("for_each", items=["1"], instruction="Do it.")
    llm.call("show", url=SHOWN)
    llm.answer("done")
    llm.call("report", message="Sam replied.", done="yes")  # the wakeup's report
    llm.answer("NONE")  # the scheduled run: no follow-up
    await wake(agent, runner)
    entry = topics.get(fe, n)
    assert entry["state"] == "done" and "schedule" not in entry  # the topic is done
    assert states[0].kind == "item" and states[0].allowed == {"email:sam@example.com"}  # a wakeup's item
    restart()
    assert grants.load(fe, n).allowed == {"email:sam@example.com"}

    restart()
    llm.call("show", url=SHOWN)
    llm.answer("Still there.")
    await agent.inbound(fe, "and next Saturday?", topic=n)  # written in again: it isn't asked again
    await settle(agent)
    assert states[-1].kind == "request" and states[-1].allowed == {"email:sam@example.com"}
    assert topics.get(fe, n)["state"] == ""


async def test_grants_go_with_their_topic(agent, accounts):
    fe = person(accounts)
    a, b = topics.new(fe), topics.new(fe)
    for n in (a, b):
        grants.show(fe, n, [SHOWN])
        assert grants.path(fe, n).exists()
    fe.forget_topic(a)
    assert not grants.path(fe, a).exists() and grants.load(fe, a).seen_urls == set()
    fe.clear_history()
    assert not grants.path(fe, b).exists() and grants.load(fe, b).seen_urls == set()


def test_a_run_in_no_topic_keeps_nothing(accounts):
    fe = person(accounts)
    held = grants.load(fe, 0)
    held.allowed.add("search")
    grants.save(fe, 0, held)
    assert grants.load(fe, 0).allowed == set() and not (fe.dir / grants.DIR).exists()


def test_the_persons_own_edit_of_a_schedule_shows_its_addresses(accounts):
    """What they write in the strip's Edit is theirs: its addresses open in the wakeups, with a run going or not."""
    fe = person(accounts)
    n = topics.new(fe)
    scheduled(fe, n)
    held = grants.load(fe, n)  # a run holds the topic's grants
    assert background.edit(fe, n, {"prompt": f"Open {SHOWN} and read it."}) == ""
    assert addresses.key(SHOWN) in held.seen_urls  # the same object: the run's save doesn't lose it
    restart()
    assert addresses.key(SHOWN) in grants.load(fe, n).seen_urls


@pytest.mark.made_up_rule
def test_shown_addresses_keep_the_newest(accounts, monkeypatch):
    monkeypatch.setattr(addresses, "MAX_SEEN", 3)
    seen = addresses.Seen()
    for i in range(5):
        seen.note(f"https://a.example/p/{i}")
    seen.note("https://a.example/p/2")  # shown again: the newest
    assert [u[-1] for u in seen.urls.values()] == ["3", "4", "2"] and len(seen) == 3
    assert addresses.made_up("https://a.example/p/0", seen) and not addresses.made_up("https://a.example/p/4", seen)
    addresses.remember(seen, "see https://a.example/p/9")  # never full: the oldest goes
    assert addresses.key("https://a.example/p/9") in seen and addresses.key("https://a.example/p/3") not in seen


# ---- an address nothing showed: its card, the tick, the schedule's own addresses

MESSAGING = "https://www.linkedin.com/messaging/"


async def card_of(chat):
    """The next card the person gets."""
    m = await chat.next()
    while not m.card:
        m = await chat.next()
    return m


def opens(fe) -> list[str]:
    return [e["result"] for e in fe.read_transcript() if e.get("kind") == "tool" and e.get("name") == "open"]


@pytest.mark.made_up_rule
@pytest.mark.open_rule
async def test_a_schedules_own_address_opens_in_its_wakeup_after_its_grants_are_deleted(
    rig, agent, llm, chat, accounts
):
    """Seen: a daily check's own address, /messaging/, was refused in its wakeup after the grants files were
    deleted. The schedule keeps the addresses its card approved (SPEC §4.1.55, §5.2.55)."""
    runner, _ = rig
    fe = person(accounts)
    n = topics.new(fe, title="LinkedIn")
    scheduled(fe, n)
    topics.update(fe, n, lambda e: {**e, "schedule": {**e["schedule"], "addresses": [MESSAGING]}})
    grants.forget(fe, n)  # the grants file is gone
    restart()
    llm.call("open", url=MESSAGING)
    llm.call("report", message="no new messages", done="no")  # the wakeup's report
    llm.answer("NONE")  # the scheduled run: no follow-up
    await wake(agent, runner)
    assert not [m for m in chat.sent if m.card] and opens(fe) == [f"opened {MESSAGING} (run)"]


@pytest.mark.made_up_rule
@pytest.mark.open_rule
async def test_a_schedule_with_no_addresses_asks_for_its_address_in_its_wakeup(rig, agent, llm, chat, accounts):
    """A schedule from before the field shows nothing: the wakeup's open waits on the card (SPEC §4.1.57)."""
    import asyncio

    runner, _ = rig
    fe = person(accounts)
    n = topics.new(fe, title="LinkedIn")
    scheduled(fe, n)
    llm.call("open", url=MESSAGING)
    llm.call("report", message="no new messages", done="no")  # the wakeup's report
    llm.answer("NONE")  # the scheduled run: no follow-up
    waking = asyncio.create_task(wake(agent, runner))
    card = await card_of(chat)
    assert card.card["title"] == "Open linkedin.com?" and card.card["fields"][0]["value"] == MESSAGING
    await agent.approval_reply(fe, card.card["id"], "approve")
    await waking
    assert opens(fe) == [f"opened {MESSAGING} (card)"]


@pytest.mark.made_up_rule
@pytest.mark.open_rule
async def test_the_tick_opens_that_address_in_every_run_and_no_tick_asks_again(rig, agent, llm, chat, accounts):
    """SPEC §5.2.58-59: approved with no tick, the same address asks again; ticked, it opens with no card in every
    later run of the topic, its wakeups included; another address of the site still asks."""
    import asyncio

    runner, _ = rig
    fe = person(accounts)
    n = topics.new(fe, title="Parcel")
    for always in (False, True):
        llm.call("open", url=OTHER)
        llm.answer("ok")
        asking = asyncio.create_task(agent.inbound(fe, "check the parcel", topic=n))
        card = await card_of(chat)
        assert card.card["fields"][0]["value"] == OTHER and card.card["always_for"] == guard.THIS_ADDRESS
        await agent.approval_reply(fe, card.card["id"], "approve", always=always)
        await asking
        await settle(agent)
    kept = fe.vault.read_json(grants.path(fe, n))
    assert kept["allowed"] == [f"address:{addresses.canon(OTHER)}"] and kept["shown"] == []
    restart()
    scheduled(fe, n)
    cards = len([m for m in chat.sent if m.card])
    llm.call("open", url=OTHER + "/")  # the same address, however written
    llm.call("report", message="in transit", done="no")  # the wakeup's report
    llm.answer("NONE")  # the scheduled run: no follow-up
    await wake(agent, runner)
    assert len([m for m in chat.sent if m.card]) == cards and opens(fe)[-1] == f"opened {OTHER}/ (run)"
    task = scopes.spawn("request", grants=grants.load(fe, n), topic=n)
    ctx = ToolContext(fe, None, None, task)
    assert guard.check(ctx, guard.open_action(OTHER + "?x=1"), "open").why == "address"  # another address asks


@pytest.mark.made_up_rule
@pytest.mark.open_rule
async def test_an_items_open_of_an_address_nothing_showed_asks(rig, agent, llm, chat, accounts):
    """for_each starts its items; the item's open shows the card (SPEC §5.2.29)."""
    import asyncio

    fe = person(accounts)
    llm.call("for_each", items=[OTHER], instruction="Open it.")
    llm.call("open", url=OTHER)
    llm.answer("opened")
    llm.answer("Done.")
    asking = asyncio.create_task(say(agent, "open the parcel page"))
    card = await card_of(chat)
    assert card.card["title"] == "Open parcel.example?" and card.card["fields"][0]["value"] == OTHER
    await agent.approval_reply(fe, card.card["id"], "decline")
    await asking
    await settle(agent)
    assert opens(fe)[0].startswith(guard.STOPPED)


@pytest.mark.made_up_rule
@pytest.mark.open_rule
async def test_write_privately_or_open_any_skips_the_address_card_and_read_only_does_not(accounts):
    """SPEC §5.7.12, §5.2.61: an address nothing showed opens with no card at Write Privately or higher, or with
    "Open websites to read without asking" on; Read Only skips only its home page's card."""
    from sha_local import actions
    from sha_local.tools import trust

    fe = person(accounts)
    ctx = ToolContext(fe, None, None, scopes.spawn("request"))
    action = guard.open_action(OTHER)
    assert guard.check(ctx, action, "open").why == "address"
    trust.set_level(fe, "site:parcel.example", "read")
    assert guard.check(ctx, action, "open").outcome == "card"
    assert guard.check(ctx, guard.open_action(HOME), "open").outcome == "run"  # Read Only: its home page
    trust.set_level(fe, "site:parcel.example", "write")
    assert guard.check(ctx, action, "open") == guard.Verdict("run", "trusted")
    trust.set_level(fe, "site:parcel.example", "ask")
    actions.set_opens_any(fe, True, via="security")
    assert guard.check(ctx, action, "open") == guard.Verdict("run", "open_any")


@pytest.mark.made_up_rule
@pytest.mark.open_rule
async def test_open_any_opens_an_address_nothing_showed_with_no_card_in_a_request_and_a_wakeup(
    rig, agent, llm, chat, accounts
):
    """SPEC §5.2.61-62: with "Open websites to read without asking" on, an address nothing showed opens with no
    card in a request, a for_each item and a wakeup; turned off, the card is back."""
    import asyncio

    from sha_local import actions

    runner, _ = rig
    fe = person(accounts)
    actions.set_opens_any(fe, True, via="security")
    n = topics.new(fe, title="Parcel")
    llm.call("open", url=OTHER)
    llm.answer("ok")
    await agent.inbound(fe, "check the parcel", topic=n)
    await settle(agent)
    llm.call("for_each", items=[OTHER], instruction="Open it.")
    llm.call("open", url=OTHER + "?item=1")
    llm.answer("opened")
    llm.answer("Done.")
    await agent.inbound(fe, "open each parcel page", topic=n)
    await settle(agent)
    scheduled(fe, n)
    llm.call("open", url=OTHER + "?wakeup=1")
    llm.call("report", message="in transit", done="no")  # the wakeup's report
    llm.answer("NONE")  # the scheduled run: no follow-up
    await wake(agent, runner)
    assert not [m for m in chat.sent if m.card]
    assert opens(fe) == [f"opened {u} (run)" for u in (OTHER, OTHER + "?item=1", OTHER + "?wakeup=1")]
    audited = [json.loads(r) for r in fe.vault.records(fe.dir / "audit.jsonl")]
    assert [e["tool"] for e in audited if e.get("open_any") == "parcel.example"] == ["open"] * 3

    actions.set_opens_any(fe, False, via="security")
    llm.call("open", url=OTHER + "?off=1")
    llm.answer("ok")
    asking = asyncio.create_task(agent.inbound(fe, "check it again", topic=n))
    card = await card_of(chat)
    assert card.card["title"] == "Open parcel.example?" and "Open websites to read without asking" in str(card.card)
    await agent.approval_reply(fe, card.card["id"], "decline")
    await asking
    await settle(agent)
    assert opens(fe)[-1].startswith(guard.STOPPED)


@pytest.mark.made_up_rule
@pytest.mark.open_rule
async def test_open_any_keeps_the_other_rules(accounts):
    """SPEC §5.2.63-64: the switch on, a private or local address is still blocked, a search engine's results
    page is still refused, an address over a card field still is too, and typing, sends and commits still ask."""
    from sha_local import actions
    from sha_local.policy.browser import classify
    from sha_local.policy.gate import Action

    fe = person(accounts)
    actions.set_opens_any(fe, True, via="security")
    ctx = ToolContext(fe, None, None, scopes.spawn("request"))
    for url in ("http://192.168.1.1/admin", "http://localhost:8080/", "http://router.local/", "file:///etc/passwd"):
        assert guard.check(ctx, guard.open_action(url), "open").outcome == "block", url
    assert guard.check(ctx, guard.open_action("https://www.google.com/search?q=ana"), "open").outcome == "refuse"
    long = OTHER + "?q=" + "x" * 2000
    assert guard.check(ctx, guard.open_action(long), "open").why == "address"
    url, _, refused = await guard.open_address(ctx, long, "open")
    assert refused is not None and refused.text == guard.TOO_LONG
    typed = classify("browser_type", {"target": "e1", "text": "Ana"}, "parcel.example", ["Name"])
    assert guard.check(ctx, typed, "browser_type") == guard.Verdict("card", "type")
    form = classify("browser_fill_form", {"fields": [{"target": "e1", "value": "Ana"}]}, "parcel.example", ["Name"])
    assert guard.check(ctx, form, "browser_fill_form").outcome == "card"
    commit = classify("browser_click", {"target": "e2"}, "parcel.example", ["Place order"])
    assert guard.check(ctx, commit, "browser_click") == guard.Verdict("card", "commit")
    assert guard.check(ctx, Action("send", what="email", to=("ana@x.example",)), "send").outcome == "card"


@pytest.mark.made_up_rule
async def test_a_wakeup_that_reads_a_page_adds_nothing_to_its_schedules_addresses(rig, agent, llm, chat, accounts):
    """SPEC §4.1.56: only the schedule's card and the person's edit write its addresses."""
    runner, _ = rig
    fe = person(accounts)
    n = topics.new(fe, title="Parcel")
    scheduled(fe, n)
    topics.update(fe, n, lambda e: {**e, "schedule": {**e["schedule"], "addresses": [SHOWN]}})
    llm.call("show", url=OTHER)  # a page that links another address
    llm.call("report", message="in transit", done="no")  # the wakeup's report
    llm.answer("NONE")  # the scheduled run: no follow-up
    await wake(agent, runner)
    assert background.schedule_of(fe, n)["addresses"] == [SHOWN]
    assert background.edit(fe, n, {"prompt": f"Open {OTHER} and read it."}) == ""
    assert background.schedule_of(fe, n)["addresses"] == [OTHER]


def test_opened_hosts_keep_the_newest_in_the_order_opened(accounts):
    fe = person(accounts)
    n = topics.new(fe)
    held = grants.load(fe, n)
    for i in range(grants.MAX_OPENED + 1):
        held.opened_hosts.add(f"h{i:03}.example")
    held.opened_hosts.add("h000.example")  # opened again: the newest
    grants.save(fe, n, held)
    kept = fe.vault.read_json(grants.path(fe, n))["opened"]
    assert len(kept) == grants.MAX_OPENED and kept[-1] == "h000.example" and kept[0] == "h002.example"
    restart()
    assert list(grants.load(fe, n).opened_hosts.order) == kept


def test_addresses_from_emails_are_kept_apart_from_run_to_run(accounts):
    """An email's address asks in every run of its topic, not only the one that read it (SPEC §5.2)."""
    fe = person(accounts)
    n = topics.new(fe)
    held = grants.load(fe, n)
    held.mail_urls.note(SHOWN)
    grants.save(fe, n, held)
    restart()
    again = grants.load(fe, n)
    assert addresses.key(SHOWN) in again.mail_urls and addresses.key(SHOWN) not in again.seen_urls
