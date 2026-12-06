# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""History length and Clear history (SPEC §3.8.1, §3.8.2)."""

from __future__ import annotations

import datetime as dt
import json
import os
import time

from sha_local import context
from sha_local.accounts import Accounts
from sha_local.e2e import crypto as c
from sha_local.protocol import E2E
from sha_local.vault import Vault

from .test_channel import Rig

DAY = 86400


def by_device(rig, *devices) -> dict[str, list[dict]]:
    """Each device's decrypted messages (test_channel's inbox() expects one device)."""
    out: dict[str, list[dict]] = {d.dev: [] for d in devices}
    frames = rig.take(E2E)
    for d in devices:
        for f in [f for f in frames if f.dev == d.dev]:
            out[d.dev].append(c.decrypt_json(d.ratchet, f.box))
    return out


def old_item(acct, text: str, days_ago: float) -> None:
    acct.transcript(
        {
            "kind": "item",
            "item": {
                "t": "msg",
                "role": "sha",
                "text": text,
                "seq": acct.next_seq(),
                "ts": int(time.time() - days_ago * DAY),
            },
        }
    )


def local(days_ago: float, fmt: str = "%Y-%m-%d %H:%M") -> str:
    return (dt.datetime.now() - dt.timedelta(days=days_ago)).strftime(fmt)


def test_a_rewritten_log_reads_back_and_takes_appends(tmp_path):
    vault = Vault(tmp_path, os.urandom(32))
    log = tmp_path / "a" / "transcript.jsonl"
    for i in range(4):
        vault.append(log, f"r{i}".encode())
    vault.rewrite(log, [b"r2", b"r3"])
    vault.append(log, b"r4")
    assert vault.records(log) == [b"r2", b"r3", b"r4"]
    assert Vault(tmp_path, vault._key).records(log) == [b"r2", b"r3", b"r4"]  # as read after a restart
    vault.rewrite(log, [])
    assert not log.exists() and vault.records(log) == []


def test_a_length_deletes_older_history_everywhere_on_the_computer(tmp_path):
    accounts = Accounts(Vault(tmp_path, os.urandom(32)))
    acct = accounts.create("Ana")
    old_item(acct, "from two weeks ago", 14)
    old_item(acct, "from yesterday", 1)
    acct.audit({"ts": local(14, "%Y-%m-%dT%H:%M:%S%z"), "kind": "approval", "title": "old"})
    acct.audit({"kind": "approval", "title": "new"})
    acct.save_context(
        {
            "topics": [
                {"id": "t1", "from": 1, "title": "Trip", "text": "a fictional trip", "ts": time.time() - 10 * 86400},
                {"id": "t2", "from": 2, "title": "Dinner", "text": "a fictional dinner", "ts": time.time() - 86400},
            ],
            "turns": [
                {"role": "user", "content": "old question", "ts": local(9)},
                {"role": "assistant", "content": "old answer", "ts": local(9)},
                {"role": "user", "content": "new question", "ts": local(0.1)},
                {"role": "assistant", "content": "new answer", "ts": local(0.1)},
            ],
        }
    )
    assert acct.prune_history() is False  # forever: nothing goes

    acct.history_days = 7
    acct.save()
    assert acct.prune_history() is True
    assert [e["item"]["text"] for e in acct.read_transcript()] == ["from yesterday"]
    assert [json.loads(r)["title"] for r in acct.vault.records(acct.dir / "audit.jsonl")] == ["new"]
    conv = acct.load_context()
    assert [t["content"] for t in conv["turns"]] == ["new question", "new answer"]
    assert [e["id"] for e in conv["topics"]] == ["t2"]  # the topic memory follows the length too (SPEC §5.4)
    assert acct.history_start() == 2
    assert acct.prune_history() is False  # nothing more to do

    again = Accounts(acct.vault).get(acct.id)
    assert again.history_days == 7  # kept in account.json


def test_a_topic_entry_replaces_its_earlier_one_and_quiet_old_topics_turns_leave(tmp_path):
    """SPEC §4.1, §5.4: each topic keeps one memory entry; turns are kept per topic: an active topic's always, a
    quiet one's for 30 days."""
    from sha_local import topics

    accounts = Accounts(Vault(tmp_path, os.urandom(32)))
    acct = accounts.create("Ana")
    now = time.time()
    context.save_topic(acct, 5, "Parcel", "Tracking H01", now - 60)
    context.save_topic(acct, 5, "Evri parcel", "Tracking H01, collect 26/11/2026", now - 60)
    conv = acct.load_context()
    assert conv["topics"] == [
        {"id": "t5", "n": 5, "title": "Evri parcel", "text": "Tracking H01, collect 26/11/2026", "ts": now - 60}
    ]
    waiting, quiet = topics.new(acct), topics.new(acct)
    topics.wait_on_person(acct, waiting, "Which day?")
    month = now - 40 * 86400
    acct.save_context(
        {
            **conv,
            "turns": [
                {"role": "user", "content": "old and quiet", "t": month, "topic": quiet},
                {"role": "user", "content": "old but waiting", "t": month, "topic": waiting},
            ],
        }
    )
    context.record_turn(acct, topics.new(acct), "hi", "hello")  # in another topic
    kept = [t["content"] for t in acct.load_context()["turns"]]
    assert kept == ["old but waiting", "hi", "hello"]
    context.save_topic(acct, 5, "Evri parcel", "")  # nothing worth keeping: no entry
    assert acct.load_context()["topics"] == []
    acct.clear_history()
    assert acct.load_context() == {"turns": [], "topics": []}


async def test_settings_and_clear_reach_every_device(tmp_path):
    rig = Rig(tmp_path)
    _, phone = await rig.pair()
    await phone.send({"t": "hello", "name": "Phone"})
    _, laptop = await rig.pair()
    await laptop.send({"t": "hello", "name": "Laptop"})
    acct = rig.accounts.find("Ana")
    old_item(acct, "a fortnight ago", 14)
    await rig.channel.message(acct, "today")
    by_device(rig, phone, laptop)

    await phone.send({"t": "history_settings_request"})
    assert by_device(rig, phone, laptop)[phone.dev] == [{"t": "history_settings", "days": None}]

    await phone.send({"t": "history_settings_set", "days": 7})
    got = by_device(rig, phone, laptop)
    start = acct.history_start()
    for dev in (phone.dev, laptop.dev):
        assert got[dev] == [{"t": "history_settings", "days": 7}, {"t": "history_start", "start": start}]
    texts = [e["item"]["text"] for e in acct.read_transcript() if e["kind"] == "item"]
    assert "a fortnight ago" not in texts and "today" in texts

    await phone.send({"t": "history_settings_set", "days": 2})  # not a choice
    assert by_device(rig, phone, laptop)[phone.dev] == [{"t": "error", "code": "bad_value"}]
    assert acct.history_days == 7

    seq = acct.seq
    await laptop.send({"t": "history_clear"})
    assert rig.agent.stopped == 1 and rig.agent.quiet is True
    got = by_device(rig, phone, laptop)
    for dev in (phone.dev, laptop.dev):
        assert got[dev] == [{"t": "history_start", "start": seq + 1}]
    assert acct.read_transcript() == [] and not (acct.dir / "context.json").exists()

    await rig.channel.message(acct, "after the clear")
    by_device(rig, phone, laptop)
    await phone.send({"t": "sync_request", "after": 0})
    sync = by_device(rig, phone, laptop)[phone.dev][0]
    assert [x["seq"] for x in sync["items"]] == [seq + 1] and sync["start"] == seq + 1  # numbers carry on


def test_every_fact_is_in_view_and_earlier_topics_are_searched(tmp_path):
    """SPEC §5.4: every approved fact, however many, in every request; the topics' entries aren't, and
    conversation_search finds them, best match first."""
    import asyncio
    from types import SimpleNamespace

    from sha_local.tools import memory
    from sha_local.tools.conversation import conversation_search
    from sha_local.tools.registry import Registry

    accounts = Accounts(Vault(tmp_path, os.urandom(32)))
    acct = accounts.create("Ana")
    for i in range(80):
        context.save_topic(acct, 100 + i, f"Topic {i}", f"Tracking CODE{i:03d}", time.time() - (80 - i) * 60)
        memory.add_fact(acct, f"Fact {i}")
    block = context.build(acct, [], "Europe/London", "Home")[1]["content"]
    assert all(f"Fact {i}" in block for i in range(80)) and "CODE" not in block
    assert "conversation_search" in block
    found = asyncio.run(conversation_search({"query": "tracking code042"}, SimpleNamespace(account=acct))).text
    assert found.index("CODE042") < found.index("CODE079")  # the best match first, then the newest
    reg = Registry()
    memory.register(reg)
    assert "memory_search" not in reg.names() and "memory_list" not in reg.names()


def test_the_date_comes_before_the_memory(tmp_path):
    """SPEC §4: the model reads every fact knowing what day it is."""
    import datetime as dt

    from sha_local.tools import memory

    accounts = Accounts(Vault(tmp_path, os.urandom(32)))
    acct = accounts.create("Ana")
    memory.add_fact(acct, "Lives in Lisbon")
    block = context.context_block(acct, "Europe/London", "Home", dt.datetime(2026, 11, 25, 9, 0))
    assert block.index("Today: 25/11/2026") < block.index("What you remember") < block.index("Lisbon")


def test_a_long_topic_keeps_its_first_exchange_and_says_what_was_cut():
    """SPEC §4.1: past the budget, the topic's first exchange (the goal and its limits) stays, then the newest
    turns; the first turn after the gap says how many were left out and how to read them."""
    long = "x" * 8000
    turns = []
    for i in range(30):
        turns += [
            {"role": "user", "content": f"ask {i} {long}", "topic": 7},
            {"role": "assistant", "content": f"answer {i}", "topic": 7},
        ]
    turns.insert(0, {"role": "user", "content": "other topic", "topic": 8})
    kept = context.topic_turns(turns, 7)
    assert kept[0]["content"].startswith("ask 0 ") and kept[1]["content"] == "answer 0"
    assert (
        kept[2]["content"].startswith("[") and "earlier messages of this topic aren't shown here" in kept[2]["content"]
    )
    assert "topic_read 7" in kept[2]["content"] and kept[-1]["content"] == "answer 29"
    assert [t["role"] for t in kept] == ["user", "assistant"] * (len(kept) // 2)
    assert context.estimate(kept) <= context.TURNS_BUDGET + 100
    short = context.topic_turns(turns[:5], 7)
    assert not any("aren't shown" in t["content"] for t in short)  # nothing cut: nothing said


async def test_a_new_device_fills_its_days_in_pages(tmp_path, monkeypatch):
    """The first sync comes in pages until the window is full (SPEC §6.6), not one capped reply."""
    from sha_local.e2e import channel

    monkeypatch.setattr(channel, "SYNC_LIMIT", 3)
    rig = Rig(tmp_path)
    _, phone = await rig.pair()
    await phone.send({"t": "hello", "name": "Phone"})
    acct = rig.accounts.find("Ana")
    old_item(acct, "a fortnight ago", 14)  # outside the 5 days
    for i in range(7):
        old_item(acct, f"day {4 - i * 0.5}", 4 - i * 0.5)
    by_device(rig, phone)

    got, before = [], None
    for _ in range(5):
        await phone.send({"t": "sync_request", "after": 0, "days": 5, **({"before": before} if before else {})})
        sync = by_device(rig, phone)[phone.dev][0]
        got = [x["text"] for x in sync["items"]] + got
        if not sync.get("more"):
            break
        before = sync["items"][0]["seq"]
    assert [t for t in got if t.startswith("day")] == [f"day {4 - i * 0.5}" for i in range(7)]
    assert "a fortnight ago" not in got and len(got) == 7  # the 7 days' items, each once


async def test_the_person_is_told_once_when_more_of_a_topic_leaves_the_models_view(agent, accounts, chat):
    """SPEC §4.1 "A long topic": a note in the topic when the cut grows; nothing for the same cut, nothing when
    nothing is cut."""
    from sha_local import messages, topics

    from .conftest import person

    acct = person(accounts)
    n = topics.new(acct, 1)
    long = "x" * 8000

    def turns(count: int) -> list[dict]:
        out = []
        for i in range(count):
            out += [
                {"role": "user", "content": f"ask {i} {long}", "topic": n},
                {"role": "assistant", "content": f"answer {i}", "topic": n},
            ]
        return out

    notes = lambda: [t for kind, t in chat.order if kind == "note"]  # noqa: E731
    acct.save_context({"turns": turns(2), "topics": []})
    await agent.announce_cut(acct, n)
    assert notes() == []  # short: nothing cut
    acct.save_context({"turns": turns(30), "topics": []})
    await agent.announce_cut(acct, n)
    await agent.announce_cut(acct, n)
    assert notes() == [messages.CUT_NOTE]  # once for this cut
    first = topics.get(acct, n)["cut"]
    acct.save_context({"turns": turns(40), "topics": []})
    await agent.announce_cut(acct, n)
    assert notes() == [messages.CUT_NOTE] * 2 and topics.get(acct, n)["cut"] > first


def test_a_cut_topic_shows_its_notes_last_so_the_cached_part_stays_the_same(accounts):
    """SPEC §4.1: the topic's memory entry, only when something is cut, at the head of the newest message; what
    comes before it is the same with or without notes (the prompt cache holds)."""
    from .conftest import person

    acct = person(accounts)
    long = "x" * 8000
    turns = []
    for i in range(30):
        turns += [
            {"role": "user", "content": f"ask {i} {long}", "topic": 7},
            {"role": "assistant", "content": f"answer {i}", "topic": 7},
        ]
    acct.save_context({"turns": turns, "topics": []})
    task = [{"role": "user", "content": "and the hotel?"}]
    now = dt.datetime(2026, 12, 3, 9)
    without = context.build(acct, task, "Europe/London", "Home", now=now, topic=7)
    context.save_topic(acct, 7, "Lisbon trip", "Lisbon 12-15 May, fictional; budget 300 a night; hotel near Alfama")
    shown = context.build(acct, task, "Europe/London", "Home", now=now, topic=7)
    assert shown[:-1] == without[:-1]  # everything cached stays byte-identical
    assert shown[-1]["content"].startswith("[sha's notes on this topic") and "Alfama" in shown[-1]["content"]
    assert shown[-1]["content"].endswith("and the hotel?") and task[0]["content"] == "and the hotel?"
    image = [{"role": "user", "content": [{"type": "text", "text": "this one?"}]}]
    with_image = context.build(acct, image, "Europe/London", "Home", now=now, topic=7)
    assert with_image[-2]["content"].startswith("[sha's notes") and with_image[-1] == image[0]

    acct.save_context({"turns": turns[:4], "topics": acct.load_context()["topics"]})  # short: nothing cut
    short = context.build(acct, task, "Europe/London", "Home", now=now, topic=7)
    assert short[-1]["content"] == "and the hotel?"


def test_the_prompt_in_details_says_what_was_in_view_cut_and_remembered(accounts):
    """SPEC §7.4 "Details": the prompt at a request's start, each part labelled; the system prompt by size only."""
    from .conftest import person

    acct = person(accounts)
    long = "x" * 8000
    turns = []
    for i in range(30):
        turns += [
            {"role": "user", "content": f"ask {i} {long}", "topic": 7},
            {"role": "assistant", "content": f"answer {i}", "topic": 7},
        ]
    acct.save_context({"turns": turns, "topics": []})
    context.save_topic(acct, 7, "Lisbon trip", "Lisbon 12-15 May, fictional; hotel near Alfama")
    task = [{"role": "user", "content": "and the hotel?"}]
    msgs = context.build(acct, task, "Europe/London", "Home", now=dt.datetime(2026, 12, 3, 9), topic=7)
    view = context.prompt_record(msgs, len(task), ["web_search", "topic_read"])
    labels = [p["label"] for p in view["messages"]]
    assert labels[0].startswith("System prompt") and view["messages"][0]["text"] == ""
    assert view["messages"][0]["chars"] > 0
    assert labels[1].startswith("Context") and "<context>" in view["messages"][1]["text"]
    # sections, so the cut shows at a glance (2026-12-03): first exchange, cut, latest, notes, this message
    assert labels[2:5] == [
        "The topic's first exchange (1 message from the person)",
        "Cut here",
        labels[4],
    ] and labels[4].startswith("The topic's latest messages (")
    assert "[You]\nask 0" in view["messages"][2]["text"] and "[sha]\nanswer 0" in view["messages"][2]["text"]
    assert labels[-2:] == ["sha's notes on this topic (memory)", "This message"] and len(labels) == 7
    assert "Alfama" in view["messages"][-2]["text"] and view["messages"][-1]["text"] == "and the hotel?"
    assert view["tools"] == ["web_search", "topic_read"] and view["tokens"] > 10_000
