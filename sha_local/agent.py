# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""The agent loop (SPEC §3.3): one continuous chat per account, tasks, approvals, commands.

A run (a request, a topic's scheduled run, a sub-task: a scheduled run's wakeup, one item of a list, an agent)
is a `Run`: its prompt, the head and a log that only grows at its end
(`context.Prompt`, SPEC §4), its tools' state, and where its records go. Every run is started in one place
(`_spawn`), its state built from one table (tools/scopes.py: what's the page's, the topic's, the tree's and the
run's own), and gives back one shape of result (`scopes.ChildResult`). The loops share two steps: `_model` (read
what comes from above: the person's message, the tree's budget; call the model, take a refused prompt as a
reason to end, never as the model being down) and `_tools` (run a reply's tool calls, add their results to the
log)."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import logging
import re
import secrets
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Protocol

from . import actions, cards, context, dates, grants, live, logs, messages, pool, rows, skills, titles, topics
from .accounts import TASK, Account, Accounts
from .approvals import ON_PAGE, Approvals
from .config import Config
from .items import Image
from .live import call_numbers
from .llm import ContextOverflow, ModelFailed, ModelUnavailable, Reply
from .policy import addresses
from .remote import Backends, RemoteFailed
from .tools import background, scopes, work
from .tools.registry import Registry, ToolContext, ToolResult

log = logging.getLogger("sha.agent")
CALL: ContextVar[dict] = ContextVar("sha_call")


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
    ) -> None: ...
    # A run's record (SPEC §7.4.37-39): at its start, and at its end with its steps and calls (`counts`)
    async def steps(self, account: Account, counts: tuple[int, int] | None = None) -> None: ...
    # One thing a request does, as it starts or happens. `line`: an id for a line updated later (`act_state`);
    # `under`: the line it's nested under (a sub-task's step, SPEC §7.4.34-36). `running`: it hasn't ended yet;
    # `failed`: the call didn't work
    async def act(
        self,
        account: Account,
        text: str,
        line: str = "",
        under: str = "",
        failed: bool = False,
        why: str = "",
        running: bool = False,
    ) -> None: ...
    async def act_state(
        self, account: Account, line: str, text: str, failed: bool = False, why: str = "", running: bool = False
    ) -> None: ...
    async def note(self, account: Account, text: str) -> None: ...  # the harness telling the person (SPEC §4.1)
    async def step(self, account: Account, event: dict) -> None: ...  # one of its records, as it happens
    async def context(self, account: Account, value: dict) -> None: ...  # a model call, for the context bar (§7.4)
    async def waiting(self, account: Account, queued: list[int]) -> None: ...
    async def unsent(self, account: Account, seq: int, topic: int) -> None: ...
    async def card(self, account: Account, card: dict) -> None: ...
    async def state(self, account: Account, approval_id: str, state: str, topic: int = 0) -> None: ...


@dataclass(frozen=True)
class Waiting:
    topic: int
    text: str
    image: Image | None = None
    seq: int = 0
    reply: bool = False


@dataclass
class Running:
    task: asyncio.Future
    wake: bool = False
    posted: bool = False
    sent: int = 0
    waits: str = ""
    lanes: int = 1
    blocked: int = 0


@dataclass
class Session:
    runs: dict[int, Running] = field(default_factory=dict)
    queue: list[Waiting] = field(default_factory=list)


@dataclass
class LastCall:
    prompt: list[dict]
    tokens: int
    start: int
    cache: dict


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
ROW = "[sha: one mission. Do only this. Reply with its result.]\n{do}\n\nItem: {item}"
PAGE = "\n\n[sha: the item's page, opened.]\n{page}"
ADDRESS = re.compile(r"https?://[^\s<>\"']+")
OPEN = "browser_navigate"
SNAPSHOT = "browser_snapshot"
NOT_RUN = "Not run: the question went first."
NO_ROW = "Row {n}: there is no such row to continue."
ROW_RUNS = "Row {n} runs now."
NOT_EVIDENCE = ("skill_read", "current_time")
HELPER_STEPS = 600
MISSION = "[sha: a mission. Do only this. Reply with its result.]\n{mission}"
GIVEN_TEXT = "\n\n[sha: text {n}, for others, as it goes out.]\n{text}"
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
IMAGE_RETURNED = "[Image returned by"
NONE = "NONE"  # a scheduled run's reply when the report needs no follow-up: nothing is posted
ROWS_LEFT = "Rows {n} to {of} did not start: {why}."
NO_STEPS = "the helper steps of this request are used"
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
        (OutOfSteps, NO_STEPS),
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
    line: str = ""
    gate: asyncio.Semaphore | None = None
    evidence: list[tuple[str, str, str, str]] = field(default_factory=list)
    wakeup: bool = False  # a wakeup, or a sub-task under one
    seat: pool.Claim = field(default_factory=pool.Claim)
    last: LastCall | None = None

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
        self.agent.heard(account)
        await self.agent.out.card(account, card)
        self.agent.run_waits(account, topics.TOPIC.get() or 0, "card")

    async def state(self, account: Account, approval_id: str, state: str, topic: int = 0) -> None:
        await self.agent.out.state(account, approval_id, state, topic)


def unsaid(answer: str) -> bool:
    return answer.strip(" .*").upper() in ("", NONE)


def acted(said: list[dict]) -> bool:
    return any(m.get("tool_calls") for m in said)


class _Pausing:
    def __init__(
        self,
        approvals: Approvals,
        seats: pool.Pool,
        seat: pool.Claim,
        waits: Callable[[str], None],
        blocked: Callable[[int], None],
        browser=None,
    ) -> None:
        self._approvals, self._seats, self._seat, self._waits, self._blocked = approvals, seats, seat, waits, blocked
        self._browser = browser
        self.tally = self
        self.answered = 0

    def lent(self, seat: pool.Claim, browser) -> _Pausing:
        other = _Pausing(self._approvals, self._seats, seat, self._waits, self._blocked, browser)
        other.tally = self.tally
        return other

    async def ask(self, account: Account, kind: str, *args, **kw):
        self._seats.give(self._seat)
        if self._browser is not None and kind not in ON_PAGE:
            self._browser.release()
        self._blocked(1)
        try:
            decision = await self._approvals.ask(account, kind, *args, **kw)
        finally:
            self._blocked(-1)
            self._waits("")
        self.tally.answered += 1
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
        self.working: set[tuple[str, int, int]] = set()
        self.sessions: dict[str, Session] = defaultdict(Session)  # each person's live state, by address
        self.last_activity = time.monotonic()  # a message in or out, a card: `sha install --when-idle` waits on it
        self.last_input = time.time()  # the household's last message or card answer: background checks wait on it
        self.cache = CacheStats()  # the model server's cache hits, by kind of call (SPEC §3.2)
        self.histories: dict[tuple[str, int], list[list]] = {}
        self.spent: dict[str, dict[int, live.Spent]] = {}
        self.scale = 1.0  # real prompt tokens per estimated one, from the server's latest count (context.Prompt)
        self.browser_actions = actions.Browser(self)  # Security → Browser, and the chat commands for it
        self._following: set[asyncio.Task] = set()

    def session(self, account: Account) -> Session:
        return self.sessions[account.address]

    def runs(self) -> list[tuple[str, int, Running]]:
        return [(a, n, r) for a, s in list(self.sessions.items()) for n, r in list(s.runs.items())]

    def running(self, wake: bool) -> list[tuple[str, int]]:
        return [(a, n) for a, n, r in self.runs() if r.wake == wake]

    def tasks(self, account: Account) -> list[asyncio.Future]:
        live = self.sessions.get(account.address)
        return [r.task for r in live.runs.values()] if live else []

    def busy(self) -> bool:
        return any(r.blocked < r.lanes for _, _, r in self.runs())

    def working(self) -> bool:
        return bool(self.runs())

    def heard(self, account: Account) -> None:
        if run := self.session(account).runs.get(topics.TOPIC.get() or 0):
            run.sent += 1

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
    ) -> None:
        self.last_activity = time.monotonic()
        self.heard(account)
        account.transcript({"kind": "out", "text": text, "image": bool(image)})
        await self.out.message(account, text[:20_000], image)

    # ---- inbound

    async def inbound(
        self, account: Account, text: str, image: Image | None = None, topic: int = 0, seq: int = 0, reply: bool = False
    ) -> None:
        """A message the person typed in `topic`, maybe with a photo (already shown on their devices by the
        channel, which chose the topic: the one open in their app, or a new one, SPEC §4.1.23-24)."""
        topic = topic or topics.new(account, first=account.seq)  # every message belongs to a topic (SPEC §4.1)
        token = topics.TOPIC.set(topic)  # what's said straight back (help, stopped) goes in that topic
        try:
            await self._inbound(account, text, image, topic, seq, reply)
        finally:
            topics.TOPIC.reset(token)

    async def _inbound(
        self, account: Account, text: str, image: Image | None, topic: int, seq: int, reply: bool
    ) -> None:
        text = text.strip()
        self._input()
        # A topic checking on its own goes on (2026-11-30: "a bg task shouldn't stop when a message comes"): the
        # message waits for it, as for any run in its topic, and runs right after (`_start`). Only Stop or
        # "stop" in its topic stops it.
        account.transcript({"kind": "user", "text": text, "image": bool(image)})
        if image is not None or reply:
            # A photo or a tapped reply is never a command: it goes to the running task, or starts one (SPEC §6.5).
            await self._start(account, Waiting(topic, text or PHOTO_ONLY, image, seq, reply))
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
        live = self.session(account)
        if topic:
            topics.touch(account, topic)
            if not (topic in live.runs and live.runs[topic].wake):
                topics.answered(account, topic)  # it no longer waits on them
                background.resume(account, topic)
        if topic in live.runs:  # the run never reads it: it runs after it, in the order sent (SPEC §3.3.15-20)
            live.queue.append(message)
            await self._waiting_frame(account)
            return
        self._begin(account, [message])

    def _begin(self, account: Account, messages_of_topic: list[Waiting], job: Job | None = None) -> None:
        topic = messages_of_topic[0].topic
        text = "\n\n".join(m.text for m in messages_of_topic)
        typed = "\n\n".join(m.text for m in messages_of_topic if not m.reply)
        photos = [m.image for m in messages_of_topic if m.image is not None]
        task = asyncio.create_task(self.run(account, text, topic, job, photos, typed))
        self.session(account).runs[topic] = Running(task, wake=job is not None)
        task.add_done_callback(lambda done: self._ended(account, topic, done))

    def _ended(self, account: Account, topic: int, task: asyncio.Future) -> None:
        live = self.session(account)
        if (mine := live.runs.get(topic)) is not None and mine.task is task:
            del live.runs[topic]
        following = asyncio.get_running_loop().create_task(self._next(account))
        self._following.add(following)
        following.add_done_callback(self._following.discard)

    async def _next(self, account: Account) -> None:
        live = self.session(account)
        free = [n for n in dict.fromkeys(m.topic for m in live.queue) if n not in live.runs]
        for topic in free:
            self._begin(account, [m for m in live.queue if m.topic == topic])
            live.queue = [m for m in live.queue if m.topic != topic]
        if free:
            await self._waiting_frame(account)

    async def approval_reply(
        self,
        account: Account,
        approval_id: str,
        decision: str,
        always: bool = False,
    ) -> None:
        account.transcript({"kind": "approval_reply", "id": approval_id, "decision": decision})
        self._input()
        await self.approvals.answer(account, approval_id, decision, always)

    async def stop_topic(self, account: Account, topic: int) -> bool:
        cancelled = await self.cancel_waiting(account, topic)
        if self.runs_in(account, topic):
            await self.stop(account, topic)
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
        await self.stop_all(account)

    async def stop_run_while(self, account: Account, work: Callable[[], Awaitable[None]]) -> None:
        live = self.session(account)
        held, live.queue = live.queue, []
        try:
            await self.stop_all(account)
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
                for topic, run in list(self.session(account).runs.items()):
                    await self.stop(account, topic, quiet=run.wake, said=why)
            except Exception:
                logs.failed(log, "stopping a task failed")

    async def stop(self, account: Account, topic: int, quiet: bool = False, said: str = "") -> None:
        """Cancel the topic's run. `quiet`: say nothing, and wait for it to wind down (Clear history, §3.8.10-15).
        `said`: the words instead of "Stopped.", in the stopped run's topic."""
        run = self.session(account).runs.get(topic)
        if run is None:
            return
        # A scheduled run before its report was posted: its next planned time is said (SPEC §4.1.20)
        scheduled = run.wake and not run.posted
        run.task.cancel()
        if quiet or scheduled:  # wound down: a scheduled run has moved its next time by then
            await asyncio.wait({run.task}, timeout=10)
        if quiet or not topic:
            return
        stopped = self.check_stopped(account, topic) if scheduled else messages.STOPPED
        await self.say_in(account, topic, said or stopped)

    async def stop_all(self, account: Account) -> None:
        await asyncio.gather(*(self.stop(account, n, quiet=True) for n in list(self.session(account).runs)))

    # ---- tasks

    def is_running(self, account: Account) -> bool:
        return bool(self.tasks(account))

    def runs_in(self, account: Account, topic: int) -> bool:
        live = self.sessions.get(account.address)
        return live is not None and topic in live.runs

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

    def run_lanes(self, account: Account, topic: int, lanes: int = 0, blocked: int = 0) -> None:
        if run := self.session(account).runs.get(topic):
            run.lanes, run.blocked = run.lanes + lanes, run.blocked + blocked

    def run_waits(self, account: Account, topic: int, waits: str) -> None:
        if run := self.session(account).runs.get(topic):
            run.waits = "card" if self.approvals.pending_in(account.address, topic) else waits
            self.run_change(account, topic, waits=run.waits)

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
        if self.runs_in(account, n):
            return
        account.transcript({"kind": "wake", "topic": n})
        self._begin(account, [Waiting(n, text)], Job(n))

    async def run(
        self,
        account: Account,
        text: str,
        topic: int = 0,
        job: Job | None = None,
        photos: list[Image] | None = None,
        typed: str = "",
    ) -> None:
        token = topics.TOPIC.set(topic or None)
        try:
            await self._request(account, text, topic, "scheduled" if job else "request", photos or [], typed)
        finally:
            topics.TOPIC.reset(token)

    def waiting_seqs(self, account: Account) -> list[int]:
        live = self.sessions.get(account.address)
        return [m.seq for m in live.queue if m.seq] if live else []

    async def _waiting_frame(self, account: Account) -> None:
        try:
            await self.out.waiting(account, self.waiting_seqs(account))
        except Exception:
            log.warning("couldn't send a waiting message")

    async def _request(
        self, account: Account, text: str, topic: int, kind: str, photos: list[Image], typed: str
    ) -> tuple[scopes.ChildResult, scopes.TaskState | None]:
        # The task's records in the transcript carry its id, so a message's details can be found (SPEC §3.8).
        token = TASK.set(secrets.token_hex(6))
        try:
            return await self._request_body(account, text, topic, kind, photos, typed)
        finally:
            TASK.reset(token)

    async def _request_body(
        self, account: Account, text: str, topic: int, kind: str, photos: list[Image], typed: str
    ) -> tuple[scopes.ChildResult, scopes.TaskState | None]:
        """One request or scheduled run (`kind`), from its first model call to what's kept of it. Its result, the
        same shape for each (`scopes.ChildResult`), and its state. A scheduled run's `text` is its wakeup's brief."""
        at = time.time()  # the message's time: its date line's, in this run and as its turn is kept (SPEC §4.2.44-46)
        wake = kind == "scheduled"
        record: list[str] = []  # what it changed (SPEC §4.2.25)
        steps: list[str] = []
        check: dict = {}  # a scheduled run's check, once its report is posted (`_wakeup`)
        runs: list[Run] = []  # the run, once it started
        # The topic's run, from now to its end (SPEC §3.3 "Run state"): what the app shows, Stop included
        by = "schedule" if wake else "user"
        self.run_mark(account, topic, {"task": TASK.get() or "", "by": by, "since": int(time.time()), "waits": ""})
        try:
            try:
                answer, text, why = await self.solve(
                    account, text, kind, topic, record, check if wake else None, steps, runs, at, photos, typed
                )
            except asyncio.CancelledError:
                self.run_mark(account, topic, None)
                account.transcript({"kind": "stopped"})
                if wake and not check:  # before its report: the check ended early (after it, the report stands)
                    background.interrupted(account, topic)
                if runs:
                    runs[0].prompt.log.release(lambda held: True)
                    context.settle(runs[0].prompt.log, messages.STOPPED)
                raise
            except Exception as e:
                why = why_ended(e)
            # It didn't complete (Stop raises CancelledError above): its reason is its answer, kept and said
            if why:
                answer = messages.not_done(why)
            if runs:
                context.settle(runs[0].prompt.log, answer)
                runs[0].prompt.log.release(lambda held: bool(why) or not unsaid(answer) or acted(held))
            state = runs[0].ctx.task if runs else None
            how = scopes.ERROR if why else scopes.OK
            if not answer.strip() and not wake:
                # After an approved card there may be nothing to add; if they've heard nothing at all, say something
                # (its ✓ lines are something).
                heard = (live := self.session(account).runs.get(topic)) is not None and live.sent > 0
                answer = "" if heard or record else "…"
            self.run_mark(account, topic, None)  # ended: before the answer, so no refresh can land after it
            done = scopes.result(how, answer, why, record)
            if wake:
                if not check:  # the wakeup didn't end (the model down, an error): a check that didn't finish
                    done = scopes.result(scopes.ERROR, "", why or messages.NO_REPORT, record)
                    log = runs[0].prompt.log if runs else context.log_of(account, topic)
                    await self._post_check(account, topic, done, check, record, log)
                root = runs[0] if runs else None
                return await self._followed(account, topic, answer, text, check, record, why, root), state
            if answer or record:
                await self.send(account, answer)
            account.transcript({"kind": "answer", "text": answer, **({"why": why} if why else {})})
            last = runs[0].last if runs else None
            if topic and last and last.tokens:
                parts = context.prompt_parts(last.prompt, last.start, self.tool_list(), last.tokens)
                window = await self.llm.of(scopes.TOPIC).context_tokens(self.config.context_tokens)
                topics.set_prompt(account, topic, parts, window, last.cache, self._history(account, topic))
            # The task's last request, still in the prompt cache: the topic's title is asked at its end, so it
            # costs only its own words (SPEC §3.2.36-38, §5.4, §7.4).
            if answer and topic and last:
                await self._topic(account, topic, answer, runs[0].seat, waits=not why)
            return done, state
        finally:
            if runs:
                self.llm.local.seats.give(runs[0].seat)
                if runs[0].ctx.browser is not None:
                    runs[0].ctx.browser.release()
            self.run_mark(account, topic, None)  # whatever ended it
            if steps:  # its record's numbers, kept for a device that wasn't there live (SPEC §7.4.37)
                with contextlib.suppress(Exception):
                    await self.out.steps(account, counts=(steps.count("model"), steps.count("tool")))
            if topic and runs:  # what the topic was shown, opened and allowed, for its next run (stopped or not)
                grants.save(account, topic, runs[0].ctx.task.grants)

    async def _topic(self, account: Account, topic: int, answer: str, seat: pool.Claim, waits: bool = True) -> None:
        asked = [
            text
            for m in context.log_of(account, topic).messages
            if m.get("role") == "user" and not (text := context.unseen(m)["content"]).startswith(IMAGE_RETURNED)
        ]
        llm = self.llm.of(scopes.PRIVATE_READ)
        try:
            if llm is self.llm.local:
                await llm.seats.take(seat)
            reply = await llm.chat(
                [{"role": "user", "content": titles.ask(asked, answer)}], max_tokens=500, seat=seat, thinking=False
            )
        except (ModelUnavailable, ContextOverflow):
            return
        self.cache.add("title", reply.prompt_tokens, reply.cached_tokens, reply.timings.get("prompt_ms", 0))
        found = titles.parse("" if reply.calls else reply.content or "")
        named = (topics.get(account, topic) or {}).get("named")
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
        typed: str = "",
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
                await self.out.steps(account)
            await self.out.step(account, entry)

        tools = self.tool_list()  # as `_spawn` gives it
        llm = self.llm.of(scopes.TOPIC)
        prompt = context.Prompt(
            context.head(tools, scopes.TOPIC, self.llm.agent_steps),
            context.log_of(account, topic),
            await llm.context_tokens(self.config.context_tokens),
            rules=context.preferences(account.texts, "text"),
            images=llm.images,
            tool_tokens=int(len(json.dumps(tools, ensure_ascii=False)) / context.CHARS_PER_TOKEN),
            scale=self.scale,
        )
        given: dict = {"root": kind, "topic": topic, "record": kept if kept is not None else [], "photos": photos_sent}
        given.update(budget=scopes.Budget(HELPER_STEPS))
        run = self._spawn(kind, account, prompt, record, **given)
        ctx = run.ctx
        if out is not None:
            out.append(run)
        # A link the person sent is theirs, not the model's. A scheduled run's text is its schedule and its
        # wakeup's words: neither shows an address (SPEC §5.2.27); both have what the topic was shown, the
        # addresses its schedule's card or the person approved among them (`_spawn`).
        if not quiet:
            addresses.remember(ctx.task.seen_urls, typed)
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
            if not check["said"] and not run.ctx.task.record:
                prompt.log.hold()
        prompt.begin(context.dated(first, at, self.config.timezone))

        for _ in range(self.config.max_model_calls):
            if not run.called:  # what the model is given, for the run's full record (SPEC §7.4)
                names = [str((t.get("function") or {}).get("name", "")) for t in tools if isinstance(t, dict)]
                await record(context.prompt_record(prompt.messages(), prompt.first, names))
            reply, msgs = await self._model(run)
            numbers = call_numbers(reply)
            run.last = LastCall(msgs, reply.prompt_tokens, prompt.first, {k: numbers[k] for k in ("cached", "new")})
            if not reply.tool_calls:  # it completes (SPEC §3.3.3); a message that came meanwhile starts its own
                return noted(reply.content or "", reply.cut, "\n\n"), text, ""
            # Words with a tool call are said to the person, and the work goes on: talking no longer means ending the
            # task, so the model has no reason to stop and announce a plan. Not in a wakeup.
            said = (reply.content or "").strip()
            if said and not quiet:
                await self.send(account, said)
            await self._tools(run, reply)
        return "", text, messages.STEP_LIMIT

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
        the owners' objects (the tree's page, the topic's grants); a sub-task what the table says of the run it's
        under (`parent`). `given`: what it starts with."""
        if parent is None:
            topic = given.get("topic", 0)
            rank = pool.SCHEDULED if kind == "scheduled" else pool.REQUEST
            seats = self.llm.local.seats

            def waits(what: str) -> None:
                self.run_waits(account, topic, what)

            def blocked(n: int) -> None:
                self.run_lanes(account, topic, blocked=n)

            def browser_waits(what: str) -> None:
                if what:
                    seats.give(seat)
                blocked(1 if what else -1)
                waits(what)

            seat = pool.Claim(account.address, rank, topic, waits)
            lease = pool.Claim(account.address, rank, topic, browser_waits)
            # The browser is reached only through this account's own context (SPEC §3.4).
            browser = self.browser.for_account(account.id, lease) if self.browser else None
            approvals = _Pausing(self.approvals, seats, seat, waits, blocked, browser)

            async def send(message: str, image: Image | None = None) -> None:
                await self.send(account, message, image)

        else:
            browser, approvals, send, seat = parent.ctx.browser, parent.ctx.approvals, parent.ctx.send, parent.seat
        if parent is not None:
            state = scopes.spawn(kind, parent.ctx.task, **given)
        else:
            page = getattr(browser, "page", None)
            # The topic's own, kept from run to run (grants.py): a scheduled run has what the topic was shown and
            # allowed
            held = grants.load(account, topic)
            schedule = (topics.get(account, topic) or {}).get("schedule") if topic else None
            addresses.remember(held.seen_urls, " ".join((schedule or {}).get("addresses") or []))  # SPEC §4.1.55
            state = scopes.spawn(kind, page=page, grants=held, **given)
        ctx = ToolContext(account, approvals, self.config, state, browser, send)
        wakeup = kind == WAKEUP or (parent is not None and parent.wakeup)
        tools = self.tool_list(state.side, wakeup, kind == WAKEUP)
        run = Run(account, ctx, prompt, tools, write, parent=parent, sub=sub, wakeup=wakeup, seat=seat)

        async def given_work(side: str, do: str, items: list[str], texts: tuple[str, ...], serial: bool) -> ToolResult:
            return await self._work(run, side, do, items, texts, serial)

        async def given_more(says: list[tuple[int, str]]) -> ToolResult:
            return await self._more(run, says)

        ctx.work, ctx.more = given_work, given_more
        return run

    def preview(self, account: Account) -> list[dict]:
        """The Prompt pane's tabs: one per side (`scopes.SIDES`), each its prompt (`context.preview`)
        with the tools of the side's first kind and the first message of each kind on it."""
        steps = self.llm.agent_steps
        topic = [
            ("A topic's first message", context.preferences(account.texts, "text"), "(the message)"),
            ("Or a wakeup's first message", context.preferences(account.texts, "wakeups"), "(the wakeup's brief)"),
        ]
        agent = [("A row's first message", "", scopes.brief(ROW, do="(the instruction)", item="(the item)"))]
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
        helper = run.parent is not None
        if helper:
            if tree.budget.left <= 0:
                raise OutOfSteps
            tree.budget.take()
        llm = self.llm.of(run.ctx.task.side)
        try:
            prompt.window = await llm.context_tokens(self.config.context_tokens)
            prompt.images = llm.images
            if not prompt.fits():
                raise context.TooLong(f"{prompt.tokens()} tokens over {prompt.ceiling}")
            msgs = prompt.messages()
            if llm is self.llm.local:
                await llm.seats.take(run.seat)
            async with self._thinking(run):
                reply = await llm.chat(msgs, run.tools, seat=run.seat)
        except ContextOverflow as e:
            if helper:
                tree.budget.give()
            prompt.refused(e.prompt_tokens, e.window)
            self.scale = prompt.scale
            raise context.TooLong(str(e)) from e
        except BaseException:
            if helper:
                tree.budget.give()
            raise
        prompt.counted(reply.prompt_tokens, len(msgs))
        if reply.content or reply.tool_calls:
            prompt.add(context.said(reply.message()))
        self.scale = prompt.scale
        kind = f"{run.kind} {'step' if run.called else 'first'}"
        run.called = True
        run.calls += 1
        self.cache.add(kind, reply.prompt_tokens, reply.cached_tokens, reply.timings.get("prompt_ms", 0))
        topic, spent = run.ctx.task.topic, self._spent(run.account)
        await run.record(model_record(llm.model, reply))
        if topic:
            spent.setdefault(topic, live.Spent()).add(llm.model, reply.usage)
        await self._bar(run, reply, msgs)
        return reply, msgs

    @contextlib.asynccontextmanager
    async def _thinking(self, run: Run):
        """A model call's line (SPEC §7.4.34-36), once it has run THINKING_SHOWN_AFTER seconds on its seat: running
        while the call does, then how long it took. A shorter call has none."""
        start, line = time.monotonic(), f"think-{secrets.token_hex(6)}"
        under = run.parent.line if run.parent else ""
        shown = False

        async def show() -> None:
            nonlocal shown
            await asyncio.sleep(messages.THINKING_SHOWN_AFTER)
            shown = True
            await self.out.act(run.account, messages.THINKING, line=line, under=under, running=True)

        showing = asyncio.create_task(show())
        cut: BaseException | None = None
        try:
            yield
        except BaseException as e:
            cut = e
            raise
        finally:
            if not shown:
                showing.cancel()
            else:
                with contextlib.suppress(Exception):
                    await asyncio.shield(showing)
                    ended = messages.thought(time.monotonic() - start)
                    await self.out.act_state(
                        run.account, line, ended, failed=cut is not None, why=messages.cut_short(cut) if cut else ""
                    )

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
            first = not main.bar
            main.bar = {
                "tokens": reply.prompt_tokens,
                "window": run.prompt.window,
                "parts": context.prompt_parts(msgs, run.prompt.first, run.tools, reply.prompt_tokens),
                **numbers,
            }
            history.append(live.step_point(reply.prompt_tokens, run.prompt.window, numbers, model, first))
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
        told = ""
        if run.parent and run.kind != WAKEUP:
            left = run.calls < self.llm.agent_steps
            told = STEP_LINE.format(n=run.calls + 1, aim=self.llm.agent_steps) if left else self._no_steps(run)
        results: dict[str, list[dict]] = {call.id: [] for call in reply.tool_calls}
        last = reply.tool_calls[-1]

        async def one(call) -> None:
            await self._call(run, call, told if call is last else "", results[call.id])

        apart = [c for c in reply.tool_calls if c.name in messages.SUB_TASK_TOOLS]
        together = [asyncio.create_task(one(c)) for c in apart] if len(apart) > 1 else []
        failed: BaseException | None = None
        try:
            for call in reply.tool_calls:
                if not together or call not in apart:
                    await one(call)
            await asyncio.gather(*together)
        except BaseException as e:
            failed = e
            for task in together:
                task.cancel()
            await asyncio.gather(*together, return_exceptions=True)
        for call in reply.tool_calls:
            for message in results[call.id]:
                run.prompt.add(message)
        if failed is not None:
            raise failed

    async def _call(self, run: Run, call, after_last: str, step: list[dict]) -> None:
        account, ctx = run.account, run.ctx
        before = len(ctx.task.record)
        under = run.parent.line if run.parent else ""
        called = _args(call.arguments)
        line = f"call-{secrets.token_hex(6)}"
        shown = {"line": line, "end": ""}
        mine = CALL.set(shown)
        await self.out.act(account, messages.call_start(call.name, called), line=line, under=under, running=True)
        try:
            if call.name in run.names:
                result = await self.registry.call(call.name, call.arguments, ctx)
            else:
                result = ToolResult(f"There is no tool called {call.name}.", error=True)
        except BaseException as e:
            with contextlib.suppress(Exception):
                ended = shown["end"] or messages.call_line(call.name, called)
                await self.out.act_state(account, line, ended, failed=True, why=messages.cut_short(e))
            if told := getattr(e, "told", ""):
                step.append({"role": "tool", "tool_call_id": call.id, "content": told})
            raise
        finally:
            CALL.reset(mine)
        text = result.text or "(no output)"
        if run.parent is not None and call.name not in NOT_EVIDENCE:
            run.evidence.append((call.name, call.arguments, result.url or ctx.task.page_url, text))
        did = action_lines(ctx.task.record[before:])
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
                **({"did": did} if did else {}),
            }
        )
        called = {**called, **({"url": result.url} if result.url else {})}
        why = messages.failure_why(text, result.why) if result.error else ""
        changed = [] if call.name in messages.SUB_TASK_TOOLS else did
        ended = shown["end"] or (changed[0] if changed else messages.call_line(call.name, called))
        await self.out.act_state(account, line, ended, failed=result.error, why=why)
        for said in changed[1:]:
            await self.out.act(account, said, under=under)
        due = skills.due(ctx.task, call.name)
        skill = "\n\n".join(skills.added(k) for k in due)
        after = "\n\n".join(filter(None, [skill, after_last]))
        if not run.quiet:
            for k in due:
                await self.out.act(account, messages.skill_line(k.name), under=under)
        step.append({"role": "tool", "tool_call_id": call.id, "content": text + (f"\n\n{after}" if after else "")})
        step += [
            {"role": "user", "content": with_images(f"{IMAGE_RETURNED} {call.name}]", [image])}
            for image in result.images
        ]

    async def _work(
        self, parent: Run, side: str, do: str, items: list[str], texts: tuple[str, ...], serial: bool
    ) -> ToolResult:
        listed = rows.new(parent.account, parent.ctx.task.topic, side, do, items, texts)
        return await self._rows(parent, listed, {}, serial)

    async def _more(self, parent: Run, says: list[tuple[int, str]]) -> ToolResult:
        account, topic = parent.account, parent.ctx.task.topic
        kept = rows.load(account, topic)
        for n, _ in says:
            if n not in kept or kept[n].state == rows.WAITING:
                return ToolResult(NO_ROW.format(n=n), error=True)
            if (account.id, topic, n) in self.working:
                return ToolResult(ROW_RUNS.format(n=n), error=True)
        return await self._rows(parent, [kept[n] for n in dict(says)], dict(says))

    async def _rows(
        self, parent: Run, listed: list[rows.Row], says: dict[int, str], serial: bool = False
    ) -> ToolResult:
        account, topic, side = parent.account, parent.ctx.task.topic, listed[0].side
        of, size = len(listed), self.llm.local.seats.size()
        width = 1 if serial else min(of, size)
        parent.gate = parent.gate or asyncio.Semaphore(size)
        shown = CALL.get()
        line, ended, waiting, began = shown["line"], 0, iter(listed), set()

        async def progress() -> None:
            await self.out.act_state(account, line, messages.work_line(side, ended, of, width), running=True)

        async def worker() -> None:
            nonlocal ended
            shared = self._worker(parent, line) if serial else None
            try:
                for row in waiting:
                    if parent.ctx.task.budget.left <= 0:
                        return
                    began.add(row.n)
                    async with parent.gate:
                        await self._row(parent, row, line, of, says.get(row.n, ""), shared)
                    ended += 1
                    await progress()
            finally:
                if shared is not None:
                    self._lend(shared)

        await progress()
        self._sub(parent, {"name": work.NAME, "of": of})
        self._lend(parent)
        self.run_lanes(account, topic, lanes=width - 1)
        workers = [asyncio.create_task(worker()) for _ in range(width)]
        try:
            await asyncio.gather(*workers)
        except BaseException as e:
            for w in workers:
                w.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            shown["end"] = messages.work_stopped(side, ended, of)
            e.told = "\n\n".join(row.told for row in listed if row.n in began)
            raise
        finally:
            self.run_lanes(account, topic, lanes=1 - width)
            self._sub(parent, None)
        out = [row.told for row in listed if row.n in began]
        left = [row.n for row in listed if row.n not in began]
        if left:
            shown["end"] = messages.work_stopped(side, ended, of)
            out.append(ROWS_LEFT.format(n=left[0], of=left[-1], why=NO_STEPS))
        else:
            shown["end"] = messages.work_line(side, ended, of, width)
        await self._bar(parent)
        return ToolResult("\n\n".join(out), error=all(row.state == rows.STOPPED for row in listed))

    async def _row(
        self, parent: Run, row: rows.Row, line: str, of: int, say: str = "", shared: Run | None = None
    ) -> None:
        account, topic = parent.account, parent.ctx.task.topic
        sub = {"n": row.n, "of": of, "item": row.item[:120], "word": "row"}
        said = messages.row_line(row.n, row.item)
        worker = shared or self._worker(parent, "")
        worker.line = f"{line}-{row.n}"
        await self.out.act(account, said, line=worker.line, under=line, running=True)
        ask = scopes.brief(ROW, do=row.do, item=row.item) if row.do else scopes.brief(MISSION, mission=row.item)
        ask += given_texts(row.texts)
        named = ADDRESS.findall(row.item) if row.side == scopes.WEB else []
        first = named[0].rstrip(".,;:)") if len(named) == 1 else ""
        if shared is not None and shared.ctx.task.page_url:
            first = SNAPSHOT
        asked, row.log = row.state == rows.ASKS, row.log or f"{TASK.get() or 'run'}-{secrets.token_hex(4)}"
        mine = cards.ITEM.set(row.n)
        row.state = rows.RUNNING
        evidence: list[tuple[str, str, str, str]] = []
        self.working.add((account.id, topic, row.n))

        def kept(state: str, text: str) -> None:
            row.state, row.said = state, text
            row.sources = list(dict.fromkeys([*row.sources, *sources(row.side, evidence)]))
            row.address = next((url for _, _, url, _ in reversed(evidence) if url), row.address)
            rows.save(account, topic, row)

        try:
            done = await self._child(
                "item",
                row.side,
                worker,
                sub,
                ask,
                row.address if say else first,
                evidence,
                row.log,
                say,
                asked,
                item=row.n,
                texts=row.texts,
            )
        except BaseException as e:
            kept(rows.STOPPED, getattr(e, "told", ""))
            with contextlib.suppress(Exception):
                await self.out.act_state(account, worker.line, said, failed=True, why=messages.cut_short(e))
            raise
        finally:
            self.working.discard((account.id, topic, row.n))
            cards.ITEM.reset(mine)
            if shared is None:
                self._lend(worker)
        if done.outcome == scopes.ASKS:
            kept(rows.ASKS, done.told)
            await self.out.act_state(account, worker.line, messages.row_asks(row.n, done.text))
            return
        kept(rows.DONE if done.ok else rows.STOPPED, done.told)
        await self.out.act_state(
            account, worker.line, noted(said, done.ok and done.cut), failed=not done.ok, why=done.reason
        )

    def _lend(self, run: Run) -> None:
        self.llm.local.seats.give(run.seat)
        if run.ctx.browser is not None:
            run.ctx.browser.release()

    def _worker(self, parent: Run, line: str) -> Run:
        ctx, account, topic = parent.ctx, parent.account, parent.ctx.task.topic
        seats = self.llm.local.seats

        def waits(what: str) -> None:
            if what:
                seats.give(seat)
            self.run_lanes(account, topic, blocked=1 if what else -1)

        seat = pool.Claim(account.address, pool.EXTRA, topic)
        lease = pool.Claim(account.address, pool.EXTRA, topic, waits)
        browser = self.browser.for_account(account.id, lease) if self.browser else None
        task = scopes.on_page(ctx.task, browser.page if browser else scopes.Page())
        ctx = dataclasses.replace(ctx, approvals=ctx.approvals.lent(seat, browser), task=task, browser=browser)
        return Run(
            account,
            ctx,
            parent.prompt,
            parent.tools,
            parent.record,
            parent=parent,
            line=line,
            wakeup=parent.wakeup,
            seat=seat,
        )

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
        if run := self.session(account).runs.get(topic):
            run.posted = True
        self.run_change(account, topic, posted=True)
        skip = not (done.ok and how)
        shown = report if show == "report" else ""
        check.update(posted=True, skip=skip, shown=shown, said=bool(text), record_at=len(record))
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
        root: Run | None,
    ) -> scopes.ChildResult:
        """A scheduled run's end (SPEC §4.1). Its report is posted already; its own words show as a second message,
        unless it replied NONE. A wakeup that didn't finish was said by its check
        (`_post_check`): then nothing more shows; a follow-up that didn't complete says why (`answer`)."""
        why = why or check.get("why", "")
        said = answer.strip()
        if check.get("skip") or unsaid(said):
            said = ""
        kept = {"why": why} if why else {}
        account.transcript({"kind": "answer", "text": said, "job": "wake", **({} if said else {"quiet": True}), **kept})
        if said:
            await self.send(account, answer)
        last = root.last if root else None
        told = said or check.get("shown", "")  # sha's own words about a check name no topic
        if told and topic and last and not check.get("skip"):
            parts = context.prompt_parts(last.prompt, last.start, self.tool_list(), last.tokens)
            window = await self.llm.of(scopes.TOPIC).context_tokens(self.config.context_tokens)
            topics.set_prompt(account, topic, parts, window, last.cache, self._history(account, topic))
            await self._topic(account, topic, told, root.seat, waits=False)
        return scopes.result(scopes.ERROR if why else scopes.OK, said, why, record)

    async def _child(
        self,
        kind: str,
        side: str,
        parent: Run,
        sub: dict,
        ask: str,
        opens: str = "",
        evidence: list | None = None,
        log: str = "",
        say: str = "",
        asked: bool = False,
        **given,
    ) -> scopes.ChildResult:
        """A sub-task, an item's, an agent's and a wakeup's alike: a run of its own whose prompt is the head with its
        own tools (cached when they're its parent's), then a log of its own that starts with `ask`; nothing of the
        topic's log, nothing of any other sub-task. Its step limit: a request's for a wakeup; else `agent_steps`
        steps. One that ends without its answer gets one closing call (`_close`) when the model can be asked, and
        gives back why, with what it wrote itself. Its tools run under the parent's rules and on the parent's page,
        or an extra sub-task's own (`scopes.TABLE`: the same approvals, shown addresses, opened sites and "always
        allow"; its record goes to the parent's too). Its records carry `sub`, so the full record nests them under
        the call. Its result (`scopes.ChildResult`): its answer, whole. When the tree ends during it, the exception
        carries that result as its parent reads it (`told`)."""
        wakeup = kind == WAKEUP
        tools = self.tool_list(side, wakeup or parent.wakeup, wakeup)  # as `_spawn` gives it
        head = context.head(tools, side, self.llm.agent_steps, wakeup)
        # A wakeup's brief opens with the person's texts for a wakeup; a sub-task's with none: its parent, which
        # wrote its brief, read them. Then its date line: when it started.
        own = context.preferences(parent.account.texts, "wakeups") if kind == WAKEUP else ""
        name = log or f"{TASK.get() or 'run'}-{secrets.token_hex(4)}"
        prompt = context.Prompt(
            head,
            context.log_of(parent.account, parent.ctx.task.topic, name),
            parent.prompt.window,
            rules=own,
            tool_tokens=int(len(json.dumps(tools, ensure_ascii=False)) / context.CHARS_PER_TOKEN),
            scale=self.scale,
        )

        async def record(entry: dict, inner: dict | None = None) -> None:
            await parent.record(entry, {**sub, "sub": inner} if inner else sub)

        run = self._spawn(kind, parent.account, prompt, record, parent=parent, sub=sub, side=side, **given)
        task = run.ctx.task
        if evidence is not None:
            run.evidence = evidence
        if opens and OPEN in run.names:
            name, given = (SNAPSHOT, {}) if opens == SNAPSHOT else (OPEN, {"url": opens})
            page = await self.registry.call(name, given, run.ctx)
            run.evidence.append((name, json.dumps(given), page.url or task.page_url, page.text))
            await run.record(
                {
                    "kind": "tool",
                    "name": name,
                    "label": "",
                    "args": opens,
                    "result": page.text[:RECORD_RESULT_CHARS],
                    "error": page.error,
                }
            )
            ask, say = ask + scopes.brief(PAGE, page=page.text), say and say + scopes.brief(PAGE, page=page.text)
        open_calls = context.open_calls(prompt.log)
        if say and asked and open_calls:
            prompt.add({"role": "tool", "tool_call_id": open_calls[0], "content": scopes.brief("{say}", say=say)})
        elif say:
            context.close_calls(prompt.log)
            prompt.add(
                context.dated(
                    {"role": "user", "content": scopes.brief("{say}", say=say)}, time.time(), self.config.timezone
                )
            )
        else:
            prompt.begin(context.dated({"role": "user", "content": ask}, time.time(), self.config.timezone))

        def done(
            outcome: str, text: str = "", reason: str = "", report: dict | None = None, cut: bool = False
        ) -> scopes.ChildResult:
            return scopes.result(outcome, text, reason, task.record, report, cut)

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
                        if text := (reply.content or "").strip():
                            return done(scopes.OK if step < steps else scopes.ERROR, text, why, cut=reply.cut)
                        why = messages.NO_RESULT if step < steps else why
                        break
                    question = next(
                        (
                            q
                            for c in reply.tool_calls
                            if c.name == work.ASK and (q := _args(c.arguments).get("question"))
                        ),
                        "",
                    )
                    if question and step < steps and not wakeup:
                        asking = next(c for c in reply.tool_calls if c.name == work.ASK)
                        for call in reply.tool_calls:
                            if call is not asking:
                                prompt.add({"role": "tool", "tool_call_id": call.id, "content": NOT_RUN})
                        shown = {"args": _short(asking.arguments), "result": "", "error": False}
                        await run.record({"kind": "tool", "name": work.ASK, "label": "", **shown})
                        return done(scopes.ASKS, str(question).strip())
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
            closing = None if wakeup else await self._close(run, why)
            text = (closing.content or "").strip() if closing else ""
            answered = why == messages.NO_RESULT and text
            return done(scopes.OK if answered else scopes.ERROR, text, why, cut=bool(text) and closing.cut)
        except BaseException as e:
            e.told = done(scopes.ERROR, reason=why_ended(e, sub=True)).told
            raise

    @staticmethod
    def _mission(run: Run) -> str:
        first = run.prompt.log.messages[run.prompt.start].get("content")
        return first if isinstance(first, str) else ""

    def _no_steps(self, run: Run) -> str:
        return NO_STEPS_LEFT.format(mission=self._mission(run))

    async def _close(self, run: Run, why: str) -> Reply | None:
        log = run.prompt.log
        context.close_calls(log)
        run.prompt.add({"role": "user", "content": CLOSING.format(why=why, mission=self._mission(run))})
        try:
            reply, _ = await self._model(run)
        except ModelUnavailable:
            raise
        except Exception:
            return None
        context.close_calls(log)
        return reply


def sources(side: str, evidence: list[tuple[str, str, str, str]]) -> list[str]:
    if side == scopes.WEB:
        read = [url for _, _, url, _ in evidence if url]
    else:
        read = [
            f"{name} {' '.join(f'{k}={v}' for k, v in _args(args).items())}".strip() for name, args, _, _ in evidence
        ]
    return [f"Read: {r}" for r in dict.fromkeys(read)]


def given_texts(texts: tuple[str, ...]) -> str:
    return "".join(scopes.brief(GIVEN_TEXT, n=n, text=text) for n, text in enumerate(texts, 1))


def noted(text: str, cut: bool, between: str = " ") -> str:
    return f"{text}{between}({scopes.CUT})".strip() if cut else text


def with_images(text: str, images: list[Image]) -> list[dict]:
    """A message's content with pictures for the vision model: the person's photos, or a tool's screenshot."""
    parts = [{"type": "text", "text": text}]
    return parts + [{"type": "image_url", "image_url": {"url": f"data:{i.mime};base64,{i.b64}"}} for i in images]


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
