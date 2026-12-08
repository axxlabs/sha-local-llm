# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""A scripted model, a recorded chat and a paired account, so the agent can be tested without a GPU."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from sha_local import context, topics
from sha_local.accounts import Accounts
from sha_local.agent import Agent
from sha_local.config import Config
from sha_local.llm import Reply, ToolCall
from sha_local.tools import conversation, mail, memory
from sha_local.tools.registry import Registry
from sha_local.vault import Vault


@pytest.fixture(autouse=True)
def every_address_shown(request, monkeypatch):
    """Tests of other things open the addresses they need; the made-up address rule (SPEC §5.2) has its own tests,
    marked made_up_rule."""
    if "made_up_rule" not in request.keywords:
        from sha_local.policy import addresses

        monkeypatch.setattr(addresses, "made_up", lambda url, seen: False)


class EverySite(set):
    def __contains__(self, item) -> bool:
        return True


@pytest.fixture(autouse=True)
def every_site_opened(request, monkeypatch):
    """Tests of other things open the sites they need without a card; the rule that a site new to the task asks
    (SPEC §5.2.24-32) has its own tests, marked open_rule."""
    if "open_rule" not in request.keywords:
        import dataclasses

        from sha_local.tools import guard

        real = guard.facts
        monkeypatch.setattr(guard, "facts", lambda ctx: dataclasses.replace(real(ctx), opened=EverySite()))


class FakeLLM:
    """Returns scripted replies in order and records every request."""

    model = "fake-model"

    def __init__(self) -> None:
        self.script: list[Reply] = []
        self.requests: list[dict] = []
        self.lock = asyncio.Lock()
        self.queued_for: set[str] = set()  # accounts whose request waits behind another's
        self.titles: list[list[dict]] = []  # the hidden title requests (SPEC §7.4.10-25), kept apart
        self.permissions_first = True  # add the empty permissions_request a task starts with (SPEC §3.4)
        self.topic_reply = "Test title"  # the reply to them: a title, and maybe a memory entry (SPEC §5.4)
        self.asked_notes: list[list[dict]] = []  # the harness's questions before a cut and at the step limit
        self.notes_reply = "NONE"  # the reply to them: the notes (SPEC §4.2.15-19)
        self.side_choices: list[str] = []  # the tool_choice of those questions (titles and notes)

    def answer(self, text: str) -> None:
        self.script.append(Reply(text))

    def call(self, name: str, said: str = "", **args) -> None:
        self.script.append(Reply(said, [ToolCall(f"c{len(self.script)}", name, json.dumps(args))]))

    def queued(self, who) -> bool:
        return who in self.queued_for

    def turn(self, who):  # one task at a time is tested on the real LLM (test_slots.py)
        return contextlib.nullcontext()

    def paused(self, who):
        return contextlib.nullcontext()

    async def context_tokens(self, cap: int) -> int:
        return cap

    def wrote(self, who) -> None:
        pass

    async def chat(self, messages, tools=None, max_tokens=4096, who=None, tool_choice="auto", thinking=True) -> Reply:
        if "TITLE:" in str(messages[-1].get("content")) or str(messages[-1].get("content")) in (
            context.BEFORE_CUT,
            context.AT_LIMIT,
        ):
            self.side_choices.append(tool_choice)
        if "TITLE:" in str(messages[-1].get("content")):  # a title: not part of the script
            self.titles.append(messages)
            return self.topic_reply if isinstance(self.topic_reply, Reply) else Reply(self.topic_reply)
        if str(messages[-1].get("content")) in (context.BEFORE_CUT, context.AT_LIMIT):
            self.asked_notes.append(messages)
            return self.notes_reply if isinstance(self.notes_reply, Reply) else Reply(self.notes_reply)
        self.requests.append({"messages": messages, "tools": tools, "tool_choice": tool_choice})
        await asyncio.sleep(0)
        reply = self.script.pop(0) if self.script else Reply("(script ended)")
        if isinstance(reply, Exception):  # the model server's failure
            raise reply
        return reply


class Chat:
    """Records what the agent sends to the person (it implements agent.AgentOut, like the real channel).

    Messages and approval cards are kept in order as objects with `.text` and `.buttons` (each with `.id` and
    `.label`); a card's button ids are "ap-<approval id>-yes|edit|no", which `say(..., button=...)` turns back
    into an approval reply.
    """

    def __init__(self) -> None:
        self.sent: list[SimpleNamespace] = []
        self.read = 0  # messages already returned by next()
        self.runs: list[tuple[int, dict | None]] = []  # each topic's run state as it changed (SPEC §3.3)
        self.states: list[tuple[str, str]] = []
        self.acts: list[str] = []  # what requests did, in the chat as it happened
        self.lines: list[dict] = []  # those lines with their ids, and their updates (`act_state`), in order
        self.order: list[tuple[str, str]] = []  # messages, cards and actions, as they reached the chat
        self.tools: list[str] = []  # the tools' labels its Details line shows, as they happened (SPEC §7.4)
        self.events: list[dict] = []  # the records sent live, for the Details line
        self.details = 0  # Details lines
        self.checks = 0  # of them, a background check's
        self.counts: list[tuple[int, int]] = []  # each run's steps and calls, sent at its end
        self.bars: list[dict] = []  # the context bar's values, one per model call in a topic (SPEC §7.4)

    async def message(self, account, text, image=None, run="", replies=None) -> None:
        self.order.append(("msg", text))
        topic = topics.TOPIC.get()  # the topic it was sent in, as the real channel tags it (SPEC §4.1)
        self.sent.append(
            SimpleNamespace(
                text=text,
                buttons=[],
                image=image,
                card=None,
                run=run,
                topic=topic,
                replies=replies or [],
            )
        )

    async def act(self, account, text, line="", under="", failed=False, why="") -> None:
        self.acts.append(text)
        self.order.append(("act", text))
        item = {"text": text, **({"id": line} if line else {}), **({"under": under} if under else {})}
        self.lines.append({**item, **({"failed": True} if failed else {}), **({"why": why} if why else {})})

    async def act_state(self, account, line, text, failed=False, why="") -> None:
        item = {"state": line, "text": text, **({"failed": True} if failed else {}), **({"why": why} if why else {})}
        self.lines.append(item)

    async def note(self, account, text) -> None:
        self.order.append(("note", text))

    async def steps(self, account, check=False, counts=None) -> None:
        if counts is not None:  # the run's end: its numbers
            self.counts.append(counts)
            return
        self.details += 1
        self.checks += int(check)

    async def step(self, account, event) -> None:
        self.events.append(event)
        if event.get("kind") == "tool" and event.get("label") and (not self.tools or self.tools[-1] != event["label"]):
            self.tools.append(event["label"])  # what the Details line says it used, in order

    async def context(self, account, value) -> None:
        self.bars.append(value)

    async def text(self, account, text) -> None:
        await self.message(account, text)

    async def waiting(self, account, waits) -> None:
        self.waits = [*getattr(self, "waits", []), waits]

    def topic_changed(self, account, entry) -> None:
        """A topic's `topic` item, as the real channel sends it (topics.WATCHERS): its run state, in order."""
        run = topics.for_app(entry).get("run")
        if not self.runs or self.runs[-1] != (entry["n"], run):
            self.runs.append((entry["n"], run))

    async def card(self, account, card) -> None:
        self.order.append(("card", card["title"]))
        icon = "🧠" if card["kind"] in ("memory", "forget") else "✋"
        lines = [f"{icon} {card['title']}"] + [f"{f['label']}: {f['value']}" for f in card["fields"]]
        actions = ["yes", "edit", "no"] if len(card["buttons"]) == 3 else ["yes", "no"]
        buttons = [
            SimpleNamespace(id=f"ap-{card['id']}-{a}", label=lbl)
            for a, lbl in zip(actions, card["buttons"], strict=True)
        ]
        image = card.get("image")
        self.sent.append(SimpleNamespace(text="\n".join(lines), buttons=buttons, image=image, card=card))

    async def state(self, account, approval_id, state, topic=0) -> None:
        self.states.append((approval_id, state))
        self.state_topics = [*getattr(self, "state_topics", []), topic]

    async def next(self, timeout: float = 3) -> SimpleNamespace:
        """The next message not read yet, waiting for it if needed."""
        deadline = time.monotonic() + timeout
        while len(self.sent) <= self.read:
            if time.monotonic() > deadline:
                raise TimeoutError("no new message")
            await asyncio.sleep(0.01)
        self.read += 1
        return self.sent[self.read - 1]

    def texts(self) -> list[str]:
        return [o.text for o in self.sent]


@pytest.fixture
def config(tmp_path: Path) -> Config:
    return Config(
        gateway_url="unix:/nowhere",
        gateway_pin="x",
        data_dir=tmp_path / "data",
        context_tokens=131072,
    )


@pytest.fixture
def accounts(config) -> Accounts:
    accts = Accounts(Vault(config.data_dir, os.urandom(32)))
    accts.create("Fe")
    return accts


@pytest.fixture
def registry() -> Registry:
    reg = Registry()
    for module in (memory, mail, conversation):
        module.register(reg)
    return reg


@pytest.fixture
def llm() -> FakeLLM:
    return FakeLLM()


@pytest.fixture
def chat() -> Chat:
    return Chat()


@pytest.fixture
def agent(config, accounts, llm, registry, chat):
    topics.WATCHERS.append(chat.topic_changed)
    yield Agent(config, accounts, llm, registry, chat)
    topics.WATCHERS.remove(chat.topic_changed)


def person(accounts: Accounts):
    return accounts.all()[0]


async def say(agent: Agent, text: str = "", button: str | None = None, new: bool = False) -> None:
    """What the channel does with a device's message: a typed text, or a tap on an approval card's button. Typed
    in the newest topic, as if it were open in the app; `new`: with every topic collapsed (SPEC §4.1)."""
    account = person(agent.accounts)
    if button is not None:
        _, approval_id, action = button.split("-")
        decision = {"yes": "approve", "no": "decline"}[action]
        await agent.approval_reply(account, approval_id, decision)
    else:
        newest = max((e["n"] for e in topics.all_topics(account)), default=0)
        await agent.inbound(account, text, topic=0 if new else newest)


async def settle(agent: Agent, timeout: float = 3) -> None:
    """Wait until no task is running (a background check included)."""
    deadline = time.monotonic() + timeout

    def running() -> bool:
        return any(s.task is not None for s in agent.sessions.values())

    while running() and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    assert not running(), "a task is still running"


@pytest.fixture(autouse=True)
def a_16gb_card(monkeypatch):
    """`sha install` stamps the machine's card and RAM in the agent's unit: tests render it for a 16 GB card and
    128 GB of RAM, never asking this computer's nvidia-smi. Tests of other machines set their own."""
    from sha_local import cli

    monkeypatch.setattr(cli, "machine", lambda: (16303, 125))


@pytest.fixture(autouse=True)
def no_local_presets(monkeypatch, tmp_path):
    """`sha install` on hot-staging adds this computer's models.local.ini to models.ini: tests never read it. Tests
    of local presets write their own."""
    from sha_local import cli

    monkeypatch.setattr(cli, "LOCAL_PRESETS", tmp_path / "no-models.local.ini")
