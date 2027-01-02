# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""The agent loop: one continuous chat per account, tasks, approvals, commands.

A run (a request or a topic's scheduled run) is a `Run`: its prompt, the head and a log that only grows at its end
(`context.Prompt`), its tools' state, and where its records go. The loop has two steps: `_model` (call the
assistant's model, take a refused prompt as a reason to end, never as the model being down) and `_tools` (run a
reply's tool calls, add their results to the log). A fetch call (`_fetch`) runs its tool with the assistant's exact
arguments, then the reader makes its report, one call for each piece of the result (`_read`): the assistant gets the
report, never the result."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import math
import secrets
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Protocol

from . import (
    actions,
    blacklist,
    cards,
    context,
    dates,
    grants,
    injection,
    live,
    logs,
    markers,
    messages,
    pool,
    reading,
    skills,
    titles,
    topics,
)
from .accounts import TASK, Account, Accounts, parsed
from .approvals import ON_PAGE, Approvals, Decision
from .config import Config
from .items import Image
from .llm import ANSWER_TOKENS, READER_SAMPLING, REPLY_TOKENS, ContextOverflow, ModelFailed, ModelUnavailable, Reply
from .policy import addresses
from .remote import WEB_EFFORT, Backends, RemoteFailed
from .tools import background, knowledge, scopes
from .tools import work as work_tool
from .tools.registry import (
    EXTRACT_FORM,
    FAILED,
    FILTER,
    FROM,
    Outside,
    Registry,
    ToolContext,
    ToolResult,
    brief_of,
)
from .vault import Moved

log = logging.getLogger("sha.agent")
UNASKED: ContextVar[list | None] = ContextVar("sha_unasked", default=None)
MUTED: ContextVar[bool] = ContextVar("sha_muted", default=False)
LINES = ("act", "act_state", "step", "steps", "context")


MAX_RECORDED = 20_000  # characters of a model call's text or thinking kept in the transcript
RECORD_RESULT_CHARS = 4_000


def model_record(model: str, reply) -> dict:
    """One model call, for the message's details: what it wrote, its thinking, the tools it called."""
    hide = lambda t: (t or "")[:MAX_RECORDED]  # noqa: E731
    return {
        "kind": "model",
        "model": model,
        "text": hide(reply.content),
        "reasoning": hide(reply.reasoning),
        # Each call's label in the person's words: what the run's full record says it's doing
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
    ) -> int: ...
    # A run's record: at its start with the user messages it reads (`reads`), and at its end with its steps and
    # calls (`counts`)
    async def steps(
        self,
        account: Account,
        counts: tuple[int, int] | None = None,
        usage: dict | None = None,
        reads: list[int] | None = None,
    ) -> None: ...
    # One thing a request does, as it starts or happens. `line`: an id for a line updated later (`act_state`);
    # `under`: the line it's nested under (a sub-task's step). `running`: it hasn't ended yet;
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
    async def note(self, account: Account, text: str) -> None: ...  # the harness telling the person
    async def uncompressed(self, account: Account, topic: int, text: str, why: str = "") -> None: ...
    async def step(self, account: Account, event: dict) -> None: ...  # one of its records, as it happens
    async def context(self, account: Account, value: dict) -> None: ...  # a model call, for the context bar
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
    device: str = ""  # the device whose voice page made it (said, or touched): that page reads the answer aloud
    at: float = field(default_factory=time.time)


@dataclass
class Running:
    task: asyncio.Future
    wake: bool = False
    reads: list[int] = field(default_factory=list)
    device: str = ""  # of its first message (`Waiting.device`)
    stop_says: str | None = None
    sent: int = 0
    waits: str = ""
    lanes: int = 1
    blocked: int = 0
    titling: bool = False
    extra_waiting: int = 0


@dataclass
class Session:
    runs: dict[int, Running] = field(default_factory=dict)
    queue: list[Waiting] = field(default_factory=list)


STOP_WORDS = {"stop", "cancel", "stop it", "stop that"}
PHOTO_ONLY = "(sent a photo)"


WOKE = "[This topic woke up on its own, check {n}]"  # a check's report, as later runs in the topic see it


@dataclass(frozen=True)
class Job:
    """A run the person didn't start: a topic's scheduled run. It shows no "working…", only what it
    does (its ✓ lines and cards, in the topic); its wakeup's report and its schedule decide what of the check
    reaches the chat (`background.finish`)."""

    topic: int


@dataclass
class CacheStats:
    """How much of each model call's prompt the model server had cached, by kind of call:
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


READER_CALLS = 600
NONE = "NONE"  # a scheduled run's reply when the report needs no follow-up: nothing is posted
NO_CALLS = "this request has no reader calls left"
NO_TEXT = "the reader gave no text"
NO_ROOM = "the result is too large for the reader"
NOT_READ = "Not read: {why}."
WEB_STEPS = 12
WEB_REPLY_TOKENS = 4096
WEB_AGENTS = 8
WEB_STEP_BUDGET = 600
ITEM = (
    "[sha: the next lines are the instruction and the item. Do only the instruction, for this item only. "
    "Reply with the report.]\n{do}\n\nItem: {item}"
)
ITEM_SHOWN = 60
NO_STEPS_LEFT = (
    "[sha: no calls are left. Make no tool call. Reply with the report: what was done, what was read and what is "
    "not done.]"
)
WORK_ANSWER = (
    "The rules for the answer: each thing of the reports in a line of its own, with its source, none left out. Only "
    "what a report says: a thing that a page does not state is said so, never guessed. Options of a report go to "
    "the user to select."
)
NO_WEB_STEPS = "the web agents of this request have no calls left"
STOPPED_BY_ASSISTANT = "the assistant stopped it"
RUN_ENDED = "the run of the assistant ended"
NOT_ENDED = "Items not ended: {numbers}."
NEW_WORK = " Call work_wait or work_stop before a new work call."
ONLY_THESE = " work_stop takes only these numbers."
ALL_ENDED = "Every item ended, and the results gave each report."
NO_REPORT = "the web agent gave no report"
LAST_STEP = (
    "[sha: this request has no steps left. Make no tool call. Answer the user with what the results give, and say "
    "what is not done.]"
)
ALIKE_STEPS = 5
EMPTY_STEPS = 3
KNOWLEDGE_STEPS = 2
STALLS_TO_END = 2
KNOWLEDGE_WRITES = ("knowledge_add", "knowledge_delete")
PAGING_ARGUMENTS = {"first", "skip", "page"}
NEXT_PART_TOOLS = {work_tool.WAIT}
STALL_END = "answer with what the results give and say what is missing, or use a different tool.]"
ALIKE = (
    "[sha: {n} steps in a row called {tool} with nearly the same arguments. When the results give nothing new, "
    "stop: " + STALL_END
)
NOTHING = "[sha: {n} steps in a row returned nothing. Stop: " + STALL_END
KNOWLEDGE_ONLY = (
    "[sha: {n} steps in a row only changed the knowledge. Change it only in a step with other calls. Now " + STALL_END
)
NO_APPROVAL = "Not run: the schedule has no approval for “{title}”."
WATCH_CALL = "Call {n}: {tool} {args}"
RESTARTED = "Not read: sha restarted."


COMPRESSION = "compression"


class OutOfCalls(Exception):
    pass


class NoGist(Exception):
    pass


class Ended(Exception):
    """A result ends the run of the agent that made the call (`ToolResult.ends`): its reason."""

    def __init__(self, why: str) -> None:
        super().__init__(why)
        self.why = why


def why_ended(e: BaseException) -> str:
    """Why a run didn't complete, as the text it keeps and says."""
    if isinstance(e, Ended):
        log.info("run ended by a result")
        return e.why
    if isinstance(e, RemoteFailed):
        log.error("run ended: %s", e.why)
        return e.why
    for kind, why in (
        (ModelFailed, messages.MODEL_FAILED),  # before ModelUnavailable: it is one
        (ModelUnavailable, messages.MODEL_DOWN),
        (context.TooLong, messages.TOO_LONG),
        (ContextOverflow, messages.TOO_LARGE),
        (NoGist, messages.NO_GIST),
    ):
        if isinstance(e, kind):
            log.error("run ended: %s: %s", why, type(e).__name__)
            return why
    logs.failed(log, "run failed")
    return messages.FAILED


@dataclass
class Tab:
    ctx: ToolContext
    seen: reading.Tab = field(default_factory=reading.Tab)


@dataclass
class Fetched:
    result: ToolResult
    ctx: ToolContext
    number: int = 0
    address: str = ""
    changes: str = ""


@dataclass
class Stall:
    """The one place that sees a run repeat itself. Each call of a step is told to it; at the end of the step it
    gives the line for the model, and again after as many more steps of the same row: at ALIKE_STEPS steps in a
    row whose calls are each like a call of the step before (the same tool, one argument different at most and
    not the place in a list; knowledge changes left out), at EMPTY_STEPS steps in a row whose calls all failed or
    found nothing, or at KNOWLEDGE_STEPS steps in a row that only changed the knowledge. `fired`: how many lines it
    gave."""

    step: list[tuple[str, dict, bool]] = field(default_factory=list)
    before: list[tuple[str, dict]] = field(default_factory=list)
    alike: int = 1
    nothing: int = 0
    knowledge: int = 0
    fired: int = 0

    def saw(self, name: str, args: dict, nothing: bool) -> None:
        self.step.append((name, args, nothing))

    def line(self) -> str:
        calls = [(name, args) for name, args, _ in self.step if name not in KNOWLEDGE_WRITES]
        only_knowledge = bool(self.step) and not calls
        self.knowledge = self.knowledge + 1 if only_knowledge else 0
        if not only_knowledge:
            repeats = bool(calls) and all(any(alike(call, old) for old in self.before) for call in calls)
            self.alike = self.alike + 1 if repeats else 1
            self.before = calls
        self.nothing = self.nothing + 1 if self.step and all(nothing for *_, nothing in self.step) else 0
        self.step = []
        said = ""
        if self.alike % ALIKE_STEPS == 0 and not only_knowledge:
            said = ALIKE.format(n=ALIKE_STEPS, tool=calls[0][0])
        elif self.nothing and self.nothing % EMPTY_STEPS == 0:
            said = NOTHING.format(n=EMPTY_STEPS)
        elif self.knowledge and self.knowledge % KNOWLEDGE_STEPS == 0:
            said = KNOWLEDGE_ONLY.format(n=KNOWLEDGE_STEPS)
        self.fired += bool(said)
        return said

    @property
    def ends(self) -> bool:
        return self.fired >= STALLS_TO_END


def alike(call: tuple[str, dict], old: tuple[str, dict]) -> bool:
    (name, args), (old_name, old_args) = call, old
    changed = {k for k in args.keys() | old_args.keys() if args.get(k) != old_args.get(k)}
    next_part = name in NEXT_PART_TOOLS or changed & PAGING_ARGUMENTS
    return name == old_name and len(changed) <= 1 and not next_part


@dataclass
class Item:
    """An item of a work call whose report the assistant does not have: the task of its web agent, and why it was
    stopped, set by the one place that cancels that task (`Agent._stop_items`)."""

    task: asyncio.Future
    stopped: str = ""


@dataclass
class Run:
    """One model loop of the assistant: a person's request or a topic's scheduled run."""

    account: Account
    ctx: ToolContext
    prompt: context.Prompt
    tools: list[dict]
    record: Callable[[dict], Awaitable[None]]  # a record of the run: to the transcript and its full record, live
    agent: str = scopes.TOPIC
    sub: dict | None = None
    top: Run | None = None
    read: list[str] = field(default_factory=list)
    called: bool = False  # its first model call was made
    calls: int = 0  # its model calls so far: its steps
    maker: str = "assistant"  # whose steps its model calls are in the topic's list
    stepped: set[str] = field(default_factory=set)  # the makers it has a step of in the topic's list
    bar: dict = field(default_factory=dict)  # the topic's context bar: written by `_bar` alone
    tabs: dict[int, Tab] = field(default_factory=dict)
    items: dict[int, Item] = field(default_factory=dict)
    item_done: bool = False  # an item of its work call ended done
    gate: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(WEB_AGENTS))
    seat: pool.Claim = field(default_factory=pool.Claim)
    stall: Stall = field(default_factory=Stall)
    compressed: bool = False
    spent: live.Spent = field(default_factory=live.Spent)
    last_prompt_tokens: int = 0
    counts_unsent: bool = False
    closing_line: int = 0
    closed_at: float = 0.0

    def closed(self, line: int) -> None:
        if line and not self.closing_line:
            self.closing_line, self.closed_at = line, time.monotonic()

    def closing_usage(self, started: float) -> dict | None:
        if not (self.closing_line and self.spent.models):
            return None
        return {
            "msg": self.closing_line,
            "took": round(self.closed_at - started, 1),
            **({"context": self.last_prompt_tokens} if self.last_prompt_tokens else {}),
            "models": self.spent.rows(),
        }

    @property
    def names(self) -> set[str]:
        """The tools it was given: no other runs for it."""
        return {str((t.get("function") or {}).get("name", "")) for t in self.tools}

    @property
    def kind(self) -> str:
        return self.ctx.task.kind

    @property
    def quiet(self) -> bool:
        """Nobody is there (a scheduled run): no "working…", no skill lines in the chat."""
        return not self.ctx.task.attended


class _Unasked:
    """The approvals of a check: nobody is asked. What it would have asked is kept for the call's report."""

    def __init__(self, approvals) -> None:
        self._approvals = approvals

    def lent(self, seat, browser) -> _Unasked:
        return self

    async def ask(self, account: Account, kind: str, title: str = "", *args, covered=None, **kw):
        if covered and (decision := covered()):
            return decision
        if (asked := UNASKED.get()) is not None:
            asked.append(title)
        return Decision(False, reason="declined")

    def __getattr__(self, name):
        return getattr(self._approvals, name)


class _Lines:
    def __init__(self, out: AgentOut) -> None:
        self._out = out

    def __getattr__(self, name: str):
        real = getattr(self._out, name)
        if name not in LINES:
            return real

        async def unless_muted(*args, **kw):
            if not MUTED.get():
                await real(*args, **kw)

        return unless_muted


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

    def lent(self, seat: pool.Claim, browser) -> _Pausing:
        return _Pausing(self._approvals, self._seats, seat, self._waits, self._blocked, browser)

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
        self.out = _Lines(out)
        self.browser = browser
        self.approvals = Approvals(_Counted(self))
        self.sessions: dict[str, Session] = defaultdict(Session)  # each person's live state, by address
        self.last_activity = time.monotonic()  # a message in or out, a card: `sha install --when-idle` waits on it
        self.cache = CacheStats()  # the model server's cache hits, by kind of call
        self.spent: dict[str, dict[int, live.Spent]] = {}
        self.scale = 1.0  # real prompt tokens per estimated one, from the server's latest count (context.Prompt)
        self.browser_actions = actions.Browser(self)  # Security → Browser, and the chat commands for it
        self._following: set[asyncio.Task] = set()
        self.tools_ready = asyncio.Event()
        self.tools_ready.set()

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

    def asker(self, account: Account) -> str:
        """The device that the run of the present topic answers, "" for a run that answers no one device."""
        run = self.session(account).runs.get(topics.TOPIC.get() or 0)
        return run.device if run else ""

    def _input(self) -> None:
        self.last_activity = time.monotonic()

    # ---- outbound

    async def send(
        self,
        account: Account,
        text: str,
        image: Image | None = None,
    ) -> int:
        self.last_activity = time.monotonic()
        self.heard(account)
        account.transcript({"kind": "out", "text": text, "image": bool(image)})
        return await self.out.message(account, text[:20_000], image) or 0

    # ---- inbound

    async def inbound(
        self,
        account: Account,
        text: str,
        image: Image | None = None,
        topic: int = 0,
        seq: int = 0,
        reply: bool = False,
        device: str = "",
    ) -> None:
        """A message the person typed in `topic`, maybe with a photo (already shown on their devices by the
        channel, which chose the topic: the one open in their app, or a new one). `device`: the device whose voice
        page made it."""
        topic = topic or topics.new(account, first=account.seq)  # every message belongs to a topic
        token = topics.TOPIC.set(topic)  # what's said straight back (help, stopped) goes in that topic
        try:
            await self._inbound(account, text, image, topic, seq, reply, device)
        finally:
            topics.TOPIC.reset(token)

    async def _inbound(
        self, account: Account, text: str, image: Image | None, topic: int, seq: int, reply: bool, device: str
    ) -> None:
        text = text.strip()
        self._input()
        # A topic checking on its own goes on (2026-11-30: "a bg task shouldn't stop when a message comes"): the
        # message waits for it, as for any run in its topic, and runs right after (`_start`). Only Stop or
        # "stop" in its topic stops it.
        account.transcript({"kind": "user", "text": text, "image": bool(image)})
        if image is not None or reply:
            # A photo or a tapped reply is never a command: it goes to the running task, or starts one.
            await self._start(account, Waiting(topic, text or PHOTO_ONLY, image, seq, reply, device))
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
        await self._start(account, Waiting(topic, text, None, seq, device=device))

    async def _start(self, account: Account, message: Waiting) -> None:
        topic = message.topic
        live = self.session(account)
        if topic:
            topics.touch(account, topic)
            if not (topic in live.runs and live.runs[topic].wake):
                topics.answered(account, topic)
                background.resume(account, topic)
        if running := live.runs.get(topic):  # the run never reads it: it runs after it, in the order sent; in a
            # voice topic the run ends now, with no closing line, so the message is what sha works on next; a wakeup
            # goes on there too, so what it was to say is said
            if running.titling:
                running.task.cancel()
            live.queue.append(message)
            await self._waiting_frame(account)
            if topics.is_voice(account, topic) and not running.wake:
                await self.stop(account, topic, quiet=True)
            return
        self._begin(account, [message])

    def _begin(self, account: Account, messages_of_topic: list[Waiting], job: Job | None = None) -> None:
        topic = messages_of_topic[0].topic
        text = "\n\n".join(m.text for m in messages_of_topic)
        typed = "\n\n".join(m.text for m in messages_of_topic if not m.reply)
        photos = [m.image for m in messages_of_topic if m.image is not None]
        task = asyncio.create_task(self.run(account, text, topic, job, photos, typed, messages_of_topic[0].at))
        reads = [m.seq for m in messages_of_topic if m.seq]
        device = messages_of_topic[0].device
        self.session(account).runs[topic] = Running(task, wake=job is not None, reads=reads, device=device)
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
    ) -> None:
        account.transcript({"kind": "approval_reply", "id": approval_id, "decision": decision})
        self._input()
        card = cards.get(account, approval_id)
        if card and card.get("free") and card["state"] == cards.OPEN:
            if state := actions.answer_injection(account, card, decision):
                await self.out.state(account, approval_id, state, card.get("topic") or 0)
            return
        await self.approvals.answer(account, approval_id, decision)

    async def stop_topic(self, account: Account, topic: int) -> bool:
        cancelled = await self.cancel_waiting(account, topic)
        if self.runs_in(account, topic):
            answered = self.session(account).runs[topic].titling
            await self.stop(account, topic)
            return cancelled or not answered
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
        """Stop everything that runs, for everyone (wrong-version mode): a person's request says `why`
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
        """Cancel the topic's run. `quiet`: say nothing, and wait for it to wind down (Clear history).
        `said`: the words instead of "Stopped.", in the stopped run's topic."""
        run = self.session(account).runs.get(topic)
        if run is None:
            return
        run.stop_says = None if quiet or not topic or run.titling else said
        if not run.task.cancelling():
            run.task.cancel()
        if quiet or run.wake:
            await asyncio.wait({run.task}, timeout=10)

    async def _say_stopped(self, account: Account, topic: int, run: Run | None) -> None:
        """A stopped run says its own closing line as it winds down, so its usage points at that line. A
        scheduled run says its next planned time, which the stop moved past now."""
        live = self.session(account).runs.get(topic)
        if live is None or live.stop_says is None:
            return
        said, live.stop_says = live.stop_says, None
        line = await self.send(account, said or (self.next_words(account, topic) if live.wake else messages.STOPPED))
        if run:
            run.closed(line)

    async def stop_all(self, account: Account) -> None:
        await asyncio.gather(*(self.stop(account, n, quiet=True) for n in list(self.session(account).runs)))

    # ---- tasks

    def is_running(self, account: Account) -> bool:
        return bool(self.tasks(account))

    def runs_in(self, account: Account, topic: int) -> bool:
        live = self.sessions.get(account.address)
        return live is not None and topic in live.runs

    # ---- the run of a topic, on the topic: the one source of what the app shows

    def run_mark(self, account: Account, topic: int, run: dict | None) -> None:
        """Set the topic's `run` ({"task", "by", "since", "waits", "sub"}), or remove it (None)."""
        if topic:
            topics.update(
                account,
                topic,
                lambda e: {**{k: v for k, v in e.items() if k != "run"}, **({"run": run} if run else {})},
            )

    def run_change(self, account: Account, topic: int, **changes) -> None:
        """Change fields of the topic's run while it works; a None value removes the field. The app is told now;
        the file gets it within a second, as a restart drops the run anyway."""

        def fn(e: dict) -> dict:
            if not e.get("run"):
                return e
            run = {**e["run"], **changes}
            return {**e, "run": {k: v for k, v in run.items() if v is not None}}

        if topic:
            topics.update(account, topic, fn, soon=True)

    def run_lanes(self, account: Account, topic: int, lanes: int = 0, blocked: int = 0) -> None:
        if run := self.session(account).runs.get(topic):
            run.lanes, run.blocked = run.lanes + lanes, run.blocked + blocked

    def run_waits(self, account: Account, topic: int, waits: str) -> None:
        if run := self.session(account).runs.get(topic):
            run.waits = "card" if self.approvals.pending_in(account.address, topic) else waits
            self.run_change(account, topic, waits=run.waits)

    def _extra_waits(self, account: Account, topic: int) -> Callable[[str], None]:
        """For the seat of a reader call or a web agent: the run waits while any of them waits for its seat."""

        def waits(what: str) -> None:
            if run := self.session(account).runs.get(topic):
                run.extra_waiting += 1 if what else -1
                self.run_waits(account, topic, what or ("model" if run.extra_waiting else ""))

        return waits

    def check_stopped(self, account: Account, topic: int, restarted: bool = False) -> str:
        """What a topic says when its scheduled run stopped before it ended: with its next planned time, which
        `background.interrupted` moves past now."""
        background.interrupted(account, topic)
        return self.next_words(account, topic, restarted)

    def next_words(self, account: Account, topic: int, restarted: bool = False) -> str:
        nxt = (background.schedule_of(account, topic) or {}).get("next")
        when = background.next_words(nxt, dates.tz(self.config.timezone)) if nxt else ""
        return messages.check_stopped(when, restarted)

    async def recover(self, account: Account) -> int:
        """At start: no run works. Each topic's `run` left by a process that ended goes, and the topic says the run
        didn't complete: a scheduled one with its next planned time. How many there were."""
        left = [e for e in topics.all_topics(account) if e.get("run")]
        for e in left:
            n = e["n"]
            self.run_mark(account, n, None)
            check = e["run"].get("by") == "schedule"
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

    async def warm(self) -> bool:
        """Load the local model and read the fixed start of every reader call once, as the reader sends it, so the
        first reader call after a start or a model change doesn't wait for it. Whether the model answered."""
        if not self.llm.uses_local:
            return False
        msgs = [reading.message("", 1, 1, "", "", "")[0], {"role": "user", "content": "."}]
        try:
            await self.llm.local.chat(
                msgs, [reading.DONE], max_tokens=1, tool_choice="none", thinking=False, sampling=READER_SAMPLING
            )
            log.info("model %s ready", self.llm.local.model)
            return True
        except Exception as e:
            log.warning("warming the model failed: %s", type(e).__name__)
            return False

    async def start_wake(self, account: Account, n: int, text: str) -> None:
        """Topic n wakes up on its own, at its time or on Run now: it runs in the topic,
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
        at: float = 0,
    ) -> None:
        """`at`: when its first message came (its date line); now when not given."""
        await self.tools_ready.wait()
        token = topics.TOPIC.set(topic or None)
        try:
            kind = "scheduled" if job else "request"
            await self._request(account, text, topic, kind, photos or [], typed, at or time.time())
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
        self,
        account: Account,
        text: str,
        topic: int,
        kind: str,
        photos: list[Image],
        typed: str,
        at: float,
    ) -> None:
        # The task's records in the transcript carry its id, so a message's details can be found.
        token = TASK.set(secrets.token_hex(6))
        try:
            await self._request_body(account, text, topic, kind, photos, typed, at)
        finally:
            TASK.reset(token)

    async def _request_body(
        self,
        account: Account,
        text: str,
        topic: int,
        kind: str,
        photos: list[Image],
        typed: str,
        at: float,
    ) -> None:
        """One request or scheduled run (`kind`), from its first model call to what's kept of it. A scheduled run's
        `text` is its wakeup's brief."""
        wake = kind == "scheduled"
        record: list[str] = []  # what it changed
        steps: list[str] = []
        check: dict = {}  # a scheduled run's check, once its report is posted (`_wakeup`)
        runs: list[Run] = []  # the run, once it started
        started = time.monotonic()
        # The topic's run, from now to its end: what the app shows, Stop included
        by = "schedule" if wake else "user"
        self.run_mark(account, topic, {"task": TASK.get() or "", "by": by, "since": int(time.time()), "waits": ""})
        try:
            try:
                await self._load_spent(account, {topic})
                answer, text, why = await self.solve(
                    account, text, kind, topic, record, check if wake else None, steps, runs, at, photos, typed
                )
            except asyncio.CancelledError:
                self.run_mark(account, topic, None)
                account.transcript({"kind": "stopped"})
                if wake:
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
            if runs and not check.get("quiet"):
                context.settle(runs[0].prompt.log, answer)
                runs[0].prompt.log.release(lambda held: bool(why) or not unsaid(answer) or acted(held))
            if not answer.strip() and not wake:
                # After an approved card there may be nothing to add; if they've heard nothing at all, say something
                # (its ✓ lines are something).
                heard = (live := self.session(account).runs.get(topic)) is not None and live.sent > 0
                answer = "" if heard or record else "…"
            self.run_mark(account, topic, None)  # ended: before the answer, so no refresh can land after it
            if wake:
                await self._woke(account, topic, answer, why, check, record, runs[0] if runs else None)
                return
            if answer or record:
                line = await self.send(account, answer)
                if runs:
                    runs[0].closed(line)
            account.transcript({"kind": "answer", "text": answer, **({"why": why} if why else {})})
            if topic and runs and runs[0].compressed:  # the bar: what its next request starts with
                await self._bar(runs[0], self._topic_bar(account, topic, runs[0].prompt.window))
            if answer and not why and topic and runs and runs[0].called:
                await self._title(account, topic, runs[0])
        except asyncio.CancelledError:
            await self._say_stopped(account, topic, runs[0] if runs else None)
            raise
        finally:
            self.run_mark(account, topic, None)  # whatever ended it
            if runs:
                self._put_away(runs[0])
            if steps:  # its record's numbers, kept for a device that wasn't there live
                with contextlib.suppress(Exception):
                    counts = (steps.count("model"), steps.count("tool"))
                    usage = runs[0].closing_usage(started) if runs else None
                    await self.out.steps(account, counts=counts, usage=usage)
            if runs and runs[0].counts_unsent:
                await self._show(runs[0])

    def _put_away(self, run: Run) -> None:
        """A run that ended, however: its seat and tabs go back, and its topic keeps the bar and the steps, for after
        a restart, and what it was shown, opened and allowed, for its next run."""
        account, topic = run.account, run.ctx.task.topic
        self.llm.local.seats.give(run.seat)
        for tab in run.tabs.values():
            if tab.ctx.browser is not None:
                tab.ctx.browser.release()
        if not topic:
            return
        if run.bar:
            scale = run.prompt.scale if run.maker == "assistant" else None
            topics.set_prompt(account, topic, run.bar, scale, quiet=run.quiet)
        topics.keep_steps(account, topic, spent=self._checkpoint(account, topic))
        grants.save(account, topic, run.ctx.task.grants)

    async def compress(
        self, account: Account, topic: int, instruction: str, ended: Callable[[bool], None] | None = None
    ) -> str:
        """A compress request, started as the topic's run, or why it isn't: the person's, on a full topic, or the
        computer's own on the voice topic (`ended`: told whether it compressed), which needs no full topic, puts
        nothing in a message box and says nothing when it fails."""
        window = await self.llm.of(scopes.TOPIC).context_tokens(self.config.context_tokens)
        if self.runs_in(account, topic):
            return messages.TOPIC_BUSY
        stored = (topics.get(account, topic) or {}).get("prompt") or {}
        if ended is None and not (stored.get("full") or self._topic_bar(account, topic, window).get("full")):
            return messages.NOT_FULL
        if ended is None:
            self._input()
        task = asyncio.create_task(self._compress(account, topic, instruction, window, ended))
        self.session(account).runs[topic] = Running(task)
        task.add_done_callback(lambda done: self._ended(account, topic, done))
        return ""

    async def _compress(
        self, account: Account, topic: int, instruction: str, window: int, ended: Callable[[bool], None] | None
    ) -> None:
        """One call of the assistant's model on the topic's whole prompt, whatever its size, then the question for
        the gist: what the model server read before, it reuses. The gist is kept as `topic_compress` keeps it. If
        anything fails, the topic stays as it was and the person's text goes back to their message box. `ended` is
        not told of one that was stopped: it is neither done nor failed."""
        topic_set, task_set = topics.TOPIC.set(topic), TASK.set(secrets.token_hex(6))
        run: Run | None = None

        async def record(entry: dict) -> None:
            account.transcript(entry)

        by, compressed, cut = "user" if ended is None else "schedule", False, False
        self.run_mark(account, topic, {"task": TASK.get() or "", "by": by, "since": int(time.time()), "waits": ""})
        try:
            await self._load_spent(account, {topic})
            await record({"kind": "compress", "text": instruction})
            given: dict = {"root": "request", "topic": topic, "record": [], "photos": []}
            given.update(budget=scopes.Budget(READER_CALLS), steps=scopes.Budget(WEB_STEP_BUDGET))
            run = self._spawn("request", account, self._topic_prompt(account, topic, window), record, **given)
            run.maker, run.prompt.start = COMPRESSION, len(run.prompt.log.messages)
            await self._shorten(run, instruction)
            compressed = True
        except BaseException as e:
            cut = isinstance(e, asyncio.CancelledError)
            self.run_mark(account, topic, None)
            with contextlib.suppress(Exception):
                if ended is None:
                    await self.out.uncompressed(account, topic, instruction)
            with contextlib.suppress(Exception):
                if isinstance(e, asyncio.CancelledError):
                    await self._say_stopped(account, topic, run)
                elif ended is None:
                    await self.send(account, messages.not_done(why_ended(e)))
                else:
                    log.info("the voice topic wasn't compressed (%s)", type(e).__name__)
            if not isinstance(e, Exception):
                raise
        finally:
            if ended is not None and (compressed or not cut):
                ended(compressed)
            self.run_mark(account, topic, None)
            if run:
                with contextlib.suppress(Exception):
                    await self._bar(run, self._topic_bar(account, topic, window))
                self._put_away(run)
            TASK.reset(task_set)
            topics.TOPIC.reset(topic_set)

    async def _shorten(self, run: Run, instruction: str) -> None:
        """The gist of the run's topic, asked of the assistant's model on the run's whole prompt and kept as
        `topic_compress` keeps it, with its action line. The one way a topic is compressed without a call of the
        assistant: a compress request, the computer's daily one of the voice topic, and a message that meets a full
        voice topic (`solve`). What ends it is raised."""
        account = run.account
        line, done = f"compress-{secrets.token_hex(6)}", messages.call_line("topic_compress", {})
        await self.out.act(account, messages.call_start("topic_compress", {}), line=line, running=True)
        try:
            llm = self.llm.of(scopes.TOPIC)
            msgs = [*run.prompt.messages(), context.gist_ask(instruction)]
            reply = await llm.chat(msgs, run.tools, seat=run.seat)
            run.calls += 1
            await self._called(run, COMPRESSION, llm.model, reply, msgs)
            call = next((c for c in reply.tool_calls if c.name == "topic_compress"), None)
            gist = _args(call.arguments).get("gist") if call else "" if reply.calls else reply.content
            if reply.cut or not str(gist or "").strip():
                raise NoGist
            await run.ctx.compress(str(gist).strip())
        except BaseException as e:
            with contextlib.suppress(Exception):
                await self.out.act_state(account, line, done, failed=True, why=messages.cut_short(e))
            raise
        await self.out.act_state(account, line, done)

    async def _title(self, account: Account, topic: int, run: Run, woke: bool = False) -> None:
        entry = topics.get(account, topic) or {}
        title = entry.get("title", "")
        if entry.get("named") or (woke and title) or run.compressed or not run.prompt.fits():
            return
        answers, asked = entry.get("answers_since_title", 0) + 1, entry.get("title_asks", 0)
        asks = not title or answers >= titles.requests_between_asks(asked)
        counts = {"answers_since_title": 0 if asks else answers, "title_asks": asked + (asks and bool(title))}
        topics.update(account, topic, lambda e: {**e, **counts}, quiet=True)
        if not asks:
            return
        question = {"role": "user", "content": titles.ask(title)}
        if live := self.session(account).runs.get(topic):
            live.titling = True
        try:
            reply = await self.llm.of(scopes.TOPIC).chat([*run.prompt.messages(), question], run.tools, seat=run.seat)
        except (ModelUnavailable, ContextOverflow):
            return
        self._count(run, self.llm.of(scopes.TOPIC).model, reply.usage)
        for notice in reply.notices:
            await self.out.note(account, notice)
        account.transcript({"kind": "title", "model": self.llm.of(scopes.TOPIC).model, "usage": reply.usage})
        self.cache.add("title", reply.prompt_tokens, reply.cached_tokens, reply.timings.get("prompt_ms", 0))
        log.info(
            "title call: %d prompt tokens, %d cached, %d output, %.1f s",
            reply.prompt_tokens,
            reply.cached_tokens,
            reply.usage.get("out", 0),
            reply.ms / 1000,
        )
        found = titles.parse("" if reply.calls else reply.content or "")
        if found and not (topics.get(account, topic) or {}).get("named"):
            topics.set_title(account, topic, found)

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
        own. With a watch, its check comes first (`_check`), and it goes on only when what the watch read changed.
        `kept`: filled with what it changes, one line each, kept by the caller even if it stops. `check`: a
        scheduled run's: whether its check was quiet, what it read, whether its log is its own. `topic`: the topic
        it works in. `steps`: filled with the kind of each of its records. `out`: given the run once it started.
        `at`: when its first message came (its date line)."""
        quiet = kind == "scheduled"
        says_while_working = not quiet and not topics.is_voice(account, topic)
        at = at or time.time()

        photos_sent = list(photos or [])  # the task's photos, in order: a tool can save one (drive_create)
        first: dict = {"role": "user", "content": with_images(text, photos_sent) if photos_sent else text}

        steps_shown = False

        async def record(entry: dict) -> None:
            """The task's transcript. Each record also goes to the app as it happens, for the run's full record, a
            background check's too."""
            nonlocal steps_shown
            account.transcript(entry)
            if steps is not None and entry.get("kind") != "reader" and not entry.get("sub"):
                steps.append(entry.get("kind", ""))
            if not steps_shown and not MUTED.get():
                steps_shown = True
                await self.out.steps(account, reads=self.session(account).runs[topic].reads)
            await self.out.step(account, entry)

        llm = self.llm.of(scopes.TOPIC)
        schedule = (background.schedule_of(account, topic) or {}) if quiet else {}
        timed = quiet and not isinstance(schedule.get("watch"), list)
        if check is not None:
            check.update(own=timed, n=int(schedule.get("checks", 0)) + 1)
        window = await llm.context_tokens(self.config.context_tokens)
        prompt = self._topic_prompt(account, topic, window, own_log=timed)
        given: dict = {"root": kind, "topic": topic, "record": kept if kept is not None else [], "photos": photos_sent}
        given.update(budget=scopes.Budget(READER_CALLS), steps=scopes.Budget(WEB_STEP_BUDGET))
        run = self._spawn(kind, account, prompt, record, **given)
        ctx = run.ctx
        if out is not None:
            out.append(run)
        if timed:
            run.maker = "scheduled"
            await self._bar(run, self._topic_bar(account, topic, window))
        # A link the person sent is theirs, not the model's. A scheduled run's text is its schedule and its
        # wakeup's words: neither shows an address; both have what the topic was shown, the
        # addresses its schedule's card or the person approved among them (`_spawn`).
        if not quiet:
            addresses.remember(ctx.task.seen_urls, typed)
            ctx.task.knowledge_ids.update(knowledge.named_in(typed))
        if quiet and not timed:
            seen, read = await self._check(run, schedule)
            if check is not None:
                check.update(seen=seen, quiet=not read)
            if not read:
                return "", text, ""
            await self.out.act(account, messages.checked(schedule["title"]))
            first["content"] = background.checked_prompt(int(schedule.get("checks", 0)) + 1, read)
            at = time.time()
            prompt.log.hold()
        prompt.begin(context.dated(first, at, self.config.timezone))

        try:
            for _ in range(self.config.max_model_calls):
                if not run.called:  # what the model is given, for the run's full record
                    names = [str((t.get("function") or {}).get("name", "")) for t in run.tools if isinstance(t, dict)]
                    await record(context.prompt_record(prompt, names))
                try:
                    reply, _ = await self._model(run)
                except context.TooLong:
                    # A message of the person that meets a full voice topic: the topic is compressed, then answered
                    if run.called or run.compressed or quiet or not topics.is_voice(account, topic):
                        raise
                    await self._shorten(run, "")
                    prompt.log = context.log_of(account, topic)
                    prompt.start = len(prompt.log.messages) - 1
                    continue
                if not reply.tool_calls:  # it completes; a message that came meanwhile starts its own
                    return noted(reply.content or "", reply.cut, "\n\n"), text, ""
                # Words with a tool call are said to the person, and the work goes on: talking no longer means ending
                # the task, so the model has no reason to stop and announce a plan. Not in a wakeup, and not in a voice
                # topic: there only the answer that ends the run is sent and read aloud.
                said = (reply.content or "").strip()
                if said and says_while_working:
                    await self.send(account, said)
                await self._tools(run, reply)
                if run.stall.ends:
                    break
            prompt.add({"role": "user", "content": LAST_STEP})
            reply, _ = await self._model(run, last=True)
            answer = noted((reply.content or "").strip(), reply.cut, "\n\n")
            return answer, text, "" if answer else messages.STALLED if run.stall.ends else messages.STEP_LIMIT
        finally:
            await self._stop_items(run, list(run.items), RUN_ENDED)

    def _spawn(
        self, kind: str, account: Account, prompt: context.Prompt, write: Callable[..., Awaitable[None]], **given
    ) -> Run:
        """Start a run: the one place a run's state, its tools' context and the run itself are made. It gets the
        owners' objects (the page of its first tab, the topic's grants). `given`: what it starts with."""
        topic = given.get("topic", 0)
        rank = pool.SCHEDULED if kind == "scheduled" else pool.REQUEST
        seats = self.llm.local.seats

        def waits(what: str) -> None:
            self.run_waits(account, topic, what)

        def blocked(n: int) -> None:
            self.run_lanes(account, topic, blocked=n)

        seat = pool.Claim(account.address, rank, topic, waits)
        browser = self._browser(account, topic, rank, seat)
        approvals = _Pausing(self.approvals, seats, seat, waits, blocked, browser)

        async def send(message: str, image: Image | None = None) -> None:
            await self.send(account, message, image)

        # The topic's own, kept from run to run (grants.py): a scheduled run has what the topic was shown and allowed
        held = grants.load(account, topic)
        schedule = (topics.get(account, topic) or {}).get("schedule") if topic else None
        addresses.remember(held.seen_urls, " ".join((schedule or {}).get("addresses") or []))
        state = scopes.spawn(kind, page=getattr(browser, "page", None), grants=held, **given)
        state.skills = skills.in_log(prompt.log.messages)
        state.reading = asyncio.Semaphore(max(seats.size(), 1))
        ctx = ToolContext(account, approvals, self.config, state, browser, send, self.registry.read_call)
        run = Run(account, ctx, prompt, self.tool_list(), write, seat=seat)
        run.tabs[1] = Tab(ctx)

        async def work(do: str, items: list[str]) -> ToolResult:
            return await self._work(run, do, items)

        async def reports(every: bool = False, stop: list[int] | None = None) -> ToolResult:
            return await self._reports(run, every, stop)

        async def compress(gist: str) -> None:
            context.compress(prompt, gist)
            run.compressed = True
            await self.out.note(account, messages.COMPRESSED)

        ctx.work, ctx.reports, ctx.compress = work, reports, compress
        return run

    def _browser(self, account: Account, topic: int, rank: int, seat: pool.Claim):
        """A tab of this account's own browser, for one tree: while the tree waits for it, it gives its seat back."""
        if not self.browser:
            return None

        def waits(what: str) -> None:
            if what:
                self.llm.local.seats.give(seat)
            self.run_lanes(account, topic, blocked=1 if what else -1)
            self.run_waits(account, topic, what)

        return self.browser.for_account(account.id, pool.Claim(account.address, rank, topic, waits))

    async def _work(self, parent: Run, do: str, items: list[str]) -> ToolResult:
        """One web agent for each item, side by side, each in a tab of its own: started here, and the first reports
        (`_reports`). One work call at a time: its items first end."""
        if parent.items:
            return ToolResult(NOT_ENDED.format(numbers=numbers(parent.items)) + NEW_WORK, error=True)
        parent.item_done = False
        parent.items = {
            n: Item(asyncio.ensure_future(self._web(parent, n, len(items), do, item)))
            for n, item in enumerate(items, 1)
        }
        return await self._reports(parent)

    async def _reports(self, run: Run, every: bool = False, stop: list[int] | None = None) -> ToolResult:
        """The one result of `work`, `work_wait` and `work_stop`: the reports that the assistant does not have, in
        the order of the items, once the next item ended (`every`: once each ended), or once `stop` ended its
        items (no number: each). Then the numbers of the items that go on or, after the last report, the rules
        for the answer; a work call none of whose items ended done failed."""
        account, topic = run.account, run.ctx.task.topic
        if not run.items:
            return ToolResult(ALL_ENDED, error=True)
        working = [item.task for item in run.items.values() if not item.task.done()]
        if stop is not None:
            if set(stop) - run.items.keys():
                return ToolResult(NOT_ENDED.format(numbers=numbers(run.items)) + ONLY_THESE, error=True)
            await self._stop_items(run, stop or list(run.items), STOPPED_BY_ASSISTANT)
        elif working:
            self._lend(run)
            self.run_lanes(account, topic, blocked=1)
            try:
                await asyncio.wait(working, return_when=asyncio.ALL_COMPLETED if every else asyncio.FIRST_COMPLETED)
            finally:
                self.run_lanes(account, topic, blocked=-1)
        told = [run.items.pop(n).task.result() for n in sorted(run.items) if run.items[n].task.done()]
        run.item_done = run.item_done or not all(item_stopped(t) for t in told)
        if run.items:
            return ToolResult("\n\n".join([*told, NOT_ENDED.format(numbers=numbers(run.items))]))
        failed = not run.item_done and stop is None
        return ToolResult("\n\n".join(told if failed else [*told, WORK_ANSWER]), error=failed)

    async def _stop_items(self, run: Run, stop: list[int], why: str) -> None:
        """Stop web agents of a run before their end, and wait until each ended: the one place that cancels the task
        of an item. Each ends as any item does (`_web`), with `why` as its reason."""
        stopping = [item for n in stop if not (item := run.items[n]).task.done()]
        for item in stopping:
            item.stopped = why
            item.task.cancel()
        if stopping:
            await asyncio.gather(*(item.task for item in stopping), return_exceptions=True)

    async def _web(self, parent: Run, n: int, of: int, do: str, item: str) -> str:
        """A web agent's run for one item: its own log in memory, its own tab, only the web tools. Its report with the
        computer's lines, or why it stopped. The one place an item ends, whatever ends it: its reply, a limit, a
        failure, a result that ends it (`ToolResult.ends`) or `_stop_items`; its seat and its tab go back here."""
        account, topic, tree = parent.account, parent.ctx.task.topic, parent.ctx.task.tree
        tools = self.tool_list(scopes.WEB)
        llm = self.llm.of(scopes.WEB)
        sub = {"n": n, "of": of, "item": item[:120], "word": "item"}
        prompt = context.Prompt(
            context.head(scopes.WEB),
            context.Log(),
            0,
            images=llm.images,
            tool_tokens=int(len(json.dumps(tools, ensure_ascii=False)) / context.CHARS_PER_TOKEN),
            scale=self.scale,
        )
        seat = pool.Claim(account.address, pool.EXTRA, topic, self._extra_waits(account, topic))
        browser = self._browser(account, topic, pool.EXTRA, seat)
        state = scopes.spawn(
            parent.kind,
            page=getattr(browser, "page", None),
            grants=parent.ctx.task.grants,
            root=tree.root,
            budget=tree.budget,
            steps=tree.steps,
            reading=tree.reading,
            topic=topic,
            side=scopes.WEB,
        )
        approvals = parent.ctx.approvals.lent(seat, browser)
        ctx = ToolContext(account, approvals, self.config, state, browser, parent.ctx.send, self.registry.read_call)

        async def record(entry: dict) -> None:
            await parent.record({**entry, "sub": sub})

        run = Run(account, ctx, prompt, tools, record, seat=seat, agent=scopes.WEB, sub=sub, top=parent, maker="web")
        run.tabs[1] = Tab(ctx)
        asked = scopes.brief(ITEM, do=do, item=item)
        text, why = "", ""
        self.run_lanes(account, topic, lanes=1)
        try:
            async with parent.gate:
                prompt.begin(context.dated({"role": "user", "content": asked}, time.time(), self.config.timezone))
                for _ in range(WEB_STEPS):
                    reply, _ = await self._model(run)
                    if not reply.tool_calls:
                        break
                    await self._tools(run, reply)
                else:
                    prompt.add({"role": "user", "content": NO_STEPS_LEFT})
                    reply, _ = await self._model(run, last=True)
                    why = messages.STEP_LIMIT
                text = noted((reply.content or "").strip(), reply.cut, "\n\n")
                why = why or ("" if text else NO_REPORT)
        except asyncio.CancelledError:
            why = parent.items[n].stopped
            if not why:
                raise
        except OutOfCalls:
            why = NO_WEB_STEPS
        except context.TooLong as e:
            why = messages.ITEM_TOO_LONG
            log.error("web agent ended: %s: %s", why, e)
        except Exception as e:
            why = why_ended(e)
        finally:
            self.run_lanes(account, topic, lanes=-1)
            self.llm.local.seats.give(seat)
            if browser is not None:
                browser.release()
            parent.ctx.task.record.extend(state.record)
        head = f"{n}. {'stopped: ' + why + '.' if why else 'done'}: {item[:ITEM_SHOWN]}"
        did = [f"Did: {d}" for d in action_lines(state.record)]
        report = "\n".join(filter(None, [head, reading.unlabelled(text), *did, *dict.fromkeys(run.read)]))
        return scopes.brief("{report}", report=report)

    def preview(self, account: Account) -> list[dict]:
        """The Prompt pane's choice: one entry for each agent, its system prompt and its first message, which for
        the topic agent has the modality section of the chat or of a voice topic."""
        zone = self.config.timezone
        chat, voice = context.modality(False), context.modality(True)
        firsts = [
            ("A topic's first message", context.preferences(account.texts, "text"), chat, "(the message)"),
            (
                "Or a timed wakeup's first message",
                context.preferences(account.texts, "wakeups"),
                chat,
                "(the schedule)",
            ),
            (
                "Or a voice topic's first message",
                context.preferences(account.texts, "text", True),
                voice,
                "(the message)",
            ),
        ]
        said = reading.message("(the result)", 1, 1, "(the brief)", "", "")[1]["content"]
        return [
            {
                "id": scopes.TOPIC,
                "name": scopes.NAMES[scopes.TOPIC],
                "parts": context.preview(context.system_prompt(), firsts, zone),
            },
            {
                "id": scopes.WEB,
                "name": scopes.NAMES[scopes.WEB],
                "parts": context.preview(
                    context.system_prompt(scopes.WEB),
                    [
                        (
                            "An item's first message",
                            "",
                            "",
                            scopes.brief(ITEM, do="(the instruction)", item="(the item)"),
                        )
                    ],
                    zone,
                ),
            },
            {
                "id": scopes.READER,
                "name": scopes.NAMES[scopes.READER],
                "parts": context.preview(context.reader_prompt(), [("A reader call's message", "", "", said)], zone),
            },
        ]

    def tool_list(self, agent: str = scopes.TOPIC) -> list[dict]:
        return self.registry.specs(agent)

    # ---- the steps every run shares

    async def _model(self, run: Run, last: bool = False) -> tuple[Reply, list[dict]]:
        """One model call of a run, and the request it was given; the reply goes to the run's log. A prompt over the
        budget isn't sent, and one the server refuses as too long corrects the counts: either way the run ends
        (`context.TooLong`). Never "model down". The `last` call after the step limit has the same tools, so the
        cached prompt holds, and a tool call in its reply is dropped."""
        prompt, web = run.prompt, run.agent == scopes.WEB
        llm = self.llm.of(run.agent)
        steps = run.ctx.task.steps
        if web:
            if steps.left <= 0:
                raise OutOfCalls
            steps.take()
        try:
            prompt.window = await llm.context_tokens(self.config.context_tokens)
            prompt.images = llm.images
            if not prompt.fits():
                await self._refused(run, prompt.tokens(), llm.model)
                raise context.TooLong(f"{prompt.tokens()} tokens over {prompt.ceiling}")
            msgs = prompt.messages()
            if llm is self.llm.local:
                await llm.seats.take(run.seat)
            async with self._thinking(run):
                tokens = WEB_REPLY_TOKENS if web else REPLY_TOKENS
                reply = await llm.chat(msgs, run.tools, tokens, seat=run.seat, effort=WEB_EFFORT if web else "")
        except ContextOverflow as e:
            prompt.refused(e.prompt_tokens, e.window)
            self.scale = prompt.scale
            await self._refused(run, e.prompt_tokens or prompt.tokens(), llm.model)
            raise context.TooLong(str(e)) from e
        prompt.counted(reply.prompt_tokens, len(msgs))
        if last:
            reply.tool_calls, reply.unparsed_call = [], False
        if reply.content or reply.tool_calls:
            prompt.add(context.said(reply.message()))
        self.scale = prompt.scale
        kind = f"{run.kind} {'step' if run.called else 'first'}"
        run.called = True
        run.calls += 1
        await self._called(run, kind, llm.model, reply, msgs)
        return reply, msgs

    async def _called(self, run: Run, kind: str, model: str, reply: Reply, msgs: list[dict]) -> None:
        """A model call of a run, counted: the cache numbers, its record, the topic's tokens, its step."""
        self.cache.add(kind, reply.prompt_tokens, reply.cached_tokens, reply.timings.get("prompt_ms", 0))
        if run.top is None:
            run.last_prompt_tokens = reply.prompt_tokens
        self._count(run, model, reply.usage)
        await run.record(model_record(model, reply))
        for notice in reply.notices:
            await self.out.note(run.account, notice)
        await self._step(run, reply, run.prompt.window, model, msgs)

    @contextlib.asynccontextmanager
    async def _thinking(self, run: Run):
        """A model call's line, once it has run THINKING_SHOWN_AFTER seconds on its seat: running
        while the call does, then how long it took. A shorter call has none."""
        start, line = time.monotonic(), f"think-{secrets.token_hex(6)}"
        shown = False

        async def show() -> None:
            nonlocal shown
            await asyncio.sleep(messages.THINKING_SHOWN_AFTER)
            shown = True
            await self.out.act(run.account, messages.THINKING, line=line, running=True)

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
        return topics.steps(account, topic)

    def _spent(self, account: Account, topic: int) -> live.Spent:
        """The counts of a topic, from its transcript: read here only if no run or sync read it before
        (`_load_spent`)."""
        kept = self.spent.setdefault(account.id, {})
        if topic not in kept:
            kept[topic] = counts_of(account, topic, topics.kept_steps(account, topic).get("spent"))
        return kept[topic]

    async def _load_spent(self, account: Account, wanted: set[int]) -> None:
        """The counts of these topics: each topic's checkpoint and the records of its transcript after it, read in
        another thread; a checkpoint that moved is kept. A topic counted meanwhile keeps what it has."""
        kept = self.spent.setdefault(account.id, {})
        if missing := {n for n in wanted if n} - kept.keys():
            checkpoints = {n: topics.kept_steps(account, n).get("spent") for n in missing}
            loaded = await asyncio.to_thread(lambda: {n: counts_of(account, n, c) for n, c in checkpoints.items()})
            for n, spent in loaded.items():
                if kept.setdefault(n, spent) is spent and (checkpoints[n] or {}).get("at") != spent.at:
                    topics.keep_steps(account, n, spent=spent.checkpoint())

    def _checkpoint(self, account: Account, topic: int) -> dict | None:
        """The topic's counts and where in its transcript they end, as they are now."""
        spent = self.spent.get(account.id, {}).get(topic)
        return spent.checkpoint(account.vault.end(account.transcript_file(topic))) if spent else None

    def _count(self, run: Run, model: str, usage: dict) -> None:
        main = run.top or run
        main.spent.add(model, usage)
        main.counts_unsent = True
        if topic := main.ctx.task.topic:
            self._spent(run.account, topic).add(model, usage)

    async def usage(self, account: Account, topics: set[int]) -> list[dict]:
        await self._load_spent(account, topics)
        kept = self.spent.get(account.id, {})
        return [{"topic": n, "models": kept[n].rows()} for n in sorted(topics) if n in kept and kept[n].models]

    def _topic_prompt(self, account: Account, topic: int, window: int, own_log: bool = False) -> context.Prompt:
        """The assistant's prompt on a topic's log, or on a log of its own, kept in memory only (`own_log`: a timed
        scheduled run's). Its first message has the modality section of its kind of topic, in every run of it."""
        tools = self.tool_list()
        return context.Prompt(
            context.head(),
            context.Log() if own_log else context.log_of(account, topic),
            window,
            rules=context.preferences(account.texts, "wakeups" if own_log else "text", topics.is_voice(account, topic)),
            section=context.modality(topics.is_voice(account, topic)),
            images=self.llm.of(scopes.TOPIC).images,
            tool_tokens=int(len(json.dumps(tools, ensure_ascii=False)) / context.CHARS_PER_TOKEN),
            scale=(topics.get(account, topic) or {}).get("scale") or self.scale,
        )

    def _topic_bar(self, account: Account, topic: int, window: int) -> dict:
        """What a request on the topic's log would hold now, estimated with the topic's ratio: the bar when no call
        of the assistant on that log says it."""
        tools, rules = self.tool_list(), context.preferences(account.texts, "text", topics.is_voice(account, topic))
        system = float(context.estimate(context.head()))
        section = context.modality(topics.is_voice(account, topic))
        logged = float(int(context.topic_weight(account, topic, rules, self.llm.of(scopes.TOPIC).images, section)))
        scale = (topics.get(account, topic) or {}).get("scale") or self.scale
        tool_tokens = int(context.tool_weight(tools))
        tokens = math.ceil((int(system + logged) + tool_tokens) * scale)
        est = {"system": system, "tools": context.tool_weight(tools), "topic": logged, "request": 0.0}
        full = bool(window) and tokens > max(window - REPLY_TOKENS, 0)
        return {
            "tokens": tokens,
            "window": window,
            "parts": context.parts_of(est, tokens),
            **({"full": True} if full else {}),
        }

    def _point(self, account: Account, topic: int, point: list) -> None:
        history = self._history(account, topic)
        history.append(point)
        del history[: -live.HISTORY]

    async def _step(self, run: Run, reply: Reply, window: int, model: str, msgs: list[dict] | None = None) -> None:
        """A model call in a topic: a step of its list, under its model's name and its maker (`msgs`: a call of the
        run itself, else the reader's), marked when it is the run's first of that maker. Only the assistant's call
        on the topic's log moves the bar; any other sends the bar as it is with the longer list. The title question
        is no step: its tokens go out with the bar as it is, at the end of its run."""
        main = run.top or run
        topic = main.ctx.task.topic
        if not topic:
            return
        maker = run.maker if msgs is not None else "reader"
        numbers = live.call_numbers(reply)
        first = msgs is not None and run is main and run.calls == 1
        start = maker not in run.stepped
        run.stepped.add(maker)
        point = live.step_point(reply.prompt_tokens, window, numbers, model, first, maker, start)
        self._point(run.account, topic, point)
        if msgs is None or maker != "assistant":
            await self._show(main)
            return
        bar = {
            "tokens": reply.prompt_tokens,
            "window": window,
            "parts": context.prompt_parts(msgs, run.prompt.first, run.tools, reply.prompt_tokens),
            **numbers,
            "step": run.calls,
            "steps": self.config.max_model_calls,
        }
        await self._bar(run, bar)

    async def _refused(self, run: Run, tokens: int, model: str) -> None:
        """The assistant's prompt on the topic's log didn't fit: the bar says so, full, with that prompt's numbers."""
        prompt, topic = run.prompt, run.ctx.task.topic
        if run.maker != "assistant" or not topic or not prompt.window:
            return
        unread = {"cached": 0, "new": 0}
        point = live.step_point(tokens, prompt.window, unread, model, not run.called, run.maker, not run.called)
        self._point(run.account, topic, point)
        parts = context.prompt_parts(prompt.messages(), prompt.first, run.tools, tokens)
        await self._bar(run, {"tokens": tokens, "window": prompt.window, "parts": parts, "full": True})

    async def _bar(self, run: Run, bar: dict) -> None:
        """The one place a topic's context bar gets its value, always the assistant's prompt on the topic's own log:
        its latest call (`_step`), its refused request (`_refused`), or that log measured at the start and the end
        of a timed scheduled run (`_topic_bar`). Never a child's: a web agent, the reader, a scheduled run's step."""
        if run.top is not None:
            return
        run.bar = bar
        await self._show(run)

    async def _show(self, main: Run) -> None:
        topic = main.ctx.task.topic
        if not topic or not main.bar:
            return
        main.counts_unsent = False
        value = {
            "topic": topic,
            **main.bar,
            "model": self.llm.of(scopes.TOPIC).model,
            "history": [list(p) for p in self._history(main.account, topic)],
            **({"usage": spent.rows()} if (spent := self._spent(main.account, topic)).models else {}),
        }
        try:
            await self.out.context(main.account, value)
        except Exception:  # the bar is never a reason for a task to fail
            logs.failed(log, "context bar not sent")

    async def _tools(self, run: Run, reply: Reply) -> None:
        """A reply's tool calls: its fetch calls start together, those of one tab one after the other; then the
        others, one after the other. The results go to the log in the order of the reply."""
        results: dict[str, list[dict]] = {call.id: [] for call in reply.tool_calls}
        fetches = [c for c in reply.tool_calls if self.registry.fetches(c.name) and c.name in run.names]
        turns: dict[str, tuple[asyncio.Event | None, asyncio.Event]] = {}
        last: dict[int, asyncio.Event] = {}
        for call in fetches:
            tab = 1 if self.registry.on_tab(call.name) else None
            turns[call.id] = (last.get(tab) if tab is not None else None, asyncio.Event())
            if tab is not None:
                last[tab] = turns[call.id][1]
        account, topic = run.account, run.ctx.task.topic
        if fetches:
            self._lend(run)
        self.run_lanes(account, topic, lanes=len(fetches) - 1 if fetches else 0)
        skill_reads = [c for c in reply.tool_calls if c.name == skills.READ]
        together: list[asyncio.Task] = []
        failed: BaseException | None = None
        try:
            for call in skill_reads:
                await self._call(run, call, results[call.id])
            together += [asyncio.create_task(self._call(run, c, results[c.id], turns[c.id])) for c in fetches]
            await asyncio.gather(*together)
            for call in reply.tool_calls:
                if call not in fetches and call not in skill_reads:
                    await self._call(run, call, results[call.id])
        except BaseException as e:
            failed = e
            for task in together:
                task.cancel()
            await asyncio.gather(*together, return_exceptions=True)
        finally:
            self.run_lanes(account, topic, lanes=1 - len(fetches) if fetches else 0)
        told = [message for call in reply.tool_calls for message in results[call.id]]
        stalled = run.stall.line()
        if stalled and told and failed is None and run.agent == scopes.TOPIC:
            log.info("stall line after step %d: %s", run.calls, stalled)
            told[-1] = {**told[-1], "content": f"{told[-1]['content']}\n\n{stalled}"}
        for message in told:
            run.prompt.add(fitted(run.prompt, message) if run.agent == scopes.TOPIC else message)
        if failed is not None:
            raise failed

    def _lend(self, run: Run) -> None:
        self.llm.local.seats.give(run.seat)

    async def _call(self, run: Run, call, step: list[dict], turn: tuple | None = None) -> None:
        account = run.account
        called = _args(call.arguments)
        reading_params = self.registry.reading(call.name)
        shown = {k: v for k, v in called.items() if k not in reading_params}
        line = f"call-{secrets.token_hex(6)}"
        fetched: Fetched | None = None
        await self.out.act(account, messages.call_start(call.name, shown), line=line, running=True)
        try:
            if call.name not in run.names:
                result = ToolResult(f"No tool has the name {call.name}.", error=True)
            elif turn is not None:
                fetched = await self._fetch(run, call.name, called, turn)
                result = fetched.result
            else:
                result = await self.registry.call(call.name, call.arguments, run.ctx)
            ctx = fetched.ctx if fetched else run.ctx
            run.stall.saw(call.name, called, result.error or result.empty)
            if fetched and fetched.address and not result.error:
                run.read.append(f"Read: {fetched.address}")
            did = action_lines([f"{call.name}: {result.did}"] if result.did and not result.error else [])
            text = result.text or "(no output)"
            kept = {"result": text[:RECORD_RESULT_CHARS], **account.keep_full_result(text, RECORD_RESULT_CHARS)}
            if fetched and not result.error:
                why = messages.call_line(call.name, shown)
                brief = (brief_of(called) or "") if reading_params else ""
                text = await self._report(run, call.name, call.arguments, fetched, brief, did, line, why) or text
                if text != result.text:
                    kept = {
                        "result": text[:RECORD_RESULT_CHARS],
                        "read": kept["result"],
                        **{k: v for k, v in kept.items() if k != "result"},
                    }
        except BaseException as e:
            with contextlib.suppress(Exception):
                ended = messages.call_line(call.name, shown)
                await self.out.act_state(account, line, ended, failed=True, why=messages.cut_short(e))
            if isinstance(e, asyncio.CancelledError | ModelUnavailable):
                step.append({"role": "tool", "tool_call_id": call.id, "content": NOT_READ.format(why=why_stopped(e))})
            raise
        await run.record(
            {
                "kind": "tool",
                "call": line,
                "name": call.name,
                "label": messages.tool_label(call.name) or "",
                "args": _short(call.arguments),
                **kept,
                "error": result.error,
                **({"opened": result.url} if result.url else {}),
                **({"evidence": result.evidence} if result.evidence else {}),
                **({"did": did} if did else {}),
            }
        )
        shown = {**shown, **({"url": result.url} if result.url else {})}
        why = messages.failure_why(text, result.why) if result.error else ""
        ended = did[0] if did else messages.call_line(call.name, shown)
        await self.out.act_state(account, line, ended, failed=result.error, why=why)
        due = skills.due(ctx.task, call.name)
        after = "\n\n".join(skills.added(k) for k in due)
        if not run.quiet:
            for k in due:
                await self.out.act(account, messages.skill_line(k.name))
        told = f"{FAILED}{text}" if result.error else text
        step.append({"role": "tool", "tool_call_id": call.id, "content": told + (f"\n\n{after}" if after else "")})
        if result.ends:
            raise Ended(result.ends)

    async def _fetch(self, run: Run, name: str, called: dict, turn: tuple | None = None, brief: bool = True) -> Fetched:
        """Run a fetch tool with the assistant's exact arguments, in its tab when it has one."""
        before, after = turn or (None, asyncio.Event())
        try:
            if before is not None:
                await before.wait()
            reading_params = self.registry.reading(name)
            args = {k: v for k, v in called.items() if k not in reading_params}
            if brief and reading_params and brief_of(called) is None:
                return Fetched(ToolResult(EXTRACT_FORM, error=True), run.ctx)
            if not self.registry.on_tab(name):
                ctx = run.ctx
                result = await self.registry.call(name, args, ctx)
                address = "" if self.registry.private(name) else result.url or str(args.get("url", ""))
                return Fetched(result, ctx, 0, address)
            tab, number = run.tabs[1], 1
            result = await self.registry.call(name, args, tab.ctx)
            address = tab.ctx.task.page_url
            changes = "" if result.error else reading.changed(tab.seen, address, result.text)
            return Fetched(result, tab.ctx, number, address, changes)
        finally:
            after.set()

    async def _report(
        self,
        run: Run,
        name: str,
        arguments: str,
        got: Fetched,
        brief: str,
        did: list[str],
        line: str = "",
        why: str = "",
    ) -> str:
        """The report of a fetch call: the computer's lines around the reader's text."""
        text, cut, flagged, changes = got.result.text or "", "", {}, got.changes
        reads = self.registry.reading(name)
        found = got.result.found or ("" if reads or got.number else text)
        try:
            asked = _args(arguments) if reads else {}
            wanted = str(asked.get(FILTER) or "").strip()
            of = str(asked.get(FROM) or "")
            narrow, held = reading.entries(reading.only(text, of, reading.FROM_ENTRIES), wanted)
            parts = reading.pieces(narrow)
            brief = "" if wanted and not held else brief
            if line and brief and len(parts) > 1:
                await self.out.act_state(run.account, line, messages.reading(why, len(parts)), running=True)
            said = ""
            if text.strip() and brief and not found:
                held_in = injection.entries(got.address, text, got.result.outside)
                said, flagged = await self._read(run, parts, brief, changes, line, held_in)
            said = found or said
            left = run.prompt.ceiling - run.prompt.tokens()
            if found and run.agent == scopes.WEB and len(said) / context.CHARS_PER_TOKEN > left:
                said = reading.ARTICLE_TOO_LARGE.format(chars=len(said))
        except reading.TooLarge as e:
            return str(e)
        except OutOfCalls:
            said, cut = "", NO_CALLS
        except (ContextOverflow, context.TooLong):
            said, cut = "", NO_ROOM
        except (asyncio.CancelledError, ModelUnavailable):
            raise
        except Exception as e:
            logs.failed(log, "reader call failed")
            said, cut = "", f"the reader failed ({type(e).__name__})"
        left_out = await self._flag(run, flagged)
        if left_out:
            said = reading.joined([reading.still(said, text, left_out)])
            text, changes = "", ""
        changes = "" if found and changes == reading.UNCHANGED else changes
        page = reading.page_lines(got.address, text, changes) if got.number else ""
        unread = not found and (said == reading.NOTHING or (not brief and not changes))
        outline = reading.outline(text) if unread and got.address else ""
        told = NOT_READ.format(why=cut) if cut else reading.unlabelled(said)
        told = reading.NO_ENTRY.format(text=wanted) if text.strip() and wanted and not held and not cut else told
        named = reading.checked(said, text) if got.number and not found else ""
        read = [] if page else reading.sources(name, arguments, got.result.read, got.address)
        held = reading.HELD_INJECTION.format(source="page" if got.address else "result") if left_out else ""
        listed = blacklist.named(run.account, text) if got.address else ""
        report = "\n".join(filter(None, [page, *(f"Did: {d}" for d in did), told, held, named, outline, listed, *read]))
        return scopes.brief("{report}", report=report)

    async def _flag(self, run: Run, flagged: dict[str, Outside]) -> list[Outside]:
        """The one place that decides what the verified injection lines of a result do: the parts that the report
        leaves out, and a card for the words that no card of their source has."""
        account, left_out = run.account, []
        sources: dict[injection.Source, list[str]] = {}
        for quote, part in flagged.items():
            sources.setdefault(injection.source(part), []).append(quote)
        for found, quotes in sources.items():
            answers = {q: injection.answered(account, found, q) for q in quotes}
            new = [q for q in quotes if not answers[q]]
            if new:
                await self.out.card(account, injection.card(account, run.ctx.task.topic, found, new))
            known = {q: state for q, state in answers.items() if state}
            if known:
                account.audit({"injection": found.key, "text": list(known), "answers": list(known.values())})
            if any(state != injection.NOT_ATTACK for state in answers.values()):
                left_out += [part for q, part in flagged.items() if injection.source(part) == found]
        return left_out

    async def _read(
        self, run: Run, parts: list[str], brief: str, changes: str, call: str, held_in: list[Outside]
    ) -> tuple[str, dict[str, Outside]]:
        """The reader's text for one result: one call for each piece, at the same time, each knowing only its piece and
        the brief. `call`: the tool call whose result it is, in each record. With the text, each verified injection
        quote and the part of the result that holds it."""
        account, tree, topic = run.account, run.ctx.task.tree, run.ctx.task.topic
        date = context.date_line(time.time(), self.config.timezone)
        changes = scopes.brief("{lines}", lines=changes) if changes and changes != reading.UNCHANGED else ""
        flagged: dict[str, Outside] = {}

        async def one(n: int, piece: str) -> str:
            llm = self.llm.of(scopes.READER)
            msgs = reading.message(piece, n, len(parts), brief, changes, date)
            seen = scopes.brief("{piece}", piece=piece) + "\n" + changes
            found: dict[str, Outside] = {}
            for last in (False, True):
                async with tree.reading:
                    if tree.budget.left <= 0:
                        raise OutOfCalls
                    tree.budget.take()
                    seat = pool.Claim(account.address, pool.EXTRA, topic, self._extra_waits(account, topic))
                    try:
                        reply = await llm.chat(
                            msgs,
                            [reading.DONE],
                            max_tokens=reading.reply_tokens(piece, ANSWER_TOKENS),
                            seat=seat,
                            tool_choice="none",
                            thinking=False,
                            sampling=READER_SAMPLING,
                        )
                    except BaseException:
                        tree.budget.give()
                        raise
                    finally:
                        self.llm.local.seats.give(seat)
                self.cache.add("reader", reply.prompt_tokens, reply.cached_tokens, reply.timings.get("prompt_ms", 0))
                said, quotes, dropped = reading.flags((reply.content or "").strip(), piece, held_in)
                held, made_up = reading.on_piece(said, seen)
                found |= quotes
                self._count(run, llm.model, reply.usage)
                await run.record(
                    {
                        **model_record(llm.model, reply),
                        "kind": "reader",
                        **({"call": call} if call else {}),
                        "piece": n,
                        "of": len(parts),
                        "cut": reply.cut,
                        "off_piece": made_up,
                    }
                )
                await self._step(run, reply, await llm.context_tokens(self.config.context_tokens), llm.model)
                if last or not reading.echoes(said, brief):
                    break
            if dropped:
                log.warning("reader: %d injection lines dropped, no outside part of the piece has their words", dropped)
            flagged.update(found)
            if made_up:
                log.warning("reader: %d reply lines dropped, they are not in the piece", made_up)
            if not said:
                raise NoText
            return reading.NONE if reading.echoes(said, brief) else noted(held, reply.cut)

        try:
            return reading.joined(await gather_all(one(n, piece) for n, piece in enumerate(parts, 1))), flagged
        except NoText:
            return NOT_READ.format(why=NO_TEXT), flagged

    async def _check(self, run: Run, schedule: dict) -> tuple[str, str]:
        """One run of a watch: its calls at the same time, with no model. The hash of what they gave, and, when that
        changed or a call failed, their reports for the scheduled run ("" for a quiet check)."""
        calls = schedule["watch"]
        real, muted = run.ctx.approvals, MUTED.set(True)
        run.ctx.approvals = _Unasked(real)

        async def one(call: dict) -> tuple[Fetched, list[str]]:
            asked: list[str] = []
            mine = UNASKED.set(asked)
            try:
                return await self._fetch(run, call["tool"], dict(call["args"]), brief=False), asked
            finally:
                UNASKED.reset(mine)

        try:
            got = await gather_all(one(call) for call in calls)
            given = [
                (c["tool"], c["args"], f.result.error, f.result.text) for c, (f, _) in zip(calls, got, strict=True)
            ]
            seen = hashlib.sha256(json.dumps(given, sort_keys=True, default=str).encode()).hexdigest()
            if seen == schedule.get("seen") and not any(f.result.error for f, _ in got):
                return seen, ""

            async def told(call: dict, fetched: Fetched, asked: list[str]) -> str:
                if asked:
                    return NO_APPROVAL.format(title=asked[0])
                if fetched.result.error:
                    return scopes.brief("{error}", error=fetched.result.text)
                did = action_lines([f"{call['tool']}: {fetched.result.did}"] if fetched.result.did else [])
                narrowing = {k: call[k] for k in (FROM, FILTER) if call.get(k)}
                arguments = json.dumps({**call["args"], **narrowing})
                return await self._report(run, call["tool"], arguments, fetched, call.get("brief", ""), did)

            reports = await gather_all(told(c, f, asked) for c, (f, asked) in zip(calls, got, strict=True))
        finally:
            MUTED.reset(muted)
            run.ctx.approvals = real
            for tab in run.tabs.values():
                tab.ctx.approvals = real if tab.ctx is run.ctx else real.lent(run.seat, tab.ctx.browser)
        heads = [
            WATCH_CALL.format(n=n, tool=c["tool"], args=json.dumps(c["args"], ensure_ascii=False))
            for n, c in enumerate(calls, 1)
        ]
        return seen, "\n\n".join(f"{head}\n{report}" for head, report in zip(heads, reports, strict=True))

    async def _woke(
        self, account: Account, topic: int, answer: str, why: str, check: dict, record: list[str], run: Run | None
    ) -> None:
        said = "" if check.get("quiet") or unsaid(answer) else answer.strip()
        _, show = background.ran(account, topic, not why, bool(said) and not why, check.get("seen", ""))
        goes_on = background.schedule_of(account, topic) is not None
        if why:
            said = messages.check_failed(why, goes_on) if show == "error" else ""
        elif not said and show == "recovered":
            said = messages.CHECK_WORKS
        kept = {"why": why} if why else {}
        account.transcript({"kind": "answer", "text": said, "job": "wake", **({} if said else {"quiet": True}), **kept})
        if said and run:
            run.closed(await self.send(account, said))
        elif said:
            await self.send(account, said)
        if check.get("own") and (said or record):
            told = markers.neutralise(said) + context.did_note(list(record))
            log = context.log_of(account, topic)
            context.exchange(log, WOKE.format(n=check.get("n", 0)), told, time.time(), self.config.timezone)
        if check.get("own") and run:
            await self._bar(run, self._topic_bar(account, topic, run.prompt.window))
        if said and not why and run:
            await self._title(account, topic, run, woke=True)


class NoText(Exception):
    pass


RESULT_TOO_LARGE = (
    "[sha: the result has {chars:,} characters: too large for what is left of this topic. Get a smaller part of it.]"
)


def fitted(prompt: context.Prompt, message: dict) -> dict:
    """A tool result that would leave the topic's prompt over its budget: in its place, its size. The log keeps only
    what still fits, so one large result never makes a topic full for good."""
    if not prompt.window or prompt.tokens() + math.ceil(context.estimate([message]) * prompt.scale) <= prompt.ceiling:
        return message
    return {**message, "content": RESULT_TOO_LARGE.format(chars=len(str(message.get("content") or "")))}


def counts_of(account: Account, topic: int, checkpoint: dict | None) -> live.Spent:
    """A topic's counts: its checkpoint and the records of its transcript after it, or all its records when the
    transcript was rewritten since. It only reads files: safe in another thread."""
    path = account.transcript_file(topic)
    if checkpoint:
        spent = live.Spent(checkpoint)
        try:
            return live.counted(spent, parsed(account.vault.stream(path, spent.at, strict=True)))
        except Moved:
            pass
    spent = live.Spent()
    return live.counted(spent, parsed(account.vault.stream(path, spent.at)))


async def gather_all(coroutines) -> list:
    tasks = [asyncio.ensure_future(c) for c in coroutines]
    try:
        return await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


def numbers(items: dict[int, Item]) -> str:
    return ", ".join(map(str, sorted(items)))


def item_stopped(report: str) -> bool:
    return report.split("\n", 1)[0].partition(". ")[2].startswith("stopped: ")


def why_stopped(e: BaseException) -> str:
    return messages.STOPPED_BY_USER if isinstance(e, asyncio.CancelledError) else messages.MODEL_DOWN


def noted(text: str, cut: bool, between: str = " ") -> str:
    return f"{text}{between}({scopes.CUT})".strip() if cut else text


def with_images(text: str, images: list[Image]) -> list[dict]:
    """A message's content with the person's photos, for a model that takes images."""
    parts = [{"type": "text", "text": text}]
    return parts + [{"type": "image_url", "image_url": {"url": f"data:{i.mime};base64,{i.b64}"}} for i in images]


MAX_ACTION_LINE = 200


def action_lines(record: list[str] | None) -> list[str]:
    """A request's record as the chat's ✓ lines: each action that changed something, in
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
