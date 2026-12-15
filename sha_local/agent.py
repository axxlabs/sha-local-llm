# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""The agent loop (SPEC §3.3): one continuous chat per account, tasks, approvals, commands.

A run (a request, a topic's scheduled run, a sub-task: a scheduled run's wakeup, one item of a list, an agent)
is a `Run`: its prompt, the head and a log that only grows at its end
(`context.Prompt`, SPEC §4), its tools' state, and where its records go. Every run is started in one place
(`_spawn`), its state built from one table (tools/scopes.py: what's the browser's, the topic's, the tree's and the
run's own), and gives back one shape of result (`scopes.ChildResult`). The loops share two steps: `_model` (read
what comes from above: the person's message, the tree's budget; call the model, take a refused prompt as a
reason to end, never as the model being down) and `_tools` (run a reply's tool calls, add their results to the
log)."""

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

from . import actions, cards, context, dates, grants, live, logs, messages, skills, titles, topics
from .accounts import TASK, Account, Accounts
from .approvals import Approvals
from .config import Config
from .items import Image
from .live import call_numbers
from .llm import ContextOverflow, ModelFailed, ModelUnavailable, Reply
from .policy import addresses
from .remote import Backends, RemoteFailed
from .tools import background, each, scopes
from .tools.registry import Registry, ToolContext, ToolResult

log = logging.getLogger("sha.agent")


MAX_RECORDED = 20_000  # characters of a model call's text or thinking kept in the transcript
RECORD_RESULT_CHARS = 4_000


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
        "usage": reply.usage,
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
    async def waiting(self, account: Account, waits: list[dict], queued: list[int]) -> None: ...
    async def unsent(self, account: Account, seq: int, topic: int) -> None: ...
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


@dataclass(frozen=True)
class Waiting:
    topic: int
    text: str
    image: Image | None = None
    seq: int = 0


@dataclass
class Session:
    """One person's live state on this computer (SPEC §3.3): the task running for them and what waits for it."""

    task: asyncio.Future | None = None  # the request or wakeup running for them
    topic: int = 0  # the topic it works in (SPEC §4.1)
    wake: bool = False  # it's a wakeup: the topic woke up on its own
    posted: bool = False  # its check's report is posted: what runs is only its follow-up (SPEC §4.1)
    queue: list[Waiting] = field(default_factory=list)  # their messages that came in while it ran: run next
    sent: int = 0  # messages sent to them, to know whether they've heard back in a task
    last_prompt: list[dict] | None = None  # the task's latest model request: its title is asked at the end
    last_tokens: int = 0  # that request's prompt tokens (SPEC §7.4.40-42)
    last_start: int = 0
    last_cache: dict = field(default_factory=dict)  # that request's tokens cached and read anew (SPEC §7.4.128)


STOP_WORDS = {"stop", "cancel", "stop it", "stop that"}
PHOTO_ONLY = "(sent a photo)"


WOKE = "[This topic woke up on its own, check {n}]"  # a check's report, as later runs in the topic see it


@dataclass(frozen=True)
class Job:
    """A run the person didn't start (SPEC §4.1): a topic's scheduled run. It shows no "working…", only what it
    does (its ✓ lines and cards, in the topic); its wakeup's report and its schedule decide what of the check
    reaches the chat (`background.finish`)."""

    topic: int


@dataclass
class CacheStats:
    """How much of each model call's prompt the model server had cached, by kind of call (SPEC §3.2.36-38):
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


STEP_LINE = "Step {n} of {aim}."
ITEM = (
    "[sha: one item of a list. Do only this. Aim to finish in {steps} steps. Reply with its result, under "
    "{chars} characters.]\n{instruction}\n\nItem: {item}"
)
MISSION = "[sha: a mission. Do only this. Reply with its result, under {chars} characters.]\n{mission}"
CLOSING = (
    "[sha: ended: {why}. This was the mission:]\n{mission}\n"
    "[sha: no tool calls now. Reply with what was read or done so far, as the sources say it, shortened, "
    "and what is left. Nothing read or done: say so.]"
)
NO_STEPS_LEFT = (
    "No steps left. Reply now with what was read or done so far, as the sources say it, shortened, and what is left. "
    "Nothing read or done: say so. The mission:\n{mission}"
)
REFUSED_ROUNDS = 5
SCREENSHOT = "browser_take_screenshot"
NONE = "NONE"  # a scheduled run's reply when the report needs no follow-up: nothing is posted
# A `for_each` whose items ended early, as its parent reads it
ITEMS_LEFT = "{Word}s {n} to {of} weren't done: {why}."
NO_STEPS = "the request ran out of steps"
WAKEUP = "wakeup"  # a scheduled run's sub-task (`_wakeup`)


class OutOfSteps(Exception):
    """The tree's model calls are spent (SPEC §3.3.26-31)."""


def why_ended(e: BaseException, sub: bool = False) -> str:
    """Why a run didn't complete (SPEC §3.3.1), as the text it keeps and says: a request, a scheduled run and a
    sub-task alike, but a full sub-task's context isn't its topic's."""
    if isinstance(e, RemoteFailed):
        log.error("run ended: %s", e.why)
        return e.why
    for kind, why in (
        (ModelFailed, messages.MODEL_FAILED),  # before ModelUnavailable: it is one
        (ModelUnavailable, messages.MODEL_DOWN),
        (context.TooLong, messages.SUB_TOO_LONG if sub else messages.TOO_LONG),  # the window, not the model
        (OutOfSteps, NO_STEPS if sub else messages.TREE_LIMIT),
        (asyncio.CancelledError, messages.SUB_STOPPED),
    ):
        if isinstance(e, kind):
            log.error("run ended: %s: %s", why, e)
            return why
    logs.failed(log, "run failed")
    return messages.FAILED


@dataclass
class Run:
    """One model loop (SPEC §3.3): a person's request, a topic's scheduled run, or a sub-task (a scheduled run's
    wakeup, one item of a list, an agent). What kind it is and whether the person is there are its state's
    (`ctx.task.kind`, `attended`)."""

    account: Account
    ctx: ToolContext
    prompt: context.Prompt
    tools: list[dict]
    record: Callable[[dict], Awaitable[None]]  # a record of the run: to the transcript and its full record, live
    called: bool = False  # its first model call was made
    parent: Run | None = None  # a sub-task: the run it's part of
    sub: dict | None = None  # a sub-task's place among the others ({"n", "of", "item", "word"}; an agent's: "name")
    calls: int = 0  # its model calls so far: its steps
    bar: dict = field(default_factory=dict)  # the prompt of its tree's latest call, for the context bar (SPEC §7.4)
    line: str = ""  # its `for_each` or `web` call's line in the chat, while that call runs: its sub-tasks'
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
        self, config: Config, accounts: Accounts, llm: Backends, registry: Registry, out: AgentOut, browser=None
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
        self.histories: dict[tuple[str, int], list[list]] = {}
        self.spent: dict[str, dict[int, live.Spent]] = {}
        self.scale = 1.0  # real prompt tokens per estimated one, from the server's latest count (context.Prompt)
        self.browser_actions = actions.Browser(self)  # Settings → Your browser, and the chat commands for it

    def _turn(self, account: Account):
        """The model for this person's whole task (llm.turn)."""
        return self.llm.turn(account.address)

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

    async def inbound(
        self, account: Account, text: str, image: Image | None = None, topic: int = 0, seq: int = 0
    ) -> None:
        """A message the person typed in `topic`, maybe with a photo (already shown on their devices by the
        channel, which chose the topic: the one open in their app, or a new one, SPEC §4.1.23-24)."""
        topic = topic or topics.new(account, first=account.seq)  # every message belongs to a topic (SPEC §4.1)
        token = topics.TOPIC.set(topic)  # what's said straight back (help, stopped) goes in that topic
        try:
            await self._inbound(account, text, image, topic, seq)
        finally:
            topics.TOPIC.reset(token)

    async def _inbound(self, account: Account, text: str, image: Image | None, topic: int, seq: int) -> None:
        text = text.strip()
        self._input()
        # A topic checking on its own goes on (2026-11-30: "a bg task shouldn't stop when a message comes"): the
        # message waits for it, as for any run in another topic, and runs right after (`_start`). Only Stop or
        # "stop" in its topic stops it.
        account.transcript({"kind": "user", "text": text, "image": bool(image)})
        if image is not None:
            # A photo is never a command: it goes to the running task, or starts one (SPEC §6.5).
            await self._start(account, Waiting(topic, text or PHOTO_ONLY, image, seq))
            return
        command = text.lower().rstrip(".!")

        if command in STOP_WORDS:
            if not await self.stop_topic(account, topic):
                await self.send(account, messages.NOTHING_TO_STOP)
            return
        if command == "help":
            await self.send(account, messages.HELP.format(source=self.config.source_url))
            return
        if not text:
            return
        await self._start(account, Waiting(topic, text, None, seq))

    async def _start(self, account: Account, message: Waiting) -> None:
        topic = message.topic
        if topic:
            topics.touch(account, topic)
            if not self.session(account).wake or self.session(account).topic != topic:
                topics.answered(account, topic)  # it no longer waits on them
                background.resume(account, topic)
        live = self.session(account)
        if live.task is not None:  # the run never reads it: it runs after it, in the order sent (SPEC §3.3.15-20)
            live.queue.append(message)
            await self._waiting_frame(account)
            return
        self._begin(account, [message])

    def _begin(self, account: Account, messages_of_topic: list[Waiting], job: Job | None = None) -> None:
        live = self.session(account)
        live.topic, live.wake = messages_of_topic[0].topic, job is not None
        text = "\n\n".join(m.text for m in messages_of_topic)
        photos = [m.image for m in messages_of_topic if m.image is not None]
        live.task = asyncio.create_task(self.run(account, text, live.topic, job, photos))

    async def _next(self, account: Account) -> None:
        live = self.session(account)
        if live.task is not None or not live.queue:
            return
        topic = live.queue[0].topic
        self._begin(account, [m for m in live.queue if m.topic == topic])
        live.queue = [m for m in live.queue if m.topic != topic]
        await self._waiting_frame(account)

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

    async def stop_topic(self, account: Account, topic: int) -> bool:
        cancelled = await self.cancel_waiting(account, topic)
        if self.runs_in(account, topic):
            await self.stop(account)
            return True
        return cancelled

    def _take_waiting(self, account: Account, topic: int | None) -> list[Waiting]:
        live = self.session(account)
        taken = [m for m in live.queue if topic is None or m.topic == topic]
        live.queue = [m for m in live.queue if not (topic is None or m.topic == topic)]
        return taken

    async def drop_waiting(self, account: Account, topic: int | None = None) -> list[Waiting]:
        dropped = self._take_waiting(account, topic)
        if dropped:
            await self._waiting_frame(account)
        return dropped

    async def cancel_waiting(self, account: Account, topic: int | None = None) -> bool:
        dropped = self._take_waiting(account, topic)
        for message in dropped:
            if message.seq:
                await self.out.unsent(account, message.seq, message.topic)
        if dropped:
            await self._waiting_frame(account)
        return bool(dropped)

    async def clear(self, account: Account) -> None:
        await self.drop_waiting(account)
        await self.stop(account, quiet=True)

    async def stop_run_while(self, account: Account, work: Callable[[], Awaitable[None]]) -> None:
        live = self.session(account)
        held, live.queue = live.queue, []
        try:
            await self.stop(account, quiet=True)
            await work()
        finally:
            live.queue = held + live.queue
            await self._waiting_frame(account)
            await self._next(account)

    async def halt_all(self, why: str) -> None:
        """Stop everything that runs, for everyone (wrong-version mode, SPEC §3.9): a person's request says `why`
        in its topic, a topic's own wakeup stops quietly. What waited behind them goes too."""
        for account in self.accounts.all():
            if not self.is_running(account):
                continue
            try:
                await self.cancel_waiting(account)
                if self.session(account).wake:
                    await self.stop(account, quiet=True)
                else:
                    await self.stop(account, said=why)
            except Exception:
                logs.failed(log, "stopping a task failed")

    async def stop(self, account: Account, quiet: bool = False, said: str = "") -> None:
        """Cancel the running task. `quiet`: say nothing, and wait for it to wind down (Clear history, §3.8.10-15).
        `said`: the words instead of "Stopped.", in the stopped run's topic."""
        live = self.session(account)
        task, where = live.task, live.topic
        if task is None:
            return
        # A scheduled run before its report was posted: its next planned time is said (SPEC §4.1.20)
        scheduled = live.wake and not live.posted
        task.cancel()
        if quiet or scheduled:  # wound down: a scheduled run has moved its next time by then
            await asyncio.wait({task}, timeout=10)
        if quiet or not where:
            return
        stopped = self.check_stopped(account, where) if scheduled else messages.STOPPED
        await self.say_in(account, where, said or stopped)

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
            said = self.check_stopped(account, n, True) if check else messages.not_done(messages.RESTARTED)
            context.settle(context.log_of(account, n), said)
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
        if not self.llm.uses_local:
            return
        tools = self.tool_list()
        msgs = [*context.head(tools, scopes.TOPIC, self.llm.agent_steps), {"role": "user", "content": "."}]
        try:
            await self.llm.local.chat(msgs, tools, max_tokens=1)
            log.info("model %s ready", self.llm.local.model)
        except Exception as e:
            log.warning("warming the model failed: %s", e)

    async def start_wake(self, account: Account, n: int, text: str) -> None:
        """Topic n wakes up on its own, while the household is idle or on Run now (SPEC §4.1): it runs in the topic,
        fresh (its schedule alone, nothing of its log), as this account."""
        if self.session(account).task is not None:
            return
        account.transcript({"kind": "wake", "topic": n})
        self._begin(account, [Waiting(n, text)], Job(n))

    async def run(
        self, account: Account, text: str, topic: int = 0, job: Job | None = None, photos: list[Image] | None = None
    ) -> None:
        token = topics.TOPIC.set(topic or None)
        try:
            await self._request(account, text, topic, "scheduled" if job else "request", photos or [])
        finally:
            topics.TOPIC.reset(token)
            live = self.session(account)
            live.task, live.topic, live.wake, live.posted, live.last_prompt = None, 0, False, False, None
            await self._next(account)

    def waits(self, account: Account) -> list[dict]:
        """The topics whose message waits for another topic's run to end (SPEC §3.3.15-20): the app
        says so in each, with the topic it's behind (waiting on the person's answer there, or still working)."""
        live = self.sessions.get(account.address)
        if live is None or live.task is None:
            return []
        seen = dict.fromkeys(m.topic for m in live.queue if m.topic != live.topic)
        return [{"topic": n, "behind": live.topic} for n in seen]

    def waiting_seqs(self, account: Account) -> list[int]:
        live = self.sessions.get(account.address)
        return [m.seq for m in live.queue if m.seq] if live else []

    async def _waiting_frame(self, account: Account) -> None:
        try:
            await self.out.waiting(account, self.waits(account), self.waiting_seqs(account))
        except Exception:
            log.warning("couldn't send a waiting message")

    def queued(self, account: Account) -> bool:
        """Its task waits for the model while another person's runs (SPEC §3.3): the app says so."""
        return self.llm.queued(account.address)

    async def _request(
        self, account: Account, text: str, topic: int, kind: str, photos: list[Image]
    ) -> tuple[scopes.ChildResult, scopes.TaskState | None]:
        # The task's records in the transcript carry its id, so a message's details can be found (SPEC §3.8).
        token = TASK.set(secrets.token_hex(6))
        try:
            return await self._request_body(account, text, topic, kind, photos)
        finally:
            TASK.reset(token)

    async def _request_body(
        self, account: Account, text: str, topic: int, kind: str, photos: list[Image]
    ) -> tuple[scopes.ChildResult, scopes.TaskState | None]:
        """One request or scheduled run (`kind`), from its first model call to what's kept of it. Its result, the
        same shape for each (`scopes.ChildResult`), and its state. A scheduled run's `text` is its wakeup's brief."""
        at = time.time()  # the message's time: its date line's, in this run and as its turn is kept (SPEC §4.2.44-46)
        sent_before = self.session(account).sent
        wake = quiet = kind == "scheduled"  # quiet: no "working…"; its ✓ lines and cards still show
        record: list[str] = []  # what it changed (SPEC §4.2.25)
        steps: list[str] = []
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
                answer, text, why = await self.solve(
                    account, text, kind, topic, record, check if wake else None, steps, runs, at, photos
                )
            except asyncio.CancelledError:
                self.run_mark(account, topic, None)
                account.transcript({"kind": "stopped"})
                if wake and not check:  # before its report: the check ended early (after it, the report stands)
                    background.interrupted(account, topic)
                if runs:
                    context.settle(runs[0].prompt.log, messages.STOPPED)
                raise
            except Exception as e:
                why = why_ended(e)
            # It didn't complete (Stop raises CancelledError above): its reason is its answer, kept and said
            if why:
                answer = messages.not_done(why)
            if runs:
                context.settle(runs[0].prompt.log, answer)
            state = runs[0].ctx.task if runs else None
            how = scopes.ERROR if why else scopes.OK
            if not answer.strip() and not wake:
                # After an approved card there may be nothing to add; if they've heard nothing at all, say something
                # (its ✓ lines are something).
                answer = "" if self.session(account).sent > sent_before or record else "…"
            self.run_mark(account, topic, None)  # ended: before the answer, so no refresh can land after it
            done = scopes.result(how, answer, why, record)
            if wake:
                if not check:  # the wakeup didn't end (the model down, an error): a check that didn't finish
                    done = scopes.result(scopes.ERROR, "", why or messages.NO_REPORT, record)
                    log = runs[0].prompt.log if runs else context.log_of(account, topic)
                    await self._post_check(account, topic, done, check, record, log)
                return await self._followed(account, topic, answer, text, check, record, why), state
            if answer or record:
                run = "" if quiet else TASK.get() or ""
                await self.send(account, answer, run=run)
            answer = messages.split_replies(answer)[0]  # the buttons aren't part of what was said
            account.transcript({"kind": "answer", "text": answer, **({"why": why} if why else {})})
            session = self.session(account)
            if topic and session.last_tokens and session.last_prompt:
                parts = context.prompt_parts(
                    session.last_prompt, session.last_start, self.tool_list(), session.last_tokens
                )
                window = await self.llm.of(scopes.TOPIC).context_tokens(self.config.context_tokens)
                topics.set_prompt(account, topic, parts, window, session.last_cache, self._history(account, topic))
            # The task's last request, still in the prompt cache: the topic's title is asked at its end, so it
            # costs only its own words (SPEC §3.2.36-38, §5.4, §7.4).
            prompt, self.session(account).last_prompt = self.session(account).last_prompt, None
            if answer and topic:
                await self._topic(account, topic, answer, prompt, text, waits=not why)
            return done, state
        finally:
            self.run_mark(account, topic, None)  # whatever ended it
            if steps:  # its record's numbers, kept for a device that wasn't there live (SPEC §7.4.37)
                with contextlib.suppress(Exception):
                    await self.out.steps(account, counts=(steps.count("model"), steps.count("tool")))
            if topic and runs:  # what the topic was shown, opened and allowed, for its next run (stopped or not)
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
        """Name the topic (§5.4); `waits`: whether the model may say its answer waits for the person's reply (the
        topic then shows under Needs input, SPEC §4.1). A check's waiting is its report's question.

        Asked at the end of the task's own last request, so the model server's cached prompt still matches and
        it costs only the new words; the question and the reply are never part of the conversation."""
        if prompt is None:
            return
        asked = asked.split("\n\n", 1)[0]  # the message that started the task, not later notes
        request = after_task(prompt, answer, titles.ask(asked))
        try:
            reply = await self.llm.of(scopes.TOPIC).chat(
                request, self.tool_list(), max_tokens=500, who=account.address, thinking=False
            )
        except (ModelUnavailable, ContextOverflow):
            return
        self.cache.add("title", reply.prompt_tokens, reply.cached_tokens, reply.timings.get("prompt_ms", 0))
        found = titles.parse("" if reply.calls else reply.content or "")  # a reply that calls a tool is no title
        named = (topics.get(account, topic) or {}).get("named")  # the person named it: the model doesn't rename it
        if found.title and not named:
            topics.set_title(account, topic, found.title)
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
        steps: list[str] | None = None,
        out: list[Run] | None = None,
        at: float = 0,
        photos: list[Image] | None = None,
    ) -> tuple[str, str, str]:
        """Returns the answer, everything the person said during the task, and why it didn't complete (its step
        limit; "" when it completed).
        `kind`: request or scheduled; a scheduled run is quiet, and the person's messages wait for a run of their
        own (SPEC §3.3.20). It first runs its wakeup (`_wakeup`, `text` its brief), whose report is posted
        (`_post_check`), then reads the report at the end of the topic's log, for follow-up work. `kept`: filled with
        what it changes, one line each (SPEC §4.2.25), kept by the caller even if it stops. `check`: a scheduled
        run's, filled once its report is posted. `topic`: the topic it works in: its log is continued, and its
        grants hold (SPEC §4.1, §5.3). `steps`: filled with the kind of each of its records. `out`: given the run once
        it started. `at`: when its first message came (its date line); a scheduled run's is when its wakeup's report
        came."""
        quiet = kind == "scheduled"
        at = at or time.time()

        photos_sent = list(photos or [])  # the task's photos, in order: a tool can save one (drive_create)
        first: dict = {"role": "user", "content": with_images(text, photos_sent) if photos_sent else text}

        steps_shown = False

        async def record(entry: dict, sub: dict | None = None) -> None:
            """The task's transcript. Each record also goes to the app as it happens, for the run's full record (SPEC
            §7.4.37-39), a background check's too. `sub`: it's of one item of a list ({"n", "of", "item", "word"}):
            nested under that call in the record."""
            nonlocal steps_shown
            entry = {**entry, **({"sub": sub} if sub else {})}
            account.transcript(entry)
            if steps is not None and not sub:
                steps.append(entry.get("kind", ""))
            if not steps_shown:
                steps_shown = True
                await self.out.steps(account, check=quiet)
            await self.out.step(account, entry)

        tools = self.tool_list()  # as `_spawn` gives it
        llm = self.llm.of(scopes.TOPIC)
        prompt = context.Prompt(
            context.head(tools, scopes.TOPIC, self.llm.agent_steps),
            context.log_of(account, topic),
            await llm.context_tokens(self.config.context_tokens),
            rules=account.rules,
            images=llm.images,
            tool_tokens=int(len(json.dumps(tools, ensure_ascii=False)) / context.CHARS_PER_TOKEN),
            scale=self.scale,
        )
        given: dict = {"root": kind, "topic": topic, "record": kept if kept is not None else [], "photos": photos_sent}
        # One budget for everything under it, at every depth (SPEC §3.3.26-31): its own steps and one full for_each
        given.update(budget=scopes.Budget(self.config.max_model_calls + each.MAX_ITEMS * (self.llm.agent_steps + 1)))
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
                first["content"] = background.scheduled_prompt(done.report, n) + context.did_note(list(done.changed))
            at = time.time()
            answered = getattr(ctx.approvals, "answered", 0) > 0
            await self._post_check(
                account, topic, done, check if check is not None else {}, run.ctx.task.record, prompt.log, answered
            )
            if check is None or check["skip"]:
                return "", text, ""
        prompt.begin(context.dated(first, at, self.config.timezone))

        for _ in range(self.config.max_model_calls):
            if ctx.task.budget.left <= 0:  # its sub-tasks spent what the tree had
                break
            if not run.called:  # what the model is given, for the run's full record (SPEC §7.4)
                names = [str((t.get("function") or {}).get("name", "")) for t in tools if isinstance(t, dict)]
                await record(context.prompt_record(prompt.messages(), prompt.first, names))
            reply, msgs = await self._model(run)
            self.session(account).last_tokens = reply.prompt_tokens
            self.session(account).last_prompt = msgs  # the title is asked at its end (SPEC §4.1, §7.4)
            self.session(account).last_start = prompt.first
            numbers = call_numbers(reply)  # `live` is the session here
            self.session(account).last_cache = {k: numbers[k] for k in ("cached", "new")}
            if not reply.tool_calls:  # it completes (SPEC §3.3.3); a message that came meanwhile starts its own
                return reply.content or "", text, ""
            # Words with a tool call are said to the person, and the work goes on: talking no longer means ending the
            # task, so the model has no reason to stop and announce a plan. Not in a wakeup.
            said = messages.split_replies(reply.content or "")[0].strip()
            if said and not quiet:
                await self.send(account, said)
            await self._tools(run, reply)
        spent = ctx.task.budget.left <= 0  # its sub-tasks used the tree's steps
        return "", text, messages.TREE_LIMIT if spent else messages.STEP_LIMIT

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
        under (`parent`). `given`: what it starts with."""
        if parent is None:
            # The browser is reached only through this account's own context (SPEC §3.4).
            browser = self.browser.for_account(account.id) if self.browser else None
            approvals = _Pausing(self.approvals, self.llm, account.address)  # a card frees the model meanwhile
            topic = given.get("topic", 0)

            async def send(message: str, image: Image | None = None) -> None:
                await self.send(account, message, image)

        else:
            browser, approvals, send = parent.ctx.browser, parent.ctx.approvals, parent.ctx.send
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
        wakeup = kind == WAKEUP or (parent is not None and parent.wakeup)
        tools = self.tool_list(state.side, wakeup, kind == WAKEUP)
        run = Run(account, ctx, prompt, tools, write, parent=parent, sub=sub, wakeup=wakeup)

        async def items(given: list[str], instruction: str, side: str) -> ToolResult:
            """Each item a sub-task on `side`, one after another, then one result for all."""
            return await self._each(run, given, instruction, side)

        async def one(name: str, side: str, mission: str) -> ToolResult:
            """The agent `name` on `side`, then its result."""
            return await self._agent(run, name, side, mission)

        ctx.each, ctx.agent = items, one
        return run

    def preview(self, account: Account) -> list[dict]:
        """The Prompt pane's tabs: one per side (`scopes.SIDES`), each its prompt (`context.preview`)
        with the tools of the side's first kind and the first message of each kind on it."""
        steps = self.llm.agent_steps
        topic = [
            ("A topic's first message", account.rules, "(the message)"),
            ("Or a wakeup's first message", account.wakeup_rules, "(the wakeup's brief)"),
        ]
        agent = [
            ("A mission's first message", "", scopes.brief(MISSION, chars=each.AGENT_CHARS, mission="(the mission)")),
            (
                "Or an item's first message",
                "",
                scopes.brief(
                    ITEM, steps=steps, chars=each.ITEM_CHARS, instruction="(the instruction)", item="(the item)"
                ),
            ),
        ]
        agents = []
        for side in scopes.SIDES:
            firsts = topic if side == scopes.TOPIC else agent
            tools = self.tool_list(side)
            parts = context.preview(tools, side, steps, firsts, self.config.timezone)
            agents.append({"id": side, "name": scopes.NAMES[side], "parts": parts})
        return agents

    def tool_list(self, side: str = scopes.TOPIC, wakeup: bool = False, report: bool = False) -> list[dict]:
        """A run's tools (SPEC §4.2): its side's, one list for a request and a scheduled run; a run of another kind
        has none it could only fail with. `report` only in a wakeup, at the end; no `create_scheduled_topic` in a
        wakeup or under it."""
        without = ["create_scheduled_topic"] if wakeup else []
        if not self.llm.of(side).images:
            without.append(SCREENSHOT)
        return self.registry.specs(side, without, [background.REPORT] if report else [])

    # ---- the steps every run shares (SPEC §3.3, §4)

    async def _model(self, run: Run) -> tuple[Reply, list[dict]]:
        """One model call of a run, and the request it was given; the reply goes to the run's log. A prompt over the
        budget isn't sent, and one the server refuses as too long corrects the counts: either way the run ends
        (`context.TooLong`). Never "model down"."""
        prompt, tree = run.prompt, run.ctx.task.tree
        # The tree's budget, read here, at any depth (SPEC §3.3)
        if tree.budget.left <= 0:
            raise OutOfSteps
        llm = self.llm.of(run.ctx.task.side)
        prompt.window = await llm.context_tokens(self.config.context_tokens)
        prompt.images = llm.images
        if not prompt.fits():
            raise context.TooLong(f"{prompt.tokens()} tokens over {prompt.ceiling}")
        msgs = prompt.messages()
        try:
            reply = await llm.chat(msgs, run.tools, who=run.account.address)
        except ContextOverflow as e:
            prompt.refused(e.prompt_tokens, e.window)
            self.scale = prompt.scale
            raise context.TooLong(str(e)) from e
        prompt.counted(reply.prompt_tokens, len(msgs))
        prompt.add(context.said(reply.message()))
        self.scale = prompt.scale
        kind = f"{run.kind} {'step' if run.called else 'first'}"
        run.called = True
        run.calls += 1
        tree.budget.take()
        self.cache.add(kind, reply.prompt_tokens, reply.cached_tokens, reply.timings.get("prompt_ms", 0))
        topic, spent = run.ctx.task.topic, self._spent(run.account)
        await run.record(model_record(llm.model, reply))
        if topic:
            spent.setdefault(topic, live.Spent()).add(llm.model, reply.usage)
        await self._bar(run, reply, msgs)
        return reply, msgs

    def _history(self, account: Account, topic: int) -> list[list]:
        key = (account.id, topic)
        if key not in self.histories:
            stored = (topics.get(account, topic) or {}).get("prompt") or {}
            self.histories[key] = [list(p) for p in stored.get("history") or []][-live.HISTORY :]
        return self.histories[key]

    def _spent(self, account: Account) -> dict[int, live.Spent]:
        if account.id not in self.spent:
            self.spent[account.id] = live.spent_of(account.read_transcript())
        return self.spent[account.id]

    def usage(self, account: Account, topics: set[int]) -> list[dict]:
        return [{"topic": n, "models": s.rows()} for n, s in self._spent(account).items() if n in topics]

    async def _bar(self, run: Run, reply: Reply | None = None, msgs: list[dict] | None = None) -> None:
        """The topic's context bar, live (SPEC §7.4.40-42, §6.5 `context`): after each model call of a run
        in a topic, at any depth, what its prompt holds by part, and the call's cache and speeds: the topic's last step,
        with a sub-task's place while it runs. No reply: the last step again, its sub-tasks ended. The title question
        doesn't count: it's asked at the prompt's end."""
        main = run
        while main.parent is not None:  # the bar is the tree's top run's, whatever depth calls
            main = main.parent
        topic = main.ctx.task.topic
        if not topic:
            return
        history = self._history(run.account, topic)
        model = self.llm.of(run.ctx.task.side).model
        if reply is not None and msgs is not None:
            numbers = live.call_numbers(reply)
            main.bar = {
                "tokens": reply.prompt_tokens,
                "window": run.prompt.window,
                "parts": context.prompt_parts(msgs, run.prompt.first, run.tools, reply.prompt_tokens),
                **numbers,
            }
            history.append(live.step_point(reply.prompt_tokens, run.prompt.window, numbers, model))
            del history[: -live.HISTORY]
        if not main.bar:
            return
        value = {
            "topic": topic,
            **main.bar,
            "step": main.calls,
            "steps": self.config.max_model_calls,
            "model": model,
            "history": [list(p) for p in history],
            **({"usage": spent.rows()} if (spent := self._spent(run.account).get(topic)) else {}),
            **({"sub": {"n": run.sub["n"], "of": run.sub["of"]}} if run.sub and reply is not None else {}),
        }
        try:
            await self.out.context(run.account, value)
        except Exception:  # the bar is never a reason for a task to fail
            logs.failed(log, "context bar not sent")

    async def _tools(self, run: Run, reply: Reply) -> None:
        """Run a reply's tool calls, then add each call's result to the run's log, all together (SPEC §4.2.30)."""
        account, ctx, prompt = run.account, run.ctx, run.prompt
        step: list[dict] = []
        told = ""
        if run.parent and run.kind != WAKEUP:
            left = run.calls < self.llm.agent_steps
            told = STEP_LINE.format(n=run.calls + 1, aim=self.llm.agent_steps) if left else self._no_steps(run)
        for call in reply.tool_calls:
            before = len(ctx.task.record)
            try:
                if call.name in run.names:
                    result = await self.registry.call(call.name, call.arguments, ctx)
                else:  # a tool the run wasn't given
                    result = ToolResult(f"There is no tool called {call.name}.", error=True)
            except BaseException as e:
                if told := getattr(e, "told", ""):
                    for message in [*step, {"role": "tool", "tool_call_id": call.id, "content": told}]:
                        prompt.add(message)
                raise
            text = result.text or "(no output)"
            did = action_lines(ctx.task.record[before:])
            line, run.line = run.line, ""  # a for_each's or web's own line, shown when its sub-tasks started
            await run.record(
                {
                    "kind": "tool",
                    "name": call.name,
                    "label": messages.tool_label(call.name) or "",
                    "args": _short(call.arguments),
                    "result": result.text[:RECORD_RESULT_CHARS],
                    **account.keep_full_result(result.text, RECORD_RESULT_CHARS),
                    "error": result.error,
                    **({"opened": result.url} if result.url else {}),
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
            # A site's or a tool's skill, the first time the run reaches it (SPEC §3.5.8-11): after the result
            due = skills.due(ctx.task, call.name)
            skill = "\n\n".join(skills.added(k) for k in due)
            after = "\n\n".join(filter(None, [skill, told if call is reply.tool_calls[-1] else ""]))
            if not run.quiet:  # shown like a skill the model read (SPEC §7.4.34-36)
                for k in due:
                    await self.out.act(account, messages.skill_line(k.name), under=under)
            step.append({"role": "tool", "tool_call_id": call.id, "content": text + (f"\n\n{after}" if after else "")})
            step += [
                {"role": "user", "content": with_images(f"[Image returned by {call.name}]", [image])}
                for image in result.images
            ]
        for message in step:
            prompt.add(message)

    # ---- for_each and the agents (SPEC §3.3.32-44)

    async def _each(self, parent: Run, items: list[str], instruction: str, side: str) -> ToolResult:
        """Each item as a sub-task (`_item`), one after another in the parent's turn, then all their results at
        once: one short text per item, one that didn't finish saying why. Nothing is tried twice."""
        out, failed = [], 0
        # Its line in the chat first, then each item's progress on it, its items' lines under it (SPEC
        # §7.4.34-36); `_tools` says how it ended, on the same line. An app from before shows the first words only.
        parent.line = line = f"each-{secrets.token_hex(6)}"
        of = len(items)
        word = "item" if instruction else "mission"
        above = parent.parent.line if parent.parent else ""  # a sub-task's own for_each: under its line
        await self.out.act(parent.account, messages.each_start(of, word), line=line, under=above)
        self._sub(parent, {"name": each.NAME, "of": of})
        try:
            for n, item in enumerate(items, 1):
                await self.out.act_state(parent.account, line, messages.each_progress(n, of, word))
                sub = {"n": n, "of": of, "item": item[:120], "word": word}
                done = await self._item(parent, sub, item, instruction, side)
                failed += not done.ok
                out.append(f"{n}. {item}\n{done.told}")
                if parent.ctx.task.budget.left <= 0 and n < of:  # the rest don't start: the parent ends next
                    parent.line_end = messages.each_stopped(n, of, word)
                    out.append(ITEMS_LEFT.format(Word=word.capitalize(), n=n + 1, of=of, why=NO_STEPS))
                    return ToolResult("\n\n".join(out), error=failed == n)
        except BaseException as e:  # Stop, or the model down: the line says where it ended
            parent.line = ""
            with contextlib.suppress(Exception):
                await self.out.act_state(parent.account, line, messages.each_stopped(len(out), of, word))
            if told := getattr(e, "told", ""):
                out.append(f"{len(out) + 1}. {items[len(out)]}\n{told}")
            e.told = "\n\n".join(out)
            raise
        finally:
            self._sub(parent, None)
        await self._bar(parent)  # its items are done: the bar shows no item running
        return ToolResult("\n\n".join(out), error=failed == len(items))

    async def _agent(self, parent: Run, name: str, side: str, mission: str) -> ToolResult:
        """One mission as the agent `name` on `side` (`_child`), in the parent's turn: an item without the list, with
        a longer result; a `delegate` is one on the parent's own side. Its line in the chat first, its steps' lines
        under it; `_tools` says how it ended, on the same line."""
        parent.line = line = f"sub-{secrets.token_hex(6)}"
        above = parent.parent.line if parent.parent else ""
        await self.out.act(parent.account, messages.agent_start(name, mission), line=line, under=above)
        sub = {"n": 1, "of": 1, "item": mission[:120], "name": name}
        ask = scopes.brief(MISSION, chars=each.AGENT_CHARS, mission=mission)
        self._sub(parent, {"name": name})
        try:
            done = await self._child(name, side, parent, sub, ask)
        except BaseException:
            parent.line = ""
            with contextlib.suppress(Exception):
                await self.out.act_state(parent.account, line, messages.AGENT_STOPPED[name])
            raise
        finally:
            self._sub(parent, None)
        await self._bar(parent)
        if not done.ok and parent.ctx.task.budget.left <= 0:
            parent.line_end = messages.AGENT_STOPPED[name]
        return ToolResult(done.told, error=not done.ok)

    def _sub(self, parent: Run, sub: dict | None) -> None:
        """The sub-tasks a topic's run has started, on its run state (SPEC §3.3): set by its own calls only."""
        if parent.parent is None:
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
            done = await self._child(WAKEUP, scopes.TOPIC, parent, sub, brief, report={})
        finally:
            self._sub(parent, None)
        await self._bar(parent)  # the bar shows no sub-task running
        return done, int(s.get("checks", 0)) + 1

    async def _post_check(
        self,
        account: Account,
        topic: int,
        done: scopes.ChildResult,
        check: dict,
        record: list[str],
        log: context.Log,
        answered=False,
    ) -> None:
        """A wakeup's end, before any model call of its scheduled run (SPEC §4.1): the schedule's state and whether
        its message shows (`background.finish`), the message posted; with no scheduled run after it, what it said is
        added to the topic's log. `check` gets: `skip` (the scheduled run makes no model call: the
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
            check["why"] = done.reason  # on record, said or not
        if text:
            await self.send(account, text)
        partial = "" if done.ok or not done.text else done.told
        if skip and (text or record or partial):
            answer = "\n\n".join(filter(None, [text, partial])) + context.did_note(list(record))
            context.exchange(log, WOKE.format(n=n), answer, time.time(), self.config.timezone)

    async def _followed(
        self,
        account: Account,
        topic: int,
        answer: str,
        asked: str,
        check: dict,
        record: list[str],
        why: str,
    ) -> scopes.ChildResult:
        """A scheduled run's end (SPEC §4.1). Its report is posted already; its own words show as a second message,
        unless it replied NONE. A wakeup that didn't finish was said by its check
        (`_post_check`): then nothing more shows; a follow-up that didn't complete says why (`answer`)."""
        why = why or check.get("why", "")
        said = messages.split_replies(answer)[0].strip()
        if check.get("skip") or said.strip(" .*").upper() == NONE:
            said = ""
        kept = {"why": why} if why else {}
        account.transcript({"kind": "answer", "text": said, "job": "wake", **({} if said else {"quiet": True}), **kept})
        if said:
            await self.send(account, answer)
        session = self.session(account)
        prompt, session.last_prompt = session.last_prompt, None
        told = said or check.get("shown", "")  # sha's own words about a check name no topic
        if told and topic and prompt and not check.get("skip"):
            parts = context.prompt_parts(prompt, session.last_start, self.tool_list(), session.last_tokens)
            window = await self.llm.of(scopes.TOPIC).context_tokens(self.config.context_tokens)
            topics.set_prompt(account, topic, parts, window, session.last_cache, self._history(account, topic))
            await self._topic(account, topic, told, prompt, asked, waits=False)
        return scopes.result(scopes.ERROR if why else scopes.OK, said, why, record)

    async def _item(self, parent: Run, sub: dict, item: str, instruction: str, side: str) -> scopes.ChildResult:
        """One item of a list: a sub-task (`_child`) on `side` given the instruction and the item; with no
        instruction, the item is a whole mission, briefed as an agent's."""
        if instruction:
            ask = scopes.brief(
                ITEM, steps=self.llm.agent_steps, chars=each.ITEM_CHARS, instruction=instruction, item=item
            )
        else:
            ask = scopes.brief(MISSION, chars=each.AGENT_CHARS, mission=item)
        mine = cards.ITEM.set(sub["n"])  # a card it raises says which item's it is (cards.py)
        try:
            done = await self._child("item", side, parent, sub, ask, item=sub["n"])
        finally:
            cards.ITEM.reset(mine)
        return done

    async def _child(self, kind: str, side: str, parent: Run, sub: dict, ask: str, **given) -> scopes.ChildResult:
        """A sub-task, an item's, an agent's and a wakeup's alike: a run of its own whose prompt is the head with its
        own tools (cached when they're its parent's), then a log of its own that starts with `ask`; nothing of the
        topic's log, nothing of any other sub-task. Its step limit: a request's for a wakeup; else `agent_steps`
        steps. One that ends without its answer gets one closing call (`_close`) when the model can be asked, and
        gives back why, with what it wrote itself. Its tools run under the parent's rules and on the
        parent's page (`scopes.TABLE`: the same approvals, shown addresses, opened sites, "always allow", record
        and page). Its records carry `sub`, so the full record nests them under the call. Its result
        (`scopes.ChildResult`): its answer, whole. When the tree ends during it, the exception carries that result as
        its parent reads it (`told`)."""
        wakeup = kind == WAKEUP
        tools = self.tool_list(side, wakeup or parent.wakeup, wakeup)  # as `_spawn` gives it
        head = context.head(tools, side, self.llm.agent_steps)
        # A wakeup's brief opens with the person's Wakeups text; a sub-task's with neither text: its parent, which
        # wrote its brief, read Your Prompt (SPEC §3.5.19-38). Then its date line: when it started (SPEC §4.2.44).
        own = parent.account.wakeup_rules if kind == WAKEUP else ""
        name = f"{TASK.get() or 'run'}-{secrets.token_hex(4)}"
        prompt = context.Prompt(
            head,
            context.log_of(parent.account, parent.ctx.task.topic, name),
            parent.prompt.window,
            rules=own,
            tool_tokens=int(len(json.dumps(tools, ensure_ascii=False)) / context.CHARS_PER_TOKEN),
            scale=self.scale,
        )
        prompt.begin(context.dated({"role": "user", "content": ask}, time.time(), self.config.timezone))

        async def record(entry: dict, inner: dict | None = None) -> None:
            """Its own records carry its `sub`; a sub-task's below it, the path: its `sub` with theirs in it."""
            await parent.record(entry, {**sub, "sub": inner} if inner else sub)

        run = self._spawn(kind, parent.account, prompt, record, parent=parent, sub=sub, side=side, **given)
        task = run.ctx.task
        before = len(task.record)

        def done(outcome: str, text: str = "", reason: str = "", report: dict | None = None) -> scopes.ChildResult:
            return scopes.result(outcome, text, reason, task.record[before:], report)

        asked = False  # a wakeup ends with `report`, asked for once (SPEC §3.5.18)
        steps = self.config.max_model_calls if wakeup else self.llm.agent_steps
        why = messages.STEP_LIMIT
        try:
            try:
                for step in range(steps if wakeup else steps + REFUSED_ROUNDS):
                    last = wakeup and step == steps - 1
                    if last:
                        prompt.add({"role": "user", "content": background.LAST_REPORT})
                    reply, _ = await self._model(run)
                    reports = reply.tool_calls and all(c.name == background.REPORT for c in reply.tool_calls)
                    if last and reply.calls and not (reports and not reply.unparsed_call):
                        break
                    if not reply.tool_calls and wakeup:  # words are no report
                        if asked or last:
                            why = messages.NO_REPORT
                            break
                        asked = True
                        await run.record({"kind": "check", "name": "report"})
                        prompt.add({"role": "user", "content": background.REPORT_RETRY})
                        continue
                    if not reply.tool_calls:
                        if text := messages.split_replies(reply.content or "")[0].strip():
                            return done(scopes.OK, text) if step < steps else done(scopes.ERROR, text, why)
                        why = messages.NO_RESULT if step < steps else why
                        break
                    if step < steps:
                        await self._tools(run, reply)
                    else:
                        for call in reply.tool_calls:
                            prompt.add({"role": "tool", "tool_call_id": call.id, "content": self._no_steps(run)})
                    if task.report:  # the wakeup's outcome: it ends here
                        return done(scopes.OK, task.report["message"], report=task.report)
            except (asyncio.CancelledError, ModelUnavailable):
                raise
            except Exception as e:
                why = why_ended(e, sub=True)
            closing = "" if wakeup else await self._close(run, why)
            return done(scopes.ERROR, closing, why)
        except BaseException as e:
            e.told = done(scopes.ERROR, reason=why_ended(e, sub=True)).told
            raise

    @staticmethod
    def _mission(run: Run) -> str:
        first = run.prompt.log.messages[run.prompt.start].get("content")
        return first if isinstance(first, str) else ""

    def _no_steps(self, run: Run) -> str:
        return NO_STEPS_LEFT.format(mission=self._mission(run))

    async def _close(self, run: Run, why: str) -> str:
        log = run.prompt.log
        context.close_calls(log)
        run.prompt.add({"role": "user", "content": CLOSING.format(why=why, mission=self._mission(run))})
        try:
            reply, _ = await self._model(run)
        except ModelUnavailable:
            raise
        except Exception:
            return ""
        context.close_calls(log)
        return messages.split_replies(reply.content or "")[0].strip()


def with_images(text: str, images: list[Image]) -> list[dict]:
    """A message's content with pictures for the vision model: the person's photos, or a tool's screenshot."""
    parts = [{"type": "text", "text": text}]
    return parts + [{"type": "image_url", "image_url": {"url": f"data:{i.mime};base64,{i.b64}"}} for i in images]


def after_task(prompt: list[dict], answer: str, question: str) -> list[dict]:
    """A question asked at the end of the task's own last request (its title, a summary): the model server's
    cached prompt still matches, so it costs only the new words (SPEC §3.2.36-38)."""
    return [*prompt, {"role": "assistant", "content": answer}, {"role": "user", "content": question}]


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
