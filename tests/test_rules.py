# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""The person's Custom System Prompt (SPEC §3.5.19-28): kept encrypted on this computer, per person, at the end of
their system message, in every run of theirs (a request, a scheduled run, a sub-task); capped on both sides."""

from __future__ import annotations

import datetime as dt
import os

import pytest

from sha_local import context
from sha_local.accounts import RULES_CHARS, Accounts, clean_rules
from sha_local.tools import each, results
from sha_local.vault import Vault

from .conftest import person, say, settle
from .test_background import idle, runner, waiting_topic  # noqa: F401 (runner: a fixture)
from .test_channel import Rig

RULE = "As an assistant, you should show me each draft and ask before sending it."


def build(account) -> list[dict]:
    return context.build(account, [], "Europe/London", "Home", now=dt.datetime(2026, 12, 8))


def test_the_rules_close_the_system_message_and_none_adds_nothing(accounts):
    fe = person(accounts)
    assert build(fe)[0]["content"] == context.system_prompt()  # no rules: the system prompt alone
    fe.set_rules(RULE)
    system = build(fe)[0]["content"]
    assert system == context.system_prompt() + "\n\n# Custom system prompt\n\n" + (
        "Written by the user. Safety above comes first.\n\n" + RULE
    )
    assert system.startswith(context.system_prompt())  # sha's prompt, its safety rules included, comes first
    assert build(fe)[0]["content"] == system  # the same on each request: the person's prompt cache holds
    assert RULE not in build(fe)[1]["content"]  # not in the <context> block (memories)
    fe.set_rules("")
    assert build(fe)[0]["content"] == context.system_prompt()
    assert not (fe.dir / "rules.json").exists()


def test_the_rules_are_one_persons_only(accounts):
    fe, ana = person(accounts), accounts.create("Ana")
    fe.set_rules(RULE)
    assert RULE in build(fe)[0]["content"]
    assert build(ana)[0]["content"] == context.system_prompt()
    ana.set_rules("Answer in Portuguese.")
    assert "Answer in Portuguese." not in build(fe)[0]["content"] and RULE not in build(ana)[0]["content"]


def test_the_rules_are_kept_encrypted_and_load_again(tmp_path):
    key = os.urandom(32)
    accounts = Accounts(Vault(tmp_path, key))
    fe = accounts.create("Fe")
    fe.set_rules(RULE)
    assert RULE.encode() not in (fe.dir / "rules.json").read_bytes()
    again = Accounts(Vault(tmp_path, key)).get(fe.id)
    assert again is not None and again.rules == RULE


def test_the_cap_is_refused_never_cut():
    assert clean_rules("x" * RULES_CHARS) == "x" * RULES_CHARS
    assert clean_rules("x" * (RULES_CHARS + 1)) is None
    assert clean_rules(5) is None and clean_rules(None) is None
    assert clean_rules("  a\r\nb\x00\x1b\tc  ") == "a\nb\tc"


def test_the_context_bar_counts_the_rules_as_their_own_part(accounts):
    fe = person(accounts)
    fe.set_rules(RULE)
    msgs = [*build(fe), {"role": "user", "content": "hi"}]
    kinds = [k for k, _ in context.prompt_parts(msgs, 1, [], 1000)]
    assert kinds[:2] == ["system", "rules"]
    record = context.prompt_record(msgs, 1, [])["messages"]
    assert record[0]["chars"] == len(context.system_prompt())
    assert record[1]["label"] == "Custom System Prompt" and record[1]["text"].endswith(RULE)
    fe.set_rules("")
    kinds = [k for k, _ in context.prompt_parts([*build(fe), {"role": "user", "content": "hi"}], 1, [], 1000)]
    assert "rules" not in kinds


async def test_a_sub_task_has_the_rules_too(agent, llm, chat, accounts, registry):
    each.register(registry)
    results.register(registry)
    person(accounts).set_rules(RULE)
    llm.call("delegate", instruction="Read the order. Reply: its total.")
    llm.answer("£11.50")
    llm.answer("It's £11.50.")
    await say(agent, "what did the order cost?")
    await settle(agent)
    assert len(llm.requests) >= 3
    for request in llm.requests:
        assert request["messages"][0]["content"].endswith(RULE)


async def test_a_scheduled_run_and_its_wakeup_have_the_rules(runner, agent, llm, chat, accounts):  # noqa: F811
    fe = person(accounts)
    fe.set_rules(RULE)
    waiting_topic(fe)
    idle(agent)
    llm.call("report", message="no reply from Sam yet", done="no")
    llm.answer("NONE")
    await runner.tick()
    await settle(agent)
    assert llm.requests and all(r["messages"][0]["content"].endswith(RULE) for r in llm.requests)


@pytest.mark.parametrize("text", ["x" * (RULES_CHARS + 1), 5, None])
async def test_the_computer_refuses_rules_over_the_cap(tmp_path, text):
    rig = Rig(tmp_path)
    _, phone = await rig.pair()
    await phone.send({"t": "hello", "name": "P"})
    phone.inbox()
    await phone.send({"t": "rules_set", "text": RULE})
    assert phone.inbox() == [{"t": "rules", "text": RULE}]
    await phone.send({"t": "rules_set", "text": text})
    assert phone.inbox() == [{"t": "error", "code": "bad_value"}]
    assert rig.accounts.find("Ana").rules == RULE  # unchanged


async def test_the_rules_reach_each_device_of_the_person_and_only_theirs(tmp_path):
    rig = Rig(tmp_path)
    _, phone = await rig.pair("Ana")
    _, other = await rig.pair("Bea")
    for d in (phone, other):
        await d.send({"t": "hello", "name": "P"})
        d.inbox()
    await phone.send({"t": "rules_set", "text": "  " + RULE + "\n"})
    assert phone.inbox() == [{"t": "rules", "text": RULE}]
    assert other.inbox() == []
    await phone.send({"t": "memories_request"})
    assert phone.inbox()[0]["rules"] == RULE
    await other.send({"t": "memories_request"})
    assert other.inbox()[0]["rules"] == ""
    assert rig.accounts.find("Bea").rules == ""
