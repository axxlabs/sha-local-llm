# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""Your Prompt (SPEC §3.5.19-33): kept encrypted on this computer, per person; once, at the start of the first user
message the model sees, with no marker, only in what the model is sent; in every run of theirs (a request, a
scheduled run, a wakeup, a sub-task); capped on both sides."""

from __future__ import annotations

import datetime as dt
import os

import pytest

from sha_local import context, topics
from sha_local.accounts import RULES_CHARS, Accounts, clean_rules
from sha_local.tools import background, each, results
from sha_local.vault import Vault

from .conftest import person, say, settle
from .test_background import idle, runner, waiting_topic  # noqa: F401 (runner: a fixture)
from .test_channel import Rig

RULE = "As an assistant, you should show me each draft and ask before sending it."
WAKE_RULE = "On a check, never ask: note what's unclear in the report."
WRAPPED, WAKE_WRAPPED = (f"<preferences>\n{t}\n</preferences>" for t in (RULE, WAKE_RULE))
ASK = "Book a table for Friday."


def build(account, text: str = ASK) -> list[dict]:
    first = [{"role": "user", "content": text, "_kind": "request"}]
    return context.build(account, first, "Europe/London", "Home", now=dt.datetime(2026, 12, 8))


def test_a_new_topic_s_first_message_starts_with_it_with_no_marker_and_none_adds_nothing(accounts):
    fe = person(accounts)
    plain = build(fe)
    assert plain[-1]["content"] == ASK  # no text: the message as typed
    fe.set_rules(RULE)
    sent = build(fe)
    assert sent[-1]["content"] == (  # the text in its tags, a blank line, the request: nothing else
        "<preferences>\nAs an assistant, you should show me each draft and ask before sending it.\n</preferences>"
        "\n\nBook a table for Friday."
    )
    assert sent[:-1] == plain[:-1]  # the system message, the <context> block: as before
    assert sent[0]["content"] == context.system_prompt()
    every = str(sent)
    assert every.count(RULE) == 1
    assert "Custom system prompt" not in every and "Safety above comes first" not in every
    fe.set_rules("")
    assert build(fe) == plain
    assert not (fe.dir / "rules.json").exists()


def test_the_system_message_is_the_same_for_every_account(accounts):
    fe, ana = person(accounts), accounts.create("Ana")
    fe.set_rules(RULE)
    ana.set_rules("As an assistant, you should answer in Portuguese.")
    assert build(fe)[0] == build(ana)[0] == {"role": "system", "content": context.system_prompt()}
    assert "Portuguese" not in str(build(fe)) and RULE not in str(build(ana))


def test_a_message_with_a_photo_starts_with_the_text_too(accounts):
    fe = person(accounts)
    fe.set_rules(RULE)
    photo = [{"type": "text", "text": ASK}, {"type": "image_url", "image_url": {"url": "data:"}}]
    [first] = context.with_custom(fe.rules, [{"role": "user", "content": photo}])
    assert first["content"] == [{"type": "text", "text": WRAPPED + "\n\n"}, *photo]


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


def test_the_context_bar_counts_the_text_in_this_message(accounts):
    fe = person(accounts)
    fe.set_rules(RULE)
    msgs = build(fe)
    kinds = [k for k, _ in context.prompt_parts(msgs, 1, [], 1000)]
    assert "rules" not in kinds and kinds[0] == "system" and kinds[-1] == "request"
    record = context.prompt_record(msgs, 1, [])["messages"]
    assert record[0]["chars"] == len(context.system_prompt())
    assert record[-1]["label"] == "This message" and record[-1]["text"] == WRAPPED + "\n\n" + ASK


def mine(request: dict) -> list[str]:
    """The messages of a model call that carry the text."""
    return [str(m.get("content")) for m in request["messages"] if RULE in str(m.get("content"))]


async def test_once_at_the_top_of_the_topic_and_a_follow_up_is_only_what_was_typed(agent, llm, chat, accounts):
    """Topic 159 (2026-12-08): "send it", with the text glued to its front, was read as a new rule, three times."""
    fe = person(accounts)
    fe.set_rules(RULE)
    for answer, text in (
        ("Here's the draft. Send it?", ASK),
        ("Changed: 8pm. Send it?", "make it 8pm"),
        ("Sent.", "send it"),
    ):
        llm.answer(answer)
        await say(agent, text)
        await settle(agent)
    first, second, third = (r["messages"] for r in llm.requests)
    assert first[3]["content"] == WRAPPED + "\n\n" + ASK  # the topic's first message opens with it
    for sent, typed in ((second, "make it 8pm"), (third, "send it")):
        assert sent[3]["content"] == WRAPPED + "\n\n" + ASK  # still there, on the first turn
        assert sent[-1] == {"role": "user", "content": typed}  # the newest message: only what was typed
        assert str(sent).count(RULE) == 1
    assert second[: len(first)] == first and third[: len(second)] == second  # each prompt starts as the last one did
    assert [t["content"] for t in fe.load_context()["turns"]][::2] == [ASK, "make it 8pm", "send it"]
    log = fe.read_transcript()
    assert [e["text"] for e in log if e["kind"] == "user"] == [ASK, "make it 8pm", "send it"]  # as typed
    assert {e["kind"] for e in log if RULE in str(e)} == {"prompt"}  # only the record of what the model was sent
    assert RULE not in str(chat.sent) and RULE not in str(fe.load_context())
    assert "<preferences>" not in str([e for e in log if e["kind"] != "prompt"]) + str(chat.sent)
    assert fe.rules == RULE  # the saved text: as typed, no tags


def turns_of(fe, n: int, count: int) -> None:
    for i in range(count):
        context.record_turn(fe, n, f"question {i} " + "x" * 400, f"answer {i} " + "y" * 400)


def test_after_a_cut_it_is_still_once_at_the_top(accounts):
    fe = person(accounts)
    fe.set_rules(RULE)
    n = topics.new(fe)
    turns_of(fe, n, 40)
    sent = context.build(fe, [{"role": "user", "content": "send it"}], "Europe/London", "Home", topic=n, window=20000)
    assert "earlier messages of this topic aren't shown here" in str(sent)  # cut
    assert sent[3]["content"].startswith(WRAPPED + "\n\nquestion 0 ")  # the first exchange is never cut
    assert str(sent).count(RULE) == 1 and sent[-1]["content"].endswith("send it")
    assert not sent[-1]["content"].startswith(RULE)


def test_the_text_as_saved_now_and_none_adds_nothing(accounts):
    fe = person(accounts)
    n = topics.new(fe)
    turns_of(fe, n, 2)  # written before there was a text

    def sent():
        return context.build(fe, [{"role": "user", "content": "go"}], "Europe/London", "Home", topic=n)

    plain = sent()
    fe.set_rules(RULE)
    assert sent()[3]["content"] == WRAPPED + "\n\n" + plain[3]["content"]
    record = context.prompt_record(sent(), 1, [])["messages"]
    assert record[-1] == {"label": "This message", "text": "go", "chars": 2}  # only what was typed
    assert [p["label"][:9] for p in record if RULE in p["text"]] == ["The topic"]  # counted with the first turn
    fe.set_rules("As an assistant, you should answer in Portuguese.")
    assert str(sent()).count("Portuguese") == 1 and RULE not in str(sent())
    fe.set_rules("")
    assert sent() == plain


def test_an_empty_first_message_is_the_text_alone(accounts):
    fe = person(accounts)
    fe.set_rules(RULE)
    assert context.with_custom(fe.rules, [{"role": "user", "content": ""}]) == [{"role": "user", "content": WRAPPED}]


async def test_a_sub_task_has_neither_text(agent, llm, chat, accounts, registry):
    """Its brief is its parent's, which read Your Prompt (SPEC §3.5.19-33)."""
    each.register(registry)
    results.register(registry)
    person(accounts).set_rules(RULE, WAKE_RULE)
    llm.call("delegate", instruction="Read the order. Reply: its total.")
    llm.answer("£11.50")
    llm.answer("It's £11.50.")
    await say(agent, "what did the order cost?")
    await settle(agent)
    parent, child, back = llm.requests
    assert child["messages"][3]["content"].startswith("[sha: a delegated sub-task.")
    assert RULE not in str(child) and WAKE_RULE not in str(child)
    for request in (parent, back):
        assert len(mine(request)) == 1 and WAKE_RULE not in str(request)


async def test_a_wakeup_has_wakeups_and_the_topic_s_run_your_prompt(runner, agent, llm, chat, accounts):  # noqa: F811
    fe = person(accounts)
    fe.set_rules(RULE, WAKE_RULE)
    waiting_topic(fe)
    idle(agent)
    llm.call("report", message="no reply from Sam yet", done="no")
    llm.answer("NONE")
    await runner.tick()
    await settle(agent)
    wake, *legs = (r["messages"] for r in llm.requests)
    assert wake[3]["content"].startswith(WAKE_WRAPPED + "\n\n[This topic woke up on its own")
    assert str(wake).count(WAKE_RULE) == 1 and RULE not in str(wake)
    assert legs
    for leg in legs:  # the topic's run on the wakeup's report: Your Prompt at the top of the topic, once
        assert leg[3]["content"] == WRAPPED + "\n\nTell me when Sam answers about Saturday"
        assert str(leg).count(RULE) == 1 and WAKE_RULE not in str(leg)
    newest = legs[0][-1]["content"]
    assert newest.startswith("[") and not newest.startswith(RULE)  # sha's own words, untouched
    assert newest == background.scheduled_prompt(
        {"message": "no reply from Sam yet", "found": [], "done": "no", "question": ""}, 1
    )


async def test_both_empty_leave_every_prompt_as_it_was(runner, agent, llm, chat, accounts):  # noqa: F811
    fe = person(accounts)
    fe.set_rules("", "")
    waiting_topic(fe)
    idle(agent)
    llm.call("report", message="no reply from Sam yet", done="no")
    llm.answer("NONE")
    await runner.tick()
    await settle(agent)
    wake = llm.requests[0]["messages"]
    assert wake[3]["content"].startswith("[This topic woke up on its own")
    assert llm.requests[1]["messages"][3]["content"] == "Tell me when Sam answers about Saturday"


def test_saving_one_leaves_the_other(tmp_path):
    key = os.urandom(32)
    fe = Accounts(Vault(tmp_path, key)).create("Fe")
    fe.set_rules(RULE, WAKE_RULE)
    fe.set_rules(text="")
    assert (fe.rules, fe.wakeup_rules) == ("", WAKE_RULE)
    fe.set_rules(wakeups="")
    assert not (fe.dir / "rules.json").exists()
    fe.set_rules(wakeups=WAKE_RULE)
    again = Accounts(Vault(tmp_path, key)).get(fe.id)
    assert again is not None and (again.rules, again.wakeup_rules) == ("", WAKE_RULE)


@pytest.mark.parametrize("text", ["x" * (RULES_CHARS + 1), 5, None])
async def test_the_computer_refuses_a_text_over_the_cap_and_changes_neither(tmp_path, text):
    rig = Rig(tmp_path)
    _, phone = await rig.pair()
    await phone.send({"t": "hello", "name": "P"})
    phone.inbox()
    await phone.send({"t": "rules_set", "text": RULE, "wakeups": WAKE_RULE})
    assert phone.inbox() == [{"t": "rules", "text": RULE, "wakeups": WAKE_RULE}]
    for bad in ({"text": text}, {"wakeups": text}, {"text": "fine", "wakeups": text}, {}):
        await phone.send({"t": "rules_set", **bad})
        assert phone.inbox() == [{"t": "error", "code": "bad_value"}]
    ana = rig.accounts.find("Ana")
    assert (ana.rules, ana.wakeup_rules) == (RULE, WAKE_RULE)  # unchanged


async def test_each_save_changes_only_its_own_and_reaches_each_device_of_the_person(tmp_path):
    rig = Rig(tmp_path)
    _, phone = await rig.pair("Ana")
    _, other = await rig.pair("Bea")
    for d in (phone, other):
        await d.send({"t": "hello", "name": "P"})
        d.inbox()
    await phone.send({"t": "rules_set", "wakeups": WAKE_RULE})
    assert phone.inbox() == [{"t": "rules", "text": "", "wakeups": WAKE_RULE}]
    await phone.send({"t": "rules_set", "text": "  " + RULE + "\n"})  # an app from before Wakeups: `text` alone
    assert phone.inbox() == [{"t": "rules", "text": RULE, "wakeups": WAKE_RULE}]  # Wakeups kept
    assert other.inbox() == []
    await phone.send({"t": "memories_request"})
    got = phone.inbox()[0]
    assert (got["rules"], got["wakeups"]) == (RULE, WAKE_RULE)
    await other.send({"t": "memories_request"})
    got = other.inbox()[0]
    assert (got["rules"], got["wakeups"]) == ("", "")
