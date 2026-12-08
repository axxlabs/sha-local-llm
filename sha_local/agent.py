# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""The agent loop (SPEC §3.3): one continuous chat per account, tasks, approvals, commands.

A run (a request, a topic's scheduled run, a sub-task: a scheduled run's wakeup, one item of a `for_each` or a
`delegate`, nested two deep at most) is a `Run`: its prompt, a log that only grows at its end and is cut rarely
(`context.Prompt`, SPEC §4), its tools' state, and where its records go. Every run is started in one place
(`_spawn`), its state built from one table (tools/scopes.py: what's the browser's, the topic's, the tree's and the
run's own), and gives back one shape of result (`scopes.ChildResult`). The loops share two steps: `_model` (read
what comes from above: the person's message, the tree's budget; call the model, take a refused prompt as a
reason to correct its counts, never as the model being down) and `_tools` (run a reply's tool calls, store each
result whole, admit them to the prompt by the room left: `_admit`)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import secrets
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Protocol

from . import actions, cards, checks, context, dates, grants, live, logs, markers, messages, skills, titles, topics
from .accounts import TASK, Account, Accounts
from .approvals import Approvals
from .config import Config
from .items import Image
from .live import call_numbers
from .llm import ContextOverflow, Model, ModelFailed, ModelUnavailable, Reply
from .policy import addresses
from .tools import background, each, results, scopes, signins
from .tools.registry import Registry, ToolContext, ToolResult, redacted

log = logging.getLogger("sha.agent")


MAX_RECORDED = 20_000  # characters of a model call's text or thinking kept in the transcript


def model_record(model: str, reply) -> dict:
    """One model call, for the message's details (SPEC §3.8): what it wrote, its thinking, the tools it called."""
    hide = lambda t: (t or "")[:MAX_RECORDED]  # noqa: E731
    return {
        "kind": "model",
        "model": model,
        "text": hide(reply.content),
        "reasoning": hide(reply.reasoning),
        # Each call's label in the person's words (SPEC §7.4.37-39): what the run's full record says it's doing
        "calls": [
            {"name": c.name, "args": hide(c.arguments), "label": messages.tool_label(c.name) or ""}
            for c in reply.tool_calls
        ],
        "prompt_tokens": reply.prompt_tokens,
        "cached_tokens": reply.cached_tokens,
        "ms": reply.ms,
        **({"timings": reply.timings} if reply.timings else {}),
    }


class AgentOut(Protocol):
    """Where the agent's output goes: the end-to-end channel to the person's devices (e2e/channel.py)."""

    async def message(
        self,
        account: Account,
        text: str,
        image: Image | None = None,
        run: str = "",
        replies: list[str] | None = None,
    ) -> None: ...
    # A run's record (SPEC §7.4.37-39): at its start, and at its end with its steps and calls (`counts`)
    async def steps(self, account: Account, check: bool = False, counts: tuple[int, int] | None = None) -> None: ...
    # One thing a request did, as it happens. `line`: an id for a line updated later (`act_state`); `under`: the
    # line it's nested under (a `for_each` item's step, SPEC §7.4.34-36).
    # `failed`: the call didn't work (the line says so in its words too, for apps from before)
    async def act(
        self, account: Account, text: str, line: str = "", under: str = "", failed: bool = False, why: str = ""
    ) -> None: ...
    async def act_state(self, account: Account, line: str, text: str, failed: bool = False, why: str = "") -> None: ...
    async def note(self, account: Account, text: str) -> None: ...  # the harness telling the person (SPEC §4.1)
    async def step(self, account: Account, event: dict) -> None: ...  # one of its records, as it happens
    async def context(self, account: Account, value: dict) -> None: ...  # a model call, for the context bar (§7.4)
    async def waiting(self, account: Account, waits: list[dict]) -> None: ...  # topics waiting behind another
    async def card(self, account: Account, card: dict) -> None: ...
    async def state(self, account: Account, approval_id: str, state: str, topic: int = 0) -> None: ...
    async def text(self, account: Account, text: str) -> None: ...


@dataclass(frozen=True)
class State:
    """What runs for one person (SPEC §3.3): nothing, their request, or a topic's wakeup ("check"); and whether it
    waits on a card for them (then the model is free for others)."""

    kind: str  # idle | request | check
    card: bool = False  # waiting on a card

    @property
    def model_busy(self) -> bool:
        return self.kind != "idle" and not self.card


@dataclass
class Session:
    """One person's live state on this computer (SPEC §3.3): the task running for them and what waits for it.

    Kept together so it's reset together (seen: Stop dropped the waiting messages but not a waiting photo, which
    then went with the next, unrelated request)."""

    task: asyncio.Future | None = None  # the request or wakeup running for them
    topic: int = 0  # the topic it works in (SPEC §4.1)
    wake: bool = False  # it's a wakeup: the topic woke up on its own
    posted: bool = False  # its check's report is posted: what runs is only its follow-up (SPEC §4.1)
    inbox: list[str] = field(default_factory=list)  # their messages to that topic that came in while it ran
    queue: list[tuple[int, str]] = field(default_factory=list)  # their messages to other topics: each runs next
    photos: list[Image] = field(default_factory=list)  # their photos, for the next model call
    sent: int = 0  # messages sent to them, to know whether they've heard back in a task
    last_prompt: list[dict] | None = None  # the task's latest model request: its title is asked at the end
    last_tokens: int = 0  # that request's prompt tokens (SPEC §7.4.40-42)
    last_task_len: int = 0  # its task's messages then: where the request's own part starts
    last_cache: dict = field(default_factory=dict)  # that request's tokens cached and read anew (SPEC §7.4.128)

    def reset(self) -> None:
        """Drop what's waiting (Stop, Clear history, the account deleted)."""
        self.inbox.clear()
        self.queue.clear()
        self.photos.clear()
        self.last_prompt = None


STOP_WORDS = {"stop", "cancel", "stop it", "stop that"}
NEW_MESSAGE = "[New message from the user while you were working]\n{text}"
UNSENT = "[sha: your reply above wasn't sent: the user wrote again. Reply to everything in one answer.]"
PHOTO_ONLY = "(sent a photo)"


WOKE = "[This topic woke up on its own, check {n}]"  # a check's report, as later runs in the topic see it
AFTER_CHECK = "[sha: after this topic's check]"  # the scheduled run's follow-up, as later runs see it


@dataclass(frozen=True)
class Job:
    """A run the person didn't start (SPEC §4.1): a topic's scheduled run. It shows no "working…", only what it
    does (its ✓ lines and cards, in the topic); its wakeup's report and its schedule decide what of the check
    reaches the chat (`background.finish`)."""

    topic: int


@dataclass
class CacheStats:
    """How much of each model call's prompt the model server had cached, by kind of call (SPEC §3.2.35-38):
    a run's first call (where a switch of person or topic costs), its later steps, a wakeup's first call and later
    steps, and the title question. Since the agent started; every call is logged too."""

    # kind → [calls, prompt tokens, cached tokens, ms reading the prompt]
    calls: dict[str, list[float]] = field(default_factory=dict)

    def add(self, kind: str, prompt: int, cached: int, read_ms: float = 0) -> None:
        c = self.calls.setdefault(kind, [0, 0, 0, 0.0])
        c[0], c[1], c[2], c[3] = c[0] + 1, c[1] + max(prompt, 0), c[2] + max(cached, 0), c[3] + max(read_ms, 0)
        rate = round(100 * cached / prompt) if prompt > 0 else 0
        log.info(
            "cache %s: %d of %d prompt tokens cached (%d%%), %d read in %.1f s",
            kind,
            cached,
            prompt,
            rate,
            max(prompt - cached, 0),
            read_ms / 1000,
        )

    def summary(self) -> dict[str, dict[str, int]]:
        return {
            k: {
                "calls": int(n),
                "prompt": int(p),
                "cached": int(c),
                "rate": round(100 * c / p) if p else 0,
                "read_ms": round(ms / n) if n else 0,  # the average time reading the prompt
            }
            for k, (n, p, c, ms) in self.calls.items()
        }


ITEM = (
    "[sha: one item of a for_each. Do only this. Reply with its result, under {chars} characters.]\n"
    "{instruction}\n\nItem: {item}"
)
DELEGATED = "[sha: a delegated sub-task. Do only this. Reply with its result, under {chars} characters.]\n{instruction}"
LAST_STEP = "[sha: last step. Reply now with what was found.]"
NONE = "NONE"  # a scheduled run's reply when the report needs no follow-up: nothing is posted
# A `for_each` whose items ended early, as its parent reads it
ITEMS_LEFT = "Stopped at item {n} of {of}: {why}. Items {n} to {of} weren't done."
SUB_LEFT = "Stopped: {why}. The sub-task wasn't finished."  # a `delegate` that ended early, as its parent reads it
WROTE = "the user sent a new message"
NO_STEPS = "the request ran out of steps"
WAKEUP = "wakeup"  # a scheduled run's sub-task (`_wakeup`)


class Interrupted(Exception):
    """The person wrote while a child ran (SPEC §3.3): the child ends, and its parent reads the message next."""


class OutOfSteps(Exception):
    """The tree's model calls are spent (SPEC §3.3.26-31)."""


OUT_OF_STEPS = "ran out of steps"
# Why an item didn't finish, as its parent reads it (`ChildResult.reason`)
ITEM_FAILED = {
    "step_limit": OUT_OF_STEPS,
    "tree_limit": NO_STEPS,
    "no_result": "no result",
    "too_long": "too long for the model's window",
    "error": "an error on the computer",
}


@dataclass
class Run:
    """One model loop (SPEC §3.3): a person's request, a topic's scheduled run, or a sub-task (a scheduled run's
    wakeup, one item of a `for_each`, a `delegate`). What kind it is and whether the person is there are its state's
    (`ctx.task.kind`, `attended`)."""

    account: Account
    ctx: ToolContext
    prompt: context.Prompt
    tools: list[dict]
    store: results.Store  # where its results are kept whole (a sub-task's: its parent's)
    record: Callable[[dict], Awaitable[None]]  # a record of the run: to the transcript and its full record, live
    called: bool = False  # its first model call was made
    parent: Run | None = None  # a sub-task: the run it's part of
    depth: int = 0  # sub-tasks above it: 0 for a request or scheduled run (`scopes.MAX_DEPTH`)
    sub: dict | None = None  # a sub-task's place among the others ({"n", "of", "item"}; a `delegate`'s: "name" too)
    calls: int = 0  # its model calls so far: its steps
    bar: dict = field(default_factory=dict)  # its prompt at its latest call, for the context bar (SPEC §7.4)
    line: str = ""  # its `for_each` or `delegate` call's line in the chat, while that call runs: its sub-tasks'
    # lines go under it
    line_end: str = ""  # what that line says at the end, when its sub-tasks stopped early
    wakeup: bool = False  # a wakeup, or a sub-task under one

    @property
    def names(self) -> set[str]:
        """The tools it was given: no other runs for it."""
        return {str((t.get("function") or {}).get("name", "")) for t in self.tools}

    @property
    def kind(self) -> str:
        return self.ctx.task.kind

    @property
    def quiet(self) -> bool:
        """Nobody is there (a scheduled run and its sub-tasks): no "working…", no skill lines in the chat."""
        return not self.ctx.task.attended


class _Counted:
    """The approvals' output, counted as "the person heard from this task" (so no stray "…" follows)."""

    def __init__(self, agent: Agent) -> None:
        self.agent = agent

    async def card(self, account: Account, card: dict) -> None:
        self.agent.last_activity = time.monotonic()
        self.agent.session(account).sent += 1
        await self.agent.out.card(account, card)
        self.agent.run_waits(account, "card")  # waiting for the person now, not working (SPEC §3.3)

    async def state(self, account: Account, approval_id: str, state: str, topic: int = 0) -> None:
        await self.agent.out.state(account, approval_id, state, topic)
        self.agent.run_waits(account, "")  # answered: working again

    async def text(self, account: Account, text: str) -> None:
        self.agent.session(account).sent += 1
        await self.agent.out.text(account, text)


class _Pausing:
    """The approvals, for a task: while a card waits for the person, the model is free for others (SPEC §3.3)."""

    def __init__(self, approvals: Approvals, llm, who: str) -> None:
        self._approvals, self._llm, self._who = approvals, llm, who
        self.answered = 0  # cards the person answered in this tree (a check's message then shows, SPEC §4.1)

    async def ask(self, *args, **kw):
        async with self._llm.paused(self._who):
            decision = await self._approvals.ask(*args, **kw)
        self.answered += 1
        return decision

    def __getattr__(self, name):
        return getattr(self._approvals, name)


class Agent:
    def __init__(
        self, config: Config, accounts: Accounts, llm: Model, registry: Registry, out: AgentOut, browser=None
    ) -> None:
        self.config = config
        self.accounts = accounts
        self.llm = llm
        self.registry = registry
        self.out = out
        self.browser = browser
        self.approvals = Approvals(_Counted(self))
        self.sessions: dict[str, Session] = defaultdict(Session)  # each person's live state, by address
        self.last_activity = time.monotonic()  # a message in or out, a card: `sha install --when-idle` waits on it
        self.last_input = time.time()  # the household's last message or card answer: background checks wait on it
        self.cache = CacheStats()  # the model server's cache hits, by kind of call (SPEC §3.2)
        self.scale = 1.0  # real prompt tokens per estimated one, from the server's latest count (context.Prompt)
        self.browser_actions = actions.Browser(self)  # Settings → Your browser, and the chat commands for it

    def _turn(self, account: Account):
        """The model for this person's whole task (llm.turn)."""
        return self.llm.turn(account.address)

    async def announce_cut(self, account: Account, topic: int, window: int = 0) -> None:
        """Before a run in a topic: hide its older turns if they outgrew their budget (`context.fit_topic`: once,
        deep, kept on the topic), and tell the person when more of it left the model's view than they were told,
        once per new cut (SPEC §4.1.29-34)."""
        cut = context.fit_topic(account, topic, window)
        await self._say_cut(account, topic, cut)

    async def _say_cut(self, account: Account, topic: int, cut: int) -> None:
        entry = topics.get(account, topic)
        if entry is None or cut <= int(entry.get("cut", 0)):
            return
        topics.update(account, topic, lambda e: {**e, "cut": cut}, quiet=True)
        await self.out.note(account, messages.CUT_NOTE)

    def session(self, account: Account) -> Session:
        return self.sessions[account.address]

    def state(self, address: str) -> State:
        """One person's state, the one source for every "is it busy?" question (SPEC §3.3)."""
        live = self.sessions.get(address)
        if live is None or live.task is None:
            return State("idle")
        return State("check" if live.wake else "request", self.approvals.pending_for(address) is not None)

    @property
    def running(self) -> dict[str, asyncio.Future]:
        """The people's requests running now, by account address (a background check isn't one)."""
        return {a: s.task for a, s in self.sessions.items() if s.task is not None and self.state(a).kind == "request"}

    def busy(self) -> bool:
        """The model is at work for someone (a request or a check), not waiting on a card: one waiting for the
        person, maybe for days, leaves the model free."""
        return any(self.state(a).model_busy for a in self.sessions)

    def working(self) -> bool:
        """A task runs for someone: a request or a check, waiting on a card or not."""
        return any(self.state(a).kind != "idle" for a in list(self.sessions))

    def idle(self, now: float | None = None) -> bool:
        """Nobody typed or answered a card for background.IDLE_AFTER seconds (SPEC §3.4.86-90)."""
        return (time.time() if now is None else now) - self.last_input >= background.IDLE_AFTER

    def _input(self) -> None:
        """The person's input: it resets the idle time (a background check never does)."""
        self.last_activity = time.monotonic()
        self.last_input = time.time()

    # ---- outbound

    async def send(
        self,
        account: Account,
        text: str,
        image: Image | None = None,
        run: str = "",
    ) -> None:
        """`run`: the request it ends (SPEC §7.4). Quick replies the model listed go with it as
        buttons, out of its text (SPEC §7.4.30-33)."""
        self.last_activity = time.monotonic()
        self.session(account).sent += 1
        text, replies = messages.split_replies(text)
        account.transcript(
            {"kind": "out", "text": text, "image": bool(image), **({"replies": replies} if replies else {})}
        )
        await self.out.message(account, text[:20_000], image, run, replies)

    # ---- inbound

    async def inbound(self, account: Account, text: str, image: Image | None = None, topic: int = 0) -> None:
        """A message the person typed in `topic`, maybe with a photo (already shown on their devices by the
        channel, which chose the topic: the one open in their app, or a new one, SPEC §4.1.23-24)."""
        topic = topic or topics.new(account, first=account.seq)  # every message belongs to a topic (SPEC §4.1)
        token = topics.TOPIC.set(topic)  # what's said straight back (help, stopped) goes in that topic
        try:
            await self._inbound(account, text, image, topic)
        finally:
            topics.TOPIC.reset(token)

    async def _inbound(self, account: Account, text: str, image: Image | None, topic: int) -> None:
        text = text.strip()
        self._input()
        # A topic checking on its own goes on (2026-11-30: "a bg task shouldn't stop when a message comes"): the
        # message waits for it, as for any run in another topic, and runs right after (`_start`). Only Stop or
        # "stop" in its topic stops it.
        self.llm.wrote(account.address)  # their cache slot is the newest to keep (SPEC §3.2)
        account.transcript({"kind": "user", "text": text, "image": bool(image)})
        if image is not None:
            # A photo is never a command: it goes to the running task, or starts one (SPEC §6.5).
            self.session(account).photos.append(image)
            text = text or PHOTO_ONLY
            self._cancel_card(account, topic)
            await self._start(account, text, topic)
            return
        command = text.lower().rstrip(".!")

        if command in STOP_WORDS:
            await self.stop_topic(account, topic)
            return
        self._cancel_card(account, topic)
        if command == "help":
            await self.send(account, messages.HELP.format(source=self.config.source_url))
            return
        if not text:
            return
        await self._start(account, text, topic)

    async def _start(self, account: Account, text: str, topic: int) -> None:
        if topic:
            topics.touch(account, topic)
            if not self.session(account).wake or self.session(account).topic != topic:
                topics.answered(account, topic)  # it no longer waits on them
                background.resume(account, topic)
        live = self.session(account)
        if live.task is not None:
            if live.topic == topic and not live.wake:
                live.inbox.append(text)  # the running task reads it; the topic shows its run already
            else:
                live.queue.append((topic, text))  # another topic: it runs next (SPEC §3.3.15-20)
                await self._waiting_frame(account)
            return
        live.topic, live.wake = topic, False
        live.task = asyncio.create_task(self.run(account, text, topic))

    async def approval_reply(
        self,
        account: Account,
        approval_id: str,
        decision: str,
        values: list | None = None,
        note: str = "",
        always: bool = False,
    ) -> None:
        account.transcript({"kind": "approval_reply", "id": approval_id, "decision": decision})
        self._input()
        await self.approvals.answer(account, approval_id, decision, values, note, always)

    def _cancel_card(self, account: Account, topic: int) -> None:
        """A message in the topic whose card is open cancels the card; one in another topic leaves it (SPEC §4.1)."""
        if self.runs_in(account, topic):
            self.approvals.cancel_for_message(account)

    async def stop_topic(self, account: Account, topic: int) -> None:
        """ "stop" typed in a topic stops that topic only: its run, or its message waiting to run."""
        if self.runs_in(account, topic):
            await self.stop(account)
            return
        live = self.session(account)
        live.queue = [(n, t) for n, t in live.queue if n != topic]
        await self.send(account, messages.NOTHING_TO_STOP)

    async def halt_all(self, why: str) -> None:
        """Stop everything that runs, for everyone (wrong-version mode, SPEC §3.9): a person's request says `why`
        in its topic, a topic's own wakeup stops quietly. What waited behind them goes too."""
        for account in self.accounts.all():
            if not self.is_running(account):
                continue
            try:
                if self.session(account).wake:
                    await self.stop(account, quiet=True)
                else:
                    await self.stop(account, said=why)
            except Exception:
                logs.failed(log, "stopping a task failed")

    async def stop(self, account: Account, quiet: bool = False, topic: int = 0, said: str = "") -> None:
        """Cancel the running task. `quiet`: say nothing, and wait for it to wind down (Clear history, §3.8.10-15).
        `said`: the words instead of "Stopped.".
        `topic`: the one the app's Stop was pressed in. What's said goes in the stopped run's topic, else that one,
        never outside a topic (seen 2026-11-29: Stop's "Stopped." made an "Untitled" topic)."""
        live = self.session(account)
        task = live.task
        where = topics.TOPIC.get() or (live.topic if task is not None else 0) or topic
        # A scheduled run before its report was posted: its next planned time is said (SPEC §4.1.20)
        scheduled = task is not None and live.wake and not live.posted
        queued = bool(live.queue)
        live.reset()  # what was waiting for the task goes too: nothing of it reaches a later one
        if queued:
            await self._waiting_frame(account)
        if task is not None:
            task.cancel()
            if quiet or scheduled:  # wound down: a scheduled run has moved its next time by then
                await asyncio.wait({task}, timeout=10)
            if quiet:
                return
        if quiet or not where:
            return
        stopped = self.check_stopped(account, where) if scheduled else messages.STOPPED
        token = topics.TOPIC.set(where)
        try:
            await self.send(account, said or (stopped if task is not None else messages.NOTHING_TO_STOP))
        finally:
            topics.TOPIC.reset(token)

    # ---- tasks

    def is_running(self, account: Account) -> bool:
        """A request or a check runs for this person (waiting on a card or not)."""
        return self.state(account.address).kind != "idle"

    def runs_in(self, account: Account, topic: int) -> bool:
        """A request or wakeup runs for this person in that topic."""
        return self.is_running(account) and self.session(account).topic == topic

    # ---- the run of a topic, on the topic (SPEC §3.3 "Run state"): the one source of what the app shows

    def run_mark(self, account: Account, topic: int, run: dict | None) -> None:
        """Set the topic's `run` ({"task", "by", "since", "waits", "sub"}), or remove it (None)."""
        if topic:
            topics.update(
                account,
                topic,
                lambda e: {**{k: v for k, v in e.items() if k != "run"}, **({"run": run} if run else {})},
            )

    def run_change(self, account: Account, topic: int, **changes) -> None:
        """Change fields of the topic's run while it works; a None value removes the field."""

        def fn(e: dict) -> dict:
            if not e.get("run"):
                return e
            run = {**e["run"], **changes}
            return {**e, "run": {k: v for k, v in run.items() if v is not None}}

        if topic:
            topics.update(account, topic, fn)

    def run_waits(self, account: Account, waits: str) -> None:
        """What the running run of this person waits for: "" (nothing: it works), "card" or "model"."""
        live = self.session(account)
        if live.task is not None:
            self.run_change(account, live.topic, waits=waits)

    def check_stopped(self, account: Account, topic: int, restarted: bool = False) -> str:
        """What a topic says when its scheduled run stopped before it ended: with its next planned time, which
        `background.interrupted` moved past now (SPEC §4.1.20)."""
        nxt = background.interrupted(account, topic)
        when = background.next_words(nxt, dates.tz(self.config.timezone)) if nxt else ""
        return messages.check_stopped(when, restarted)

    async def recover(self, account: Account) -> int:
        """At start: no run works. Each topic's `run` left by a process that ended goes, and the topic says the run
        didn't complete (SPEC §3.3): a scheduled one with its next planned time. How many there were."""
        left = [e for e in topics.all_topics(account) if e.get("run")]
        for e in left:
            n = e["n"]
            self.run_mark(account, n, None)
            # A check whose report was posted: only its follow-up was lost, and its schedule stays as it is
            check = e["run"].get("by") == "schedule" and not e["run"].get("posted")
            said = self.check_stopped(account, n, True) if check else messages.RUN_LOST
            await self.say_in(account, n, said)
        return len(left)

    async def say_in(self, account: Account, topic: int, text: str) -> None:
        token = topics.TOPIC.set(topic)
        try:
            await self.send(account, text)
        finally:
            topics.TOPIC.reset(token)

    async def warm(self) -> None:
        """Load the chosen model and read the fixed start of every request (the system prompt and the tool
        definitions) once, so the first message after a start or a model change doesn't wait for it (§3.2)."""
        msgs = [{"role": "system", "content": context.system_prompt(self.llm.model)}, {"role": "user", "content": "."}]
        try:
            await self.llm.chat(msgs, self.registry.specs(), max_tokens=1)
            log.info("model %s ready", self.llm.model)
        except Exception as e:
            log.warning("warming the model failed: %s", e)

    async def start_wake(self, account: Account, n: int, text: str) -> None:
        """Topic n wakes up on its own, while the household is idle or on Run now (SPEC §4.1): it runs in the topic,
        fresh (its schedule alone, none of its turns), as this account."""
        live = self.session(account)
        if live.task is not None:
            return
        live.topic, live.wake = n, True
        account.transcript({"kind": "wake", "topic": n})
        live.task = asyncio.create_task(self.run(account, text, n, Job(n)))

    async def run(self, account: Account, text: str, topic: int = 0, job: Job | None = None) -> None:
        try:
            await self._run(account, text, topic, job)
        finally:
            live = self.session(account)
            live.task, live.topic, live.wake, live.posted = None, 0, False, False
            await self.note_page(account)

    # ---- the person's browser (SPEC §3.4.64-69: it keeps everything in its own profile)

    async def note_page(self, account: Account) -> None:
        """After a task: note the page that's open, where a new, blank window picks up."""
        session = self.browser.open_session(account.id) if self.browser is not None else None
        if session is None:
            return
        try:
            await signins.remember_page(account, session)
        except Exception:
            log.warning("couldn't note the browser's page")

    async def _run(self, account: Account, text: str, topic: int, job: Job | None = None) -> None:
        live = self.session(account)
        while True:
            token = topics.TOPIC.set(topic or None)
            try:
                await self._request(account, text, topic, "scheduled" if job else "request")
            finally:
                topics.TOPIC.reset(token)
            job, live.wake, live.posted = None, False, False  # a follow-up is the person's own message
            # Messages to this topic that came in after the task's last model call: one follow-up for all of them;
            # then each other topic the person wrote in meanwhile, in order.
            pending, live.inbox = live.inbox, []
            if pending:
                text = "\n\n".join(pending)
                continue
            if not live.queue:
                break
            topic, text = live.queue.pop(0)
            live.inbox = [t for n, t in live.queue if n == topic]
            live.queue = [(n, t) for n, t in live.queue if n != topic]
            live.topic = topic
            await self._waiting_frame(account)

    def waits(self, account: Account) -> list[dict]:
        """The topics whose message waits for another topic's run to end (SPEC §3.3.15-20): the app
        says so in each, with the topic it's behind (waiting on the person's answer there, or still working)."""
        live = self.sessions.get(account.address)
        if live is None or live.task is None:
            return []
        seen = dict.fromkeys(n for n, _ in live.queue if n != live.topic)
        return [{"topic": n, "behind": live.topic} for n in seen]

    async def _waiting_frame(self, account: Account) -> None:
        try:
            await self.out.waiting(account, self.waits(account))
        except Exception:
            log.warning("couldn't send a waiting message")

    def queued(self, account: Account) -> bool:
        """Its task waits for the model while another person's runs (SPEC §3.3): the app says so."""
        return self.llm.queued(account.address)

    async def _request(
        self, account: Account, text: str, topic: int, kind: str = "request"
    ) -> tuple[scopes.ChildResult, scopes.TaskState | None]:
        # The task's records in the transcript carry its id, so a message's details can be found (SPEC §3.8).
        token = TASK.set(secrets.token_hex(6))
        try:
            return await self._request_body(account, text, topic, kind)
        finally:
            TASK.reset(token)

    async def _request_body(
        self, account: Account, text: str, topic: int, kind: str = "request"
    ) -> tuple[scopes.ChildResult, scopes.TaskState | None]:
        """One request or scheduled run (`kind`), from its first model call to what's kept of it. Its result, the
        same shape for each (`scopes.ChildResult`), and its state. A scheduled run's `text` is its wakeup's brief."""
        sent_before = self.session(account).sent
        wake = quiet = kind == "scheduled"  # quiet: no "working…"; its ✓ lines and cards still show
        record: list[str] = []  # what it changed, kept with its answer (SPEC §4.2.25-29)
        steps: list[dict] = []  # its thinking and tool calls, kept with its answer too (SPEC §4.2.25-29)
        notes: list[str] = []  # what its model kept at each cut and at the step limit (SPEC §4.2.15-19)
        check: dict = {}  # a scheduled run's check, once its report is posted (`_wakeup`)
        runs: list[Run] = []  # the run, once it started
        # The topic's run, from now to its end (SPEC §3.3 "Run state"): what the app shows, Stop included
        by = "schedule" if wake else "user"
        self.run_mark(account, topic, {"task": TASK.get() or "", "by": by, "since": int(time.time()), "waits": ""})
        # The model is this person's for the whole task, its title and summary included: its cache stays theirs
        # (SPEC §3.3.15-20). Waiting for the turn shows as "finishing someone else's request".
        turn = self._turn(account)
        try:
            entering = asyncio.ensure_future(turn.__aenter__())
            await asyncio.sleep(0)
            if not entering.done() and self.queued(account):
                self.run_change(account, topic, waits="model")
            await entering
            self.run_change(account, topic, waits="")
        except BaseException:
            self.run_mark(account, topic, None)
            raise
        try:
            try:
                answer, text = await self.solve(
                    account, text, kind, topic, record, check if wake else None, steps, notes, runs
                )
            except asyncio.CancelledError:
                self.run_mark(account, topic, None)
                account.transcript({"kind": "stopped"})
                if wake:
                    if not check:  # before its report: the check ended early (after it, the report stands)
                        background.interrupted(account, topic)
                    if own := record[check.get("record_at", 0) :]:
                        context.record_turn(account, topic, AFTER_CHECK, messages.STOPPED, own, steps, notes)
                else:  # what it did before it stopped stays known (seen: a fact saved twice more)
                    context.record_turn(account, topic, text, messages.STOPPED, record, steps, notes)
                raise
            except ModelFailed as e:
                log.error("model failed to load: %s", e)
                answer, ended = messages.MODEL_FAILED, "model_failed"
            except ModelUnavailable as e:
                log.error("model unavailable: %s", e)
                answer, ended = messages.MODEL_DOWN, "model_down"
            except context.TooLong as e:  # the window, not the model: said as what it is (SPEC §3.3)
                log.error("the prompt doesn't fit the model's window: %s", e)
                answer, ended = messages.TOO_LONG, "too_long"
            except Exception:
                logs.failed(log, "task failed")
                answer, ended = messages.FAILED, "failed"
            else:
                ended = (
                    "step_limit"
                    if answer.startswith(messages.TOO_MANY_STEPS)
                    else "tree_limit"
                    if answer.startswith(messages.TREE_LIMIT)
                    else ""
                )
            # It didn't finish: the reason is `ended` (Stop raises CancelledError above)
            why = {"ended": ended} if ended else {}
            state = runs[0].ctx.task if runs else None
            typed = state.secrets if state is not None else []
            how = scopes.ERROR if ended else scopes.OK
            if not answer.strip() and not wake:
                # After "✅ Save" there may be nothing to add; if they've heard nothing at all, say something
                # (its ✓ lines are something).
                answer = "" if self.session(account).sent > sent_before or record else "…"
            self.run_mark(account, topic, None)  # ended: before the answer, so no refresh can land after it
            asked = text
            done = scopes.result(how, answer, ended, record, typed)
            if wake:
                if not check:  # the wakeup didn't end (the model down, an error): a check that didn't finish
                    done = scopes.result(scopes.ERROR, "", ended or "no_report", record, typed)
                    await self._post_check(account, topic, done, check, record)
                return await self._followed(account, topic, answer, text, check, record, steps, notes, why), state
            if answer or record:
                run = "" if quiet else TASK.get() or ""
                await self.send(account, answer, run=run)
            answer = messages.split_replies(answer)[0]  # the buttons aren't part of what was said
            account.transcript({"kind": "answer", "text": answer, **why})
            context.record_turn(account, topic, asked, answer, record, steps, notes)
            session = self.session(account)
            if topic and session.last_tokens and session.last_prompt:
                parts = context.prompt_parts(
                    session.last_prompt, session.last_task_len, self.registry.specs(), session.last_tokens
                )
                window = await self.llm.context_tokens(self.config.context_tokens)
                topics.set_prompt(account, topic, parts, window, session.last_cache)
            # The task's last request, still cached in the person's slot: the topic's title and memory entry are
            # asked at its end, so they cost only their own words (SPEC §3.2.35-38, §5.4, §7.4).
            prompt, self.session(account).last_prompt = self.session(account).last_prompt, None
            if answer and topic:
                await self._topic(account, topic, answer, prompt, text, waits=not ended)
            return done, state
        finally:
            self.run_mark(account, topic, None)  # whatever ended it
            if steps:  # its record's numbers, kept for a device that wasn't there live (SPEC §7.4.37)
                own = [s["kind"] for s in steps]
                with contextlib.suppress(Exception):
                    await self.out.steps(account, counts=(own.count("model"), own.count("tool")))
            if topic:
                results.prune(account, topic)  # a wakeup that told nothing keeps no turn, but stored results
                if runs:  # what the topic was shown, opened and allowed, for its next run (stopped or not)
                    grants.save(account, topic, runs[0].ctx.task.grants)
            await turn.__aexit__(None, None, None)

    async def _topic(
        self,
        account: Account,
        topic: int,
        answer: str,
        prompt: list[dict] | None,
        asked: str = "",
        waits: bool = True,
    ) -> None:
        """Name the topic and write its memory entry, what the model will know of it once its messages leave the
        context (§5.4); `waits`: whether the model may say its answer waits for the person's reply (the topic then
        shows under Needs input, SPEC §4.1). A check's waiting is its report's question.

        Asked at the end of the task's own last request, so the model server's cached prompt still matches and
        it costs only the new words; the question and the reply are never part of the conversation."""
        if prompt is None:
            return
        asked = asked.split("\n\n", 1)[0]  # the message that started the task, not later notes
        request = after_task(prompt, answer, titles.ask(asked))
        try:
            reply = await self.llm.chat(
                request, self.registry.specs(), max_tokens=500, who=account.address, thinking=False
            )
        except (ModelUnavailable, ContextOverflow):
            return
        self.cache.add("title", reply.prompt_tokens, reply.cached_tokens, reply.timings.get("prompt_ms", 0))
        found = titles.parse("" if reply.calls else reply.content or "")  # a reply that calls a tool is no title
        named = (topics.get(account, topic) or {}).get("named")  # the person named it: the model doesn't rename it
        entry = (
            topics.set_title(account, topic, found.title) if found.title and not named else topics.get(account, topic)
        )
        title = (entry or {}).get("title", "")
        memory = found.memory if found.memory is not None else context.topic_memory(account, topic)
        context.save_topic(account, topic, title, memory)
        if waits and found.waiting:
            topics.wait_on_person(account, topic, answer)

    async def solve(
        self,
        account: Account,
        text: str,
        kind: str = "request",
        topic: int = 0,
        kept: list[str] | None = None,
        check: dict | None = None,
        steps: list[dict] | None = None,
        notes: list[str] | None = None,
        out: list[Run] | None = None,
    ) -> tuple[str, str]:
        """Returns the answer and everything the person said during the task.
        `kind`: request or scheduled; a scheduled run is quiet, and the person's messages wait for a run of their
        own (SPEC §3.3.20). It first runs its wakeup (`_wakeup`, `text` its brief), whose report is posted
        (`_post_check`), then reads the report with the topic's turns, for follow-up work. `kept`: filled with what it
        changes, one line each (SPEC §4.2.25-29), kept by the caller even if it stops. `check`: a scheduled run's,
        filled once its report is posted. `topic`: the topic it works in:
        its turns are in view, and its grants hold (SPEC §4.1, §5.3).
        `steps`: filled with its model calls and tool calls, as later requests in the topic see them (SPEC §4
        "Request details"). `notes`: filled with what its model kept at each cut and at the step limit (SPEC §4
        "Notes"). `out`: given the run once it started."""
        quiet = kind == "scheduled"

        first: dict = {"role": "user", "content": text}
        photos_sent: list[Image] = []  # the task's photos, in order: a tool can save one (drive_create)

        def take_photos(message: dict) -> None:
            """Attach the person's waiting photos to a message for the model (the vision model reads them)."""
            nonlocal text
            photos, self.session(account).photos = self.session(account).photos, []
            if not photos:
                return
            photos_sent.extend(photos)
            text = text + " [photo]" * len(photos)
            message["content"] = with_images(message["content"], photos)

        take_photos(first)

        steps_shown = False

        async def record(entry: dict, sub: dict | None = None) -> None:
            """The task's transcript: what the person typed on a sign-in card never shows (SPEC §5.8). Each record
            also goes to the app as it happens, for the run's full record (SPEC §7.4.37-39), a background check's
            too. `sub`: it's of one item of a `for_each` ({"n", "of", "item"}): nested under that call in the
            record, and not among the steps later requests see (the item's result is)."""
            nonlocal steps_shown
            entry = redacted({**entry, **({"sub": sub} if sub else {})}, run.ctx.task.secrets)
            account.transcript(entry)
            if steps is not None and not sub and (step := turn_step(entry)):
                steps.append(step)
            if not steps_shown:
                steps_shown = True
                await self.out.steps(account, check=quiet)
            await self.out.step(account, entry)

        tools = self.registry.specs()
        window = await self.llm.context_tokens(self.config.context_tokens)
        if topic:
            await self.announce_cut(account, topic, window)

        def opening(start: list[dict]) -> list[dict]:
            """The prompt as the run starts (SPEC §4): built here, and again only when a cut hides turns."""
            return context.build(
                account,
                start,
                self.config.timezone,
                self.config.household_name,
                topic=topic,
                model=self.llm.model,
                window=window,
            )

        def shrink(budget: int) -> bool:
            """A cut that stubs aren't enough for: hide the topic's older turns too (kept on the topic)."""
            return context.shrink_topic(account, topic, budget)

        prompt = context.Prompt(
            opening,
            [first],
            window,
            tool_tokens=int(len(json.dumps(tools, ensure_ascii=False)) / context.CHARS_PER_TOKEN),
            scale=self.scale,
            shrink=shrink if topic else None,
            notes=notes if notes is not None else [],
        )
        live = self.session(account)
        given: dict = {"root": kind, "topic": topic, "record": kept if kept is not None else [], "photos": photos_sent}
        # One budget for everything under it, at every depth (SPEC §3.3.26-31): its own steps and one full for_each
        given.update(budget=scopes.Budget(each.tree_calls(self.config.max_model_calls)))
        if not quiet:  # the person may write to it: anything under it ends for their message (`_model`)
            given.update(message=lambda: bool(live.inbox))
        run = self._spawn(kind, account, prompt, record, **given)
        ctx = run.ctx
        if out is not None:
            out.append(run)
        # A link the person sent is theirs, not the model's. A scheduled run's text is its schedule and its
        # wakeup's words: neither shows an address (SPEC §5.2.27); both have what the topic was shown, the
        # addresses its schedule's card or the person approved among them (`_spawn`).
        if not quiet:
            addresses.remember(ctx.task.seen_urls, text)
        if kind == "scheduled":  # its wakeup first; its first message is the wakeup's report (SPEC §4.1)
            done, n = await self._wakeup(run, text)
            if done.ok:
                first["content"] = background.scheduled_prompt(done.report, n)
            # Nothing sent yet: the prompt is still being built, with the topic's turns from before this check
            prompt.opening = prompt.open(prompt.task[:1])
            answered = getattr(ctx.approvals, "answered", 0) > 0
            await self._post_check(
                account, topic, done, check if check is not None else {}, run.ctx.task.record, answered
            )
            if check is None or check["skip"]:
                return "", text

        unsent = False  # the model's last reply wasn't sent: the person wrote again (SPEC §3.3)
        for _ in range(self.config.max_model_calls):
            if ctx.task.budget.left <= 0:  # its sub-tasks spent what the tree had
                break
            extras, self.session(account).inbox = (
                ([], self.session(account).inbox)
                if quiet
                else (
                    self.session(account).inbox,
                    [],
                )
            )
            for extra in extras:
                said = NEW_MESSAGE.format(text=extra)
                prompt.add({"role": "user", "content": f"{UNSENT}\n\n{said}" if unsent else said})
                unsent = False
                addresses.remember(ctx.task.seen_urls, extra)
                text = f"{text}\n\n{extra}"
                take_photos(prompt.task[-1])
            if not run.called:  # what the model is given, for the run's full record (SPEC §7.4)
                names = [str((t.get("function") or {}).get("name", "")) for t in tools if isinstance(t, dict)]
                await record(context.prompt_record(prompt.messages(), len(prompt.task), names))
            reply, msgs = await self._model(run)
            self.session(account).last_tokens = reply.prompt_tokens
            self.session(account).last_prompt = msgs  # the title is asked at its end (SPEC §4.1, §7.4)
            self.session(account).last_task_len = len(msgs) - len(prompt.opening) + 1
            numbers = call_numbers(reply)  # `live` is the session here
            self.session(account).last_cache = {k: numbers[k] for k in ("cached", "new")}
            if not reply.tool_calls:
                answer = reply.content or ""
                if not quiet and self.session(account).inbox:
                    # They wrote after the model's last call: one more call, so the answer covers it too
                    # (SPEC §3.3), rather than a separate request after this one.
                    prompt.add({"role": "assistant", "content": answer})
                    unsent = True
                    continue
                if await self._claim_check(run, answer):
                    continue
                return answer, text
            # Words with a tool call are said to the person, and the work goes on (2026-11-30): talking no longer
            # means ending the task, so the model has no reason to stop and announce a plan. Not in a wakeup.
            said = messages.split_replies(reply.content or "")[0].strip()
            if said and not quiet:
                await self.send(account, said)
            await self._tools(run, reply)
        # What it found goes on to the next request (SPEC §3.3): asked at the end of its own prompt
        spent = ctx.task.budget.left <= 0  # its sub-tasks used the tree's steps
        if not quiet and not spent and (noted := await self._notes(run, context.AT_LIMIT)):
            prompt.notes.append(noted)
        return out_of_steps(ctx.task.record, spent), text

    def _spawn(
        self,
        kind: str,
        account: Account,
        prompt: context.Prompt,
        write: Callable[..., Awaitable[None]],
        *,
        parent: Run | None = None,
        sub: dict | None = None,
        **given,
    ) -> Run:
        """Start a run (SPEC §3.3.21-25): the one place a run's state, its tools' context and
        the run itself are made. Its state comes from the table (`scopes.spawn`): a request or a scheduled run gets
        the owners' objects (the browser's page, the topic's grants); a sub-task what the table says of the run it's
        under (`parent`). `given`: what it starts with. A run above `scopes.MAX_DEPTH` may start sub-tasks."""
        if parent is None:
            # The browser is reached only through this account's own context (SPEC §3.4).
            browser = self.browser.for_account(account.id) if self.browser else None
            approvals = _Pausing(self.approvals, self.llm, account.address)  # a card frees the model meanwhile
            topic = given.get("topic", 0)
            store = results.Store(account, topic)

            async def send(message: str, image: Image | None = None) -> None:
                await self.send(account, message, image)

        else:
            browser, approvals, send = parent.ctx.browser, parent.ctx.approvals, parent.ctx.send
            store = parent.store
        if parent is not None:
            state = scopes.spawn(kind, parent.ctx.task, **given)
        else:
            page = getattr(browser, "page", None)  # the browser's own (SPEC §3.3): the same in every run
            # The topic's own, kept from run to run (grants.py): a scheduled run has what the topic was shown and
            # allowed
            held = grants.load(account, topic)
            schedule = (topics.get(account, topic) or {}).get("schedule") if topic else None
            addresses.remember(held.seen_urls, " ".join((schedule or {}).get("addresses") or []))  # SPEC §4.1.55
            state = scopes.spawn(kind, page=page, grants=held, **given)
        ctx = ToolContext(account, approvals, self.config, state, browser, send)
        depth = parent.depth + 1 if parent is not None else 0
        wakeup = kind == WAKEUP or (parent is not None and parent.wakeup)
        tools = self.tool_list(kind, depth, wakeup)
        run = Run(account, ctx, prompt, tools, store, write, parent=parent, sub=sub, depth=depth, wakeup=wakeup)
        if depth < scopes.MAX_DEPTH:  # sub-tasks nest two deep (tools/each.py)

            async def items(given: list[str], instruction: str) -> ToolResult:
                """`for_each`: each item a sub-task, one after another, then one result for all."""
                return await self._each(run, given, instruction)

            async def one(instruction: str) -> ToolResult:
                """`delegate`: one sub-task, then its result."""
                return await self._delegate(run, instruction)

            ctx.each, ctx.delegate = items, one
        return run

    def tool_list(self, kind: str, depth: int = 0, wakeup: bool = False) -> list[dict]:
        """A run's tools (SPEC §4.2): one list for a request and a scheduled run; a run of another kind has none it
        could only fail with. `report` only in a wakeup, at the end; no `create_scheduled_topic` in a wakeup or
        under it; no `for_each` or `delegate` at the depth limit."""
        without = ["create_scheduled_topic"] if wakeup else []
        if depth >= scopes.MAX_DEPTH:
            without += [each.NAME, each.DELEGATE]
        return self.registry.specs(without, [background.REPORT] if kind == WAKEUP else [])

    # ---- the steps every run shares (SPEC §3.3, §4)

    async def _model(self, run: Run) -> tuple[Reply, list[dict]]:
        """One model call of a run, and the request it was given. The prompt fits by `_admit`; a prompt the server
        refuses as too long (its estimate was low, the window smaller than thought) has its counts corrected, its
        latest step admitted again by them, and is sent one more time; refused again, `context.TooLong`. Never
        "model down"."""
        prompt, tree = run.prompt, run.ctx.task.tree
        # What comes from above, read here, at any depth (SPEC §3.3): the person's message ends a child, so its
        # parent reads it next (the parent's own loop takes it in); and the tree's budget.
        if run.parent is not None and tree.message():
            raise Interrupted
        if tree.budget.left <= 0:
            raise OutOfSteps
        prompt.window = await self.llm.context_tokens(self.config.context_tokens)
        try:
            msgs = prompt.messages()
            reply = await self.llm.chat(msgs, run.tools, who=run.account.address)
        except ContextOverflow as e:
            log.warning("the model server refused the prompt as too long: %s", e)
            prompt.refused(e.prompt_tokens, e.window)
            await self._admit(run, again=True)
            try:
                msgs = prompt.messages()
                reply = await self.llm.chat(msgs, run.tools, who=run.account.address)
            except ContextOverflow as again:
                raise context.TooLong(str(again)) from again
        prompt.counted(reply.prompt_tokens, len(msgs))
        self.scale = prompt.scale
        kind = f"{run.kind} {'step' if run.called else 'first'}"
        run.called = True
        run.calls += 1
        tree.budget.take()
        self.cache.add(kind, reply.prompt_tokens, reply.cached_tokens, reply.timings.get("prompt_ms", 0))
        await run.record(model_record(self.llm.model, reply))
        await self._bar(run, reply, msgs)
        return reply, msgs

    async def _bar(self, run: Run, reply: Reply | None = None, msgs: list[dict] | None = None) -> None:
        """The topic's context bar, live (SPEC §7.4.40-42, §6.5 `context`): after each model call of a run
        in a topic, what its prompt holds by part, and the call's cache and speeds. An item of a `for_each` shows its
        parent's prompt, with the item's place and its own call's numbers. No reply: the parent's again, after its
        items. The harness's own questions (notes, the title) don't count: they're asked at the prompt's end."""
        main = run
        while main.parent is not None:  # the bar is the tree's top run's, whatever depth calls
            main = main.parent
        topic = main.ctx.task.topic
        if not topic:
            return
        if run.parent is None and reply is not None and msgs is not None:
            task_len = len(msgs) - len(run.prompt.opening) + 1
            main.bar = {
                "tokens": reply.prompt_tokens,
                "window": run.prompt.window,
                "parts": context.prompt_parts(msgs, task_len, run.tools, reply.prompt_tokens),
                **live.call_numbers(reply),
            }
        if not main.bar:
            return
        value = {
            "topic": topic,
            **main.bar,
            **(live.call_numbers(reply) if reply is not None else {}),
            "step": main.calls,
            "steps": self.config.max_model_calls,
            "cuts": main.ctx.task.cuts,
            **({"unnoted": main.ctx.task.unnoted} if main.ctx.task.unnoted else {}),
            "kept": main.store.count,
            "model": self.llm.model,
            **({"sub": {"n": run.sub["n"], "of": run.sub["of"]}} if run.sub and reply is not None else {}),
        }
        try:
            await self.out.context(run.account, value)
        except Exception:  # the bar is never a reason for a task to fail
            logs.failed(log, "context bar not sent")

    async def _claim_check(self, run: Run, answer: str | None) -> bool:
        """The end-of-run checks (SPEC §3.5.13-18), for any run that answers: the first that fails and hasn't spoken
        in this tree sends the draft back, once. True when it did: the run goes on. `answer` None: the draft is a
        wakeup's `report` call, in the prompt already."""
        task = run.ctx.task
        draft = checks.Draft(task, "browser_login" in self.registry.names())
        failed = next((c for c in checks.CLAIM_CHECKS if c.name not in task.checked and c.failed(draft)), None)
        if failed is None:
            return False
        task.checked.add(failed.name)
        log.info(failed.log)
        await run.record({"kind": "check", "name": failed.name})
        if answer is not None:
            run.prompt.add({"role": "assistant", "content": answer})
        run.prompt.add({"role": "user", "content": failed.retry_for(draft)})
        return True

    async def _notes(self, run: Run, question: str, step: list[dict] | None = None, found: dict | None = None) -> str:
        """Ask the model what to keep (before a cut: `context.BEFORE_CUT`; at the step limit: `AT_LIMIT`), at the
        end of the run's own prompt, which the server has cached: it costs the question and the reply (SPEC §4
        "Notes"). `step`: the new results, as stubs, before the question. Not part of the prompt; the reply is the
        notes, "" for none. A wakeup's reply that is one `report` call is notes too: `found` gets each handle it
        names, with what it found there, for the handle's stub."""
        request = [*run.prompt.messages(), *(step or []), {"role": "user", "content": question}]
        try:
            reply = await self.llm.chat(
                request,
                run.tools,
                max_tokens=context.NOTES_TOKENS,
                who=run.account.address,
                thinking=False,
            )
        except (ModelUnavailable, ContextOverflow) as e:
            log.warning("couldn't ask for notes: %s", e)
            return ""
        self.cache.add("notes", reply.prompt_tokens, reply.cached_tokens, reply.timings.get("prompt_ms", 0))
        await run.record({**model_record(self.llm.model, reply), "side": "notes"})
        # A reply that calls a tool isn't notes (seen with tool_choice "none": the call kept as "sha's notes"), except
        # a wakeup's report (2026-12-08: the one summary of the whole check was discarded)
        calls = reply.tool_calls
        if background.REPORT in run.names and len(calls) == 1 and calls[0].name == background.REPORT:
            got, _ = background.read_report(_args(calls[0].arguments), run.ctx)
            if got is None:
                return ""
            if found is not None:
                found.update({f["id"]: markers.neutralise(f["text"]) for f in got["found"] if f.get("id")})
            return context.notes_of(background.report_lines({**got, "done": "", "question": ""}))
        return "" if reply.calls else context.notes_of(reply.content)

    async def _admit(self, run: Run, step: list[dict] | None = None, read: bool = False, again: bool = False) -> None:
        """The one way a step's results enter the run's prompt (SPEC §4.2): all of them whole if they fit the
        room left; if not and a cut could make room, first the model is asked what to keep from what goes (the
        new results as stubs), the older results are cut and the notes kept; then each result whole while it fits,
        else as its stub. `again`: the server refused the prompt, so the latest step goes through by the corrected
        counts (none, when other messages came after it)."""
        prompt = run.prompt
        notes: list[dict] = []  # the notes kept after the step's results
        if again:
            step, tail = [], prompt.task[prompt.step_at + len(prompt.step) :]
            if prompt.step and all(m.get("_kind") == "notes" for m in tail):  # nothing came after it
                step, notes = prompt.step, tail
                del prompt.task[prompt.step_at :]
        step = step or []
        before, kept, done, found = prompt.tokens(), "", {}, {}
        if prompt.size(step) > prompt.room() and prompt.can_cut():
            if context.cuttable(prompt.task):
                stubs = [context.strip(context.unseen(prompt, m)) for m in step]
                kept = await self._notes(run, context.BEFORE_CUT, stubs, found)
            done = context.cut(prompt, found)
        if kept:
            prompt.notes.append(kept)
            notes.append({"role": "user", "content": context.TASK_NOTES.format(text=kept), "_kind": "notes"})
        context.admit(prompt, step, prompt.size(notes), read)
        for m in notes:
            prompt.add(m)
        if not done:
            return
        task = run.ctx.task
        task.cuts += 1  # the tree's: an item's cut counts on its parent's bar
        if done["results"] and not kept:  # the model gave no notes: cut anyway, and said (SPEC §4.2)
            task.unnoted += 1
        log.info(
            "prompt cut: %d results, turns %s, %d → %d tokens, notes %s",
            len(done["results"]),
            done["turns"],
            before,
            prompt.tokens(),
            bool(kept),
        )
        await run.record({"kind": "cut", **done, "notes": kept, "before": before, "after": prompt.tokens()})
        if done["turns"] and task.topic:
            hidden = context.fit_topic(run.account, task.topic, budget=10**12)  # as it is now
            await self._say_cut(run.account, task.topic, hidden)

    async def _tools(self, run: Run, reply: Reply) -> None:
        """Run a reply's tool calls and add them to the run's prompt: the reply, then each call's result. A result
        long enough to matter is stored whole under a handle first (tools/results.py): what a cut leaves of it
        can be read again."""
        account, ctx, prompt = run.account, run.ctx, run.prompt
        prompt.add(
            {
                "role": "assistant",
                "content": reply.content or "",
                "tool_calls": [
                    {"id": c.id, "type": "function", "function": {"name": c.name, "arguments": c.arguments}}
                    for c in reply.tool_calls
                ],
            }
        )
        step: list[dict] = []
        for call in reply.tool_calls:
            before = len(ctx.task.record)
            if call.name in run.names:
                result = await self.registry.call(call.name, call.arguments, ctx)
            else:  # a tool the run wasn't given
                result = ToolResult(f"There is no tool called {call.name}.", error=True)
            text = result.text or "(no output)"
            handle = result.handle or run.store.put(
                call.name, _short(call.arguments), text, [] if result.error else result.outside
            )
            did = action_lines(ctx.task.record[before:])
            line, run.line = run.line, ""  # a for_each's or delegate's own line, shown when its sub-tasks started
            await run.record(
                {
                    "kind": "tool",
                    "name": call.name,
                    "label": messages.tool_label(call.name) or "",
                    "args": _short(call.arguments),
                    "result": result.text[:4000],
                    "error": result.error,
                    **({"opened": result.url} if result.url else {}),
                    **({"handle": handle, "gist": results.gist(text)} if handle else {}),
                    # What it changed, as the record has it (SPEC §4.2.25-29)
                    **({"did": did} if did else {}),
                }
            )
            # Every call, in its topic, a wakeup's too (SPEC §4.1, §7.4.34-36). A for_each's line is
            # updated where it is: what its items did is under it already.
            under = run.parent.line if run.parent else ""
            called = {**_args(call.arguments), **({"url": result.url} if result.url else {})}  # the address opened
            said_end, run.line_end = run.line_end, ""
            why = messages.failure_why(text, result.why) if result.error else ""  # its ✗ line's tip
            if line:
                ended = said_end or messages.call_line(call.name, called, result.error)
                await self.out.act_state(account, line, ended, failed=result.error, why=why)
            elif did:
                for said in did:
                    await self.out.act(account, said, under=under)
            else:
                await self.out.act(
                    account,
                    messages.call_line(call.name, called, result.error),
                    under=under,
                    failed=result.error,
                    why=why,
                )
            # A site's or a tool's skill, the first time the run reaches it (SPEC §3.5.8-11): after the
            # result, and kept when the result is cut (context.cut).
            due = skills.due(ctx.task, call.name)
            skill = "\n\n".join(skills.added(k) for k in due)
            if not run.quiet:  # shown like a skill the model read (SPEC §7.4.34-36)
                for k in due:
                    await self.out.act(account, messages.skill_line(k.name), under=under)
            step.append(
                {
                    "role": "tool",
                    "tool_call_id": call.id,
                    "content": text + (f"\n\n{skill}" if skill else ""),
                    "_kind": result.kind,
                    **({"_handle": handle} if handle else {}),
                    **({"_skill": skill} if skill else {}),
                }
            )
            for image in result.images:
                shot = with_images(f"[Image returned by {call.name}]", [image])
                step.append({"role": "user", "_kind": "image", "content": shot})
        # All of the step's results together, once all are stored (SPEC §4.2): through the one door
        await self._admit(run, step, read=any(c.name == results.NAME for c in reply.tool_calls))

    # ---- for_each and delegate (SPEC §3.3.32-44)

    async def _each(self, parent: Run, items: list[str], instruction: str) -> ToolResult:
        """Each item as a sub-task (`_item`), one after another in the parent's turn, then all their results at
        once: one short text per item, one that didn't finish saying why. Nothing is tried twice."""
        out, failed = [], 0
        # Its line in the chat first, then each item's progress on it, its items' lines under it (SPEC
        # §7.4.34-36); `_tools` says how it ended, on the same line. An app from before shows the first words only.
        parent.line = line = f"each-{secrets.token_hex(6)}"
        of = len(items)
        above = parent.parent.line if parent.parent else ""  # a sub-task's own for_each: under its line
        await self.out.act(parent.account, messages.each_start(of), line=line, under=above)
        self._sub(parent, {"name": each.NAME, "of": of})
        try:
            for n, item in enumerate(items, 1):
                await self.out.act_state(parent.account, line, messages.each_progress(n, of))
                done = await self._item(parent, {"n": n, "of": of, "item": item[:120]}, item, instruction)
                left = WROTE if done.outcome == scopes.STOPPED else NO_STEPS if done.reason == "tree_limit" else ""
                if left:  # the rest don't start: the parent reads the message, or ends, next
                    parent.line_end = messages.each_stopped(n - 1, of)
                    out.append(ITEMS_LEFT.format(n=n, of=of, why=left))
                    return ToolResult("\n\n".join(out), error=n == 1)
                failed += not done.ok
                why = ITEM_FAILED.get(done.reason, done.reason)
                out.append(f"{n}. {item}\n{done.text if done.ok else 'failed: ' + why}")
        except BaseException:  # Stop, or the model down: the line says where it ended
            parent.line = ""
            with contextlib.suppress(Exception):
                await self.out.act_state(parent.account, line, messages.each_stopped(len(out), of))
            raise
        finally:
            self._sub(parent, None)
        await self._bar(parent)  # its items are done: the bar shows no item running
        return ToolResult("\n\n".join(out), error=failed == len(items))

    async def _delegate(self, parent: Run, instruction: str) -> ToolResult:
        """One instruction as a sub-task (`_child`), in the parent's turn: a `for_each` item without the list, with
        more steps and a longer result. Its line in the chat first, its steps' lines under it; `_tools` says how it
        ended, on the same line."""
        parent.line = line = f"sub-{secrets.token_hex(6)}"
        above = parent.parent.line if parent.parent else ""  # a sub-task's own delegate: under its line
        await self.out.act(parent.account, messages.delegate_start(instruction), line=line, under=above)
        sub = {"n": 1, "of": 1, "item": instruction[:120], "name": each.DELEGATE}
        ask = scopes.brief(DELEGATED, chars=each.DELEGATE_CHARS, instruction=instruction)
        self._sub(parent, {"name": each.DELEGATE})
        try:
            done, handle = await self._child(
                "delegate", parent, sub, ask, each.DELEGATE_STEPS, each.DELEGATE_CHARS, (each.DELEGATE, instruction)
            )
        except BaseException:  # Stop, or the model down: the line says it ended
            parent.line = ""
            with contextlib.suppress(Exception):
                await self.out.act_state(parent.account, line, messages.DELEGATE_STOPPED)
            raise
        finally:
            self._sub(parent, None)
        await self._bar(parent)  # the bar shows no sub-task running
        if done.ok:  # a cut one keeps its own handle: what a later cut of the prompt names reads it whole
            return ToolResult(done.text, handle=handle)
        left = WROTE if done.outcome == scopes.STOPPED else NO_STEPS if done.reason == "tree_limit" else ""
        if left:  # the parent reads the message, or ends, next
            parent.line_end = messages.DELEGATE_STOPPED
            return ToolResult(SUB_LEFT.format(why=left), error=True)
        return ToolResult("failed: " + ITEM_FAILED.get(done.reason, done.reason), error=True)

    def _sub(self, parent: Run, sub: dict | None) -> None:
        """The sub-tasks a topic's run has started, on its run state (SPEC §3.3): set by its own calls only."""
        if parent.depth == 0:
            self.run_change(parent.account, parent.ctx.task.topic, sub=sub)

    async def _wakeup(self, parent: Run, brief: str) -> tuple[scopes.ChildResult, int]:
        """A scheduled run's wakeup (SPEC §4.1): a sub-task (`_child`) given the schedule alone, with a request's
        step limit; it ends with `report`. Its result, and the check's number."""
        account, topic = parent.account, parent.ctx.task.topic
        s = background.schedule_of(account, topic) or {}
        title = str(s.get("title", ""))
        sub = {"n": 1, "of": 1, "item": title[:120], "name": WAKEUP}
        self._sub(parent, {"name": WAKEUP})
        try:
            done, _ = await self._child(
                WAKEUP, parent, sub, brief, self.config.max_model_calls, each.DELEGATE_CHARS, (WAKEUP, title), report={}
            )
        finally:
            self._sub(parent, None)
        await self._bar(parent)  # the bar shows no sub-task running
        return done, int(s.get("checks", 0)) + 1

    async def _post_check(
        self, account: Account, topic: int, done: scopes.ChildResult, check: dict, record: list[str], answered=False
    ) -> None:
        """A wakeup's end, before any model call of its scheduled run (SPEC §4.1): the schedule's state and whether
        its message shows (`background.finish`), the message posted, the report kept as a turn of the topic (one
        that doesn't show as its one quiet turn). `check` gets: `skip` (the scheduled run makes no model call: the
        wakeup didn't finish, or the schedule was deleted meanwhile), `shown` (the message posted), `record_at`."""
        n = int((background.schedule_of(account, topic) or {}).get("checks", 0)) + 1
        how, show = background.finish(account, topic, done, answered)
        goes_on = background.schedule_of(account, topic) is not None
        report = background.posted(done.report)
        text = {
            "report": report,
            "recovered": messages.CHECK_WORKS,
            "error": messages.check_failed(done.reason, goes_on),
        }.get(show, "")
        self.session(account).posted = True
        self.run_change(account, topic, posted=True)
        skip = not (done.ok and how)
        check.update(posted=True, skip=skip, shown=report if show == "report" else "", record_at=len(record))
        if not done.ok:
            check["ended"] = done.reason or "error"  # on record, said or not
        if text:
            await self.send(account, text)
        if not skip:
            quiet = show != "report"
            line = report[: background.MAX_QUIET] if quiet else report
            context.record_turn(account, topic, WOKE.format(n=n), line, list(record), quiet=quiet)
        elif text or record:
            context.record_turn(account, topic, WOKE.format(n=n), text, list(record))

    async def _followed(
        self,
        account: Account,
        topic: int,
        answer: str,
        asked: str,
        check: dict,
        record: list[str],
        steps: list[dict],
        notes: list[str],
        why: dict,
    ) -> scopes.ChildResult:
        """A scheduled run's end (SPEC §4.1). Its report is posted already; its own words show as a second message
        and a turn of their own, unless it replied NONE or didn't finish (then in the transcript only)."""
        why = why or ({"ended": check["ended"]} if check.get("ended") else {})
        own = record[check.get("record_at", len(record)) :]
        said = messages.split_replies(answer)[0].strip()
        if why or check.get("skip") or said.strip(" .*").upper() == NONE:
            said = ""
        account.transcript({"kind": "answer", "text": said, "job": "wake", **({} if said else {"quiet": True}), **why})
        if said:
            await self.send(account, answer)
        if said or own:
            context.record_turn(account, topic, AFTER_CHECK, said, own, steps, notes)
        session = self.session(account)
        prompt, session.last_prompt = session.last_prompt, None
        told = said or check.get("shown", "")  # sha's own words about a check name no topic
        if told and topic and prompt and not check.get("skip"):
            parts = context.prompt_parts(prompt, session.last_task_len, self.registry.specs(), session.last_tokens)
            window = await self.llm.context_tokens(self.config.context_tokens)
            topics.set_prompt(account, topic, parts, window, session.last_cache)
            await self._topic(account, topic, told, prompt, asked, waits=False)
        return scopes.result(scopes.ERROR if why else scopes.OK, said, why.get("ended", ""), record)

    async def _item(self, parent: Run, sub: dict, item: str, instruction: str) -> scopes.ChildResult:
        """One item of a `for_each`: a sub-task (`_child`) given the instruction and the item, with an item's step
        limit (`each.ITEM_STEPS`) and result size (`each.ITEM_CHARS`)."""
        ask = scopes.brief(ITEM, chars=each.ITEM_CHARS, instruction=instruction, item=item)
        mine = cards.ITEM.set(sub["n"])  # a card it raises says which item's it is (cards.py)
        try:
            done, _ = await self._child(
                "item", parent, sub, ask, each.ITEM_STEPS, each.ITEM_CHARS, (each.NAME, item), item=sub["n"]
            )
        finally:
            cards.ITEM.reset(mine)
        return done

    async def _child(
        self, kind: str, parent: Run, sub: dict, ask: str, steps: int, chars: int, kept: tuple[str, str], **given
    ) -> tuple[scopes.ChildResult, str]:
        """A sub-task, an item's, a `delegate`'s and a wakeup's alike: a run of its own whose prompt is the parent's
        head (the system prompt, the tools, the <context> block, all cached), then `ask`; none of the topic's turns,
        nothing of any other sub-task. Its own step limit (`steps`), the last call answering with what it has. Its tools
        run under the parent's rules and on the parent's page (`scopes.TABLE`: the same approvals, shown addresses,
        opened sites, "always allow", record and page). Its records carry `sub`, so the full record nests them under the
        call. Its result (`scopes.ChildResult`): a text over `chars` is stored whole under a handle (as `kept`: the
        tool's name and what it was given) and cut there, the cut naming the handle, which is returned too."""
        head = parent.prompt.opening[: context.HEAD]
        # A wakeup's brief opens with the person's Wakeups text; a sub-task's with neither text: its parent, which
        # wrote its brief, read Your Prompt (SPEC §3.5.19-33)
        own = parent.account.wakeup_rules if kind == WAKEUP else ""
        prompt = context.Prompt(
            lambda start: head + context.with_custom(own, [context.strip(m) for m in start]),
            [{"role": "user", "content": ask}],
            parent.prompt.window,
            tool_tokens=parent.prompt.tool_tokens,
            scale=self.scale,
        )

        async def record(entry: dict, inner: dict | None = None) -> None:
            """Its own records carry its `sub`; a sub-task's below it, the path: its `sub` with theirs in it."""
            await parent.record(entry, {**sub, "sub": inner} if inner else sub)

        run = self._spawn(kind, parent.account, prompt, record, parent=parent, sub=sub, **given)
        if run.tools != parent.tools:  # its own list (`tool_list`)
            prompt.tool_tokens = int(len(json.dumps(run.tools, ensure_ascii=False)) / context.CHARS_PER_TOKEN)
        task = run.ctx.task
        before = len(task.record)

        def done(
            outcome: str, text: str = "", reason: str = "", handle: str = "", report: dict | None = None
        ) -> tuple[scopes.ChildResult, str]:
            return scopes.result(outcome, text, reason, task.record[before:], task.secrets, report), handle

        wakeup, asked = kind == WAKEUP, False  # a wakeup ends with `report`, asked for once (SPEC §3.5.18)
        try:
            for step in range(steps):
                last = step == steps - 1
                if last:  # no more tool calls: it answers with what it has (a wakeup: its report)
                    prompt.add({"role": "user", "content": background.LAST_REPORT if wakeup else LAST_STEP})
                reply, _ = await self._model(run)
                reports = reply.tool_calls and all(c.name == background.REPORT for c in reply.tool_calls)
                if last and reply.calls and not (wakeup and reports and not reply.unparsed_call):
                    # it still calls a tool: no answer (seen with "none": the call as text)
                    return done(scopes.ERROR, reason="step_limit")
                if not reply.tool_calls and wakeup:  # words are no report
                    if asked or last:
                        return done(scopes.ERROR, reason="no_report")
                    asked = True
                    await run.record({"kind": "check", "name": "report"})
                    prompt.add({"role": "assistant", "content": reply.content or ""})
                    prompt.add({"role": "user", "content": background.REPORT_RETRY})
                    continue
                if not reply.tool_calls:
                    text = messages.split_replies(reply.content or "")[0].strip()
                    if not text:
                        return done(scopes.ERROR, reason="step_limit" if last else "no_result")
                    if not last and await self._claim_check(run, text):
                        continue
                    whole, _ = done(scopes.OK, text)
                    if len(whole.text) <= chars:
                        return whole, ""
                    # Too long for the call's result: stored whole first, as the model may read it (what a tool
                    # result is: neutralised, sign-in values hidden), and the cut names its handle (SPEC §4
                    # "Results are stored whole")
                    handle = parent.store.put(*kept, whole.text)
                    return done(scopes.OK, whole.text[:chars] + each.CUT.format(handle=handle), handle=handle)
                await self._tools(run, reply)
                if task.report:  # the wakeup's outcome: it ends here, after the end-of-run checks
                    if not last and await self._claim_check(run, None):
                        task.report.clear()
                        continue
                    return done(scopes.OK, task.report["message"], report=task.report)
                if last:  # its last call, a report that was refused
                    return done(scopes.ERROR, reason="step_limit")
        except Interrupted:
            return done(scopes.STOPPED, reason="message")
        except OutOfSteps:
            return done(scopes.ERROR, reason="tree_limit")
        except context.TooLong:
            return done(scopes.ERROR, reason="too_long")
        except (ModelUnavailable, asyncio.CancelledError):
            raise  # the model is down, or the person pressed Stop: the whole request ends
        except Exception:
            logs.failed(log, "a sub-task failed")
            return done(scopes.ERROR, reason="error")
        return done(scopes.ERROR, reason="step_limit")


def turn_step(entry: dict) -> dict | None:
    """A transcript record of the task, as its turn keeps it (SPEC §4.2.25-29): a model call's thinking,
    words and calls; a tool call's result (the handle and first lines of a stored one, a short one whole, none
    for a call that says what it changed), an error's words and what it changed; a check that sent the draft
    back. Not the harness's own questions (the notes before a cut: `side`)."""
    kind = entry.get("kind")
    if kind == "model" and not entry.get("side"):
        calls = [{"name": c.get("name", ""), "args": c.get("args", "")} for c in entry.get("calls") or []]
        step = {"kind": kind, "reasoning": entry.get("reasoning") or "", "text": entry.get("text") or ""}
        return {**step, "calls": calls} if calls else step
    if kind == "tool":
        step = {"kind": kind, "name": entry.get("name", "")}
        if entry.get("handle"):
            step.update(handle=entry["handle"], gist=entry.get("gist", ""))
        elif entry.get("result") and not entry.get("did"):  # a change's result only says it was made: `did` does
            step["result"] = str(entry["result"])[: results.MIN_CHARS]
        if entry.get("error"):
            step["error"] = str(entry.get("result") or "")[:2000] or "error"
        return {**step, "did": entry["did"]} if entry.get("did") else step
    if kind == "check":
        return {"kind": kind, "name": entry.get("name", "")}
    return None


def with_images(text: str, images: list[Image]) -> list[dict]:
    """A message's content with pictures for the vision model: the person's photos, or a tool's screenshot."""
    parts = [{"type": "text", "text": text}]
    return parts + [{"type": "image_url", "image_url": {"url": f"data:{i.mime};base64,{i.b64}"}} for i in images]


def after_task(prompt: list[dict], answer: str, question: str) -> list[dict]:
    """A question asked at the end of the task's own last request (its title, a summary): the model server's
    cached prompt still matches, so it costs only the new words (SPEC §3.2.35-38)."""
    return [*prompt, {"role": "assistant", "content": answer}, {"role": "user", "content": question}]


def out_of_steps(record: list[str], tree: bool = False) -> str:
    """The answer when the step limit ends a task (SPEC §3.3), never the model's last words (seen: "Let me take a
    fresh snapshot to see the current state." sent as the answer). What it did shows above it, as its ✓ lines.
    `tree`: its sub-tasks used the tree's steps (`tree_limit`)."""
    said = messages.TREE_LIMIT if tree else messages.TOO_MANY_STEPS
    return said if record else f"{said} Nothing was changed."


MAX_ACTION_LINE = 200


def action_lines(record: list[str] | None) -> list[str]:
    """A request's record as the chat's ✓ lines (SPEC §7.4.34-36): each action that changed something, in
    the tool's own words, without the tool's name; never written by the model."""
    out = []
    for line in record or []:
        text = line.split(": ", 1)[-1].strip()
        out.append(text if len(text) <= MAX_ACTION_LINE else text[: MAX_ACTION_LINE - 1] + "…")
    return out


def _args(arguments: str) -> dict:
    try:
        parsed = json.loads(arguments or "{}")
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _short(arguments: str) -> str:
    try:
        return json.dumps(json.loads(arguments), ensure_ascii=False)[:2000]
    except json.JSONDecodeError:
        return arguments[:2000]
