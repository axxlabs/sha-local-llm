# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""The model's context for one continuous chat (SPEC §4): what a prompt holds, and how it's kept within the window.

Layers, in this order:
  1. system prompt (static, byte-identical for every request and account) + tool definitions
  2. a <context> message: today's date, the person and their profile (approved facts)
  3. the turns of the topic going on now: the person's messages and sha's final answers, each with its request's
     details (thinking, tool calls, stubs of their results, its notes)
  4. the current run: its tool calls and results

**A prompt is a log** (`Prompt`). A run's prompt is built once, when it starts (`build`), and from then on only
grows at its end: the model server reuses its work for the longest prefix shared with the request before, and
the hybrid models roll back only to a message's start, so one changed character in the middle costs the whole
prompt again. Nothing is recomputed per step: the date, the memories and the topic's turns are as they were when
the run started.

**One budget** covers every layer and the reply (`Prompt.tokens` against the window less `REPLY_TOKENS`),
counted from the server's own `prompt_tokens` for what it has read, with an estimate only for what was added
since. Past `CUT_AT` of it the prompt is cut (`cut`): rarely, deep (to `CUT_TO`), and in the stored log itself,
so it stays cut. A cut turns the run's older results into stubs (each stored whole under a handle,
tools/results.py), then hides the topic's older turns (`shrink_topic`, kept on the topic). Before it, the agent
asks the model what the task still needs from what goes (`BEFORE_CUT`), and keeps the answer as notes.

Older chat isn't in the context: each topic leaves its memory entry (SPEC §5.4), which the model finds with
conversation_search when it needs it, with the rest of the history (email, calendar too). The approved facts
are always in view. A run's results leave the prompt when it ends; its answer stays, with its thinking, its tool
calls, its results' handles and its notes.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

from . import dates, markers, topics
from .accounts import Account, turn_time
from .llm import REPLY_TOKENS
from .tools import memory, results

PROMPTS = Path(__file__).parent / "prompts"
CHARS_PER_TOKEN = 3.2
IMAGE_TOKENS = 1200
TURNS_BUDGET = 20_000  # tokens of the topic's turns, at most
TURNS_SHARE = 0.25  # and at most this share of the window
TURNS_KEEP = 0.5  # a topic past its budget is cut to this share of it: few cuts, each deep
TOPIC_CHARS = 1_200  # one topic's entry
CUT_AT = 0.9  # a step's results never take the prompt past this share of the window less the reply
CUT_TO = 0.5  # to this share
NOTES_CHARS = 2_000  # the notes one question leaves (before a cut, at the step limit)
NOTES_TOKENS = 700  # the reply to that question
TURN_NOTES_CHARS = 6_000  # a request's notes kept with its turn: the newest
SCALE = (0.5, 3.0)  # real tokens per estimated one: what the server's counts may move the estimate to
# Asked by the harness at the end of the prompt, before a cut and at the step limit; the reply is the notes
BEFORE_CUT = (
    "[sha: the results above, except the latest, are cut next. Write what the task still needs from them: facts, "
    "numbers, names, links, what's done, what's left. Short lines. Nothing needed: NONE]"
)
AT_LIMIT = (
    "[sha: the step limit is reached. Write what the task found and what's left, for the next request. "
    "Short lines. Nothing: NONE]"
)
TASK_NOTES = "[sha's notes from the results cut above:\n{text}]"
TURN_NOTES = "[sha's notes from this request:\n{text}]"
SHOT_CUT = "[an earlier screenshot, cut]"


class TooLong(Exception):
    """The prompt doesn't fit the window and nothing more can be cut from it."""


@cache
def system_prompt(model: str = "") -> str:
    """The base prompt with the skills' list, then the model's own file when it has one (SPEC §3.5): the same for
    every request and account on that model. Another model's prompt cache starts empty anyway."""
    from . import skills

    parts = [
        (PROMPTS / "core.md").read_text().strip().replace("<skills/>", skills.listing()),
        (PROMPTS / "chat.md").read_text().strip(),
    ]
    own = PROMPTS / "models" / f"{model}.md"
    if model and own.is_file():
        parts.append(own.read_text().strip())
    return "\n\n".join(parts)


def estimate(messages: list[dict]) -> int:
    total = 0
    for m in messages:
        content = m.get("content")
        if isinstance(content, list):
            for part in content:
                total += (
                    IMAGE_TOKENS if part.get("type") == "image_url" else len(part.get("text", "")) / CHARS_PER_TOKEN
                )
        else:
            total += len(content or "") / CHARS_PER_TOKEN
        for call in m.get("tool_calls") or []:
            total += len(call["function"]["arguments"]) / CHARS_PER_TOKEN
    return int(total)


def context_block(account: Account, timezone: str, household: str, now: dt.datetime | None = None) -> str:
    now = now or dates.now(timezone)
    return (
        # The date comes before the memory, so the model reads every fact knowing what day it is. The cost: a new
        # day changes the block from the date on, so the memory is read again once a day (SPEC §4).
        "<context>\n"
        f"You are talking with: {account.label} ({account.address.split(':', 1)[0]} chat). Household: {household}.\n"
        # The date also as tools take it, so a search's dates aren't converted in the model's head (2026-11-29: three
        # calendar searches went to 2025).
        f"Today: {now.strftime('%d/%m/%Y')} ({now.strftime('%Y-%m-%d')} in tools), a {now.strftime('%A')} "
        f"({timezone}).\n"
        "\n"
        "What you remember about them (each fact approved by them):\n"
        f"{memory.for_context(account)}\n\n"
        f"{active_topics(account)}"
        "Other topics of this conversation aren't shown here: find them with conversation_search, or read one by "
        "its number with topic_read.\n"
        "</context>"
    )


def active_topics(account: Account) -> str:
    """The topics that go on without the person in them, so the model knows they exist (SPEC §4.1.35-36)."""
    lines = topics.context_lines(account)
    return ("Topics going on in the background:\n" + "\n".join(lines) + "\n\n") if lines else ""


CUT = "[{count} earlier messages of this topic aren't shown here; topic_read {topic} reads them]\n\n"
NOTES = "[sha's notes on this topic, covering what's cut above:\n{text}]\n\n"


def turns_budget(window: int = 0) -> int:
    """What the topic's turns may take of a window (0: no window known)."""
    return min(TURNS_BUDGET, int(window * TURNS_SHARE)) if window else TURNS_BUDGET


def shown_from(account: Account, topic: int) -> float:
    """Where the topic's shown turns start, after its first exchange (`fit_topic`): a turn's time, 0 for all."""
    try:
        return float((topics.get(account, topic) or {}).get("shown_from", 0) or 0)
    except (TypeError, ValueError):
        return 0.0


def topic_notes(conv: dict, topic: int, start: float = 0, budget: int | None = None) -> str:
    """The topic's memory entry when part of it is cut (SPEC §4.1): the gist of what's out of view."""
    if not cut_count(conv.get("turns", []), topic, start, budget):
        return ""
    entry = next((e for e in conv.get("topics", []) if e.get("n") == topic), None)
    text = str((entry or {}).get("text", "")).strip()
    return NOTES.format(text=text) if text else ""


# The person's text as it's sent: in tags, nothing else around it (the person's call, 2026-12-08: the model kept to
# it better so). Always the same, whatever was typed.
PREFERENCES = "<preferences>\n{text}\n</preferences>"


def with_custom(text: str, msgs: list[dict]) -> list[dict]:
    """One of the person's texts (SPEC §3.5.19-37) once, at the start of the first user message after the head: in
    `<preferences>` tags (`PREFERENCES`), a blank line, then the message. Your Prompt in a topic's run: its first
    turn, never cut (`_fit`), so it's the same message on every request of the topic, the newest message is only
    what was typed and the prompt's start stays the same from one request to the next. Wakeups in a wakeup: its
    brief. Only in what the model is sent: the turns, the run's log and the transcript keep each message as
    written. Safety is code (the gate, the cards): neither can turn that off."""
    at = next((i for i, m in enumerate(msgs) if m.get("role") == "user"), None)
    if not text or at is None:
        return msgs
    first, content = msgs[at], msgs[at].get("content")
    block = PREFERENCES.format(text=text)
    if isinstance(content, str):
        said: str | list = block + "\n\n" + content if content.strip() else block
    elif isinstance(content, list):
        said = [{"type": "text", "text": block + "\n\n"}, *content] if content else block
    else:
        return msgs
    return [*msgs[:at], {**first, "content": said}, *msgs[at + 1 :]]


def with_notes(task: list[dict], notes: str) -> list[dict]:
    """The notes at the head of the newest message, after everything cached (SPEC §4.1): only they are read anew."""
    if not notes or not task:
        return task
    first = task[0]
    if first.get("role") == "user" and isinstance(first.get("content"), str):
        return [{**first, "content": notes + first["content"]}, *task[1:]]
    return [{"role": "user", "content": notes.rstrip()}, *task]


def _fit(
    turns: list[dict], topic: int, start: float = 0, budget: int | None = None, keep: float = TURNS_KEEP
) -> tuple[list[dict], list[dict], int]:
    """Topic `topic`'s first exchange, the turns shown after it, and how many are hidden between them.

    `start`: where the shown turns began when the topic was last cut (`shown_from`); nothing more is hidden while
    they fit `budget`, so from one request to the next the topic only grows at its end. Past the budget, the
    oldest shown go until `keep` of it is left: one deep cut, not one exchange at every request, which changed
    the prompt near its start each time and had the whole topic read again."""
    budget = TURNS_BUDGET if budget is None else budget
    mine = [t for t in turns if t.get("topic") == topic]
    first, rest = mine[:2], mine[2:]
    at = next((i for i, t in enumerate(rest) if turn_time(t) >= start), len(rest)) if start else 0
    at -= at % 2  # an exchange is two turns
    if cost(first + rest[at:]) > budget:
        while at < len(rest) and cost(first + rest[at:]) > budget * keep:
            at += 2
    return first, rest[at:], at


def cut_count(turns: list[dict], topic: int, start: float = 0, budget: int | None = None) -> int:
    """How many of the topic's turns are out of view now (SPEC §4.1): the person is told when this grows."""
    return _fit(turns, topic, start, budget)[2]


def topic_turns(turns: list[dict], topic: int, start: float = 0, budget: int | None = None) -> list[dict]:
    """The turns of topic `topic` in view: its first exchange always (the goal and its limits, SPEC §4.1), then
    the shown ones. Where turns were left out, the first one after the gap says so, with how to read them (the
    harness's words, only when something was cut)."""
    first, rest, cut = _fit(turns, topic, start, budget)
    if not cut or not rest:
        return first + rest
    head = {**rest[0], "content": CUT.format(count=cut, topic=topic) + rest[0]["content"]}
    return [*first, head, *rest[1:]]


def fit_topic(
    account: Account, topic: int, window: int = 0, budget: int | None = None, keep: float = TURNS_KEEP
) -> int:
    """Before a run: hide the topic's older turns if they outgrew their budget, and keep where the shown ones
    start on the topic, so later requests show the same until the next cut. Returns how many are hidden."""
    budget = turns_budget(window) if budget is None else budget
    turns = account.load_context().get("turns", [])
    start = shown_from(account, topic)
    _, shown, hidden = _fit(turns, topic, start, budget, keep)
    rest = [t for t in turns if t.get("topic") == topic][2:]
    # The first shown turn's time; with none shown, just past the last hidden one
    new = turn_time(shown[0]) if shown else (turn_time(rest[-1]) + 0.001 if rest and hidden else 0.0)
    if hidden and new != start:
        topics.update(account, topic, lambda e: {**e, "shown_from": new}, quiet=True)
    return hidden


def shrink_topic(account: Account, topic: int, budget: int) -> bool:
    """During a run whose prompt must shrink: hide the topic's older turns down to `budget` tokens. True if more
    are hidden now."""
    turns = account.load_context().get("turns", [])
    before = cut_count(turns, topic, shown_from(account, topic), 10**12)
    return fit_topic(account, topic, budget=max(budget, 0), keep=1.0) > before


def build(
    account: Account,
    task: list[dict],
    timezone: str,
    household: str,
    now: dt.datetime | None = None,
    topic: int = 0,
    model: str = "",
    fresh: bool = False,
    window: int = 0,
) -> list[dict]:
    """A run's prompt as it starts: the head, the topic's turns, and `task` (its first message). Built once per
    run (`Prompt`), never per step. `topic`: the topic the run works in: only its turns are shown (SPEC §4.1).
    `fresh`: none (a wakeup starts fresh, from its schedule alone; 2026-12-01, the person's call). `window`: the
    model's, which bounds the turns' budget."""
    conv = {} if fresh else account.load_context()
    start, budget = (shown_from(account, topic), turns_budget(window)) if conv else (0.0, None)
    turns = topic_turns(conv.get("turns", []), topic, start, budget) if conv else []
    shown = [m for i, t in enumerate(turns) for m in shown_turn(t, i)]
    notes = topic_notes(conv, topic, start, budget) if conv else ""
    rest = with_custom(account.rules, shown + with_notes([strip(m) for m in task], notes))
    return head(account, timezone, household, now, model) + rest


def head(
    account: Account, timezone: str, household: str, now: dt.datetime | None = None, model: str = ""
) -> list[dict]:
    """What every prompt of a person starts with on a day: the system prompt, their <context> block. A wakeup and
    a sub-task start with it too."""
    return [
        {"role": "system", "content": system_prompt(model)},
        {"role": "user", "content": context_block(account, timezone, household, now)},
        {"role": "assistant", "content": "Understood."},
    ]


HEAD = 3  # messages in `head`


@dataclass
class Prompt:
    """One run's prompt, as a log (SPEC §4): `opening` (the head, the topic's turns, the run's first message),
    built once, then the run's own messages, only ever added at the end. `cut` is the one thing that changes
    what's already there.

    `task` holds the run's messages with the harness's own keys (`_handle`: the result is stored under it; `_cut`:
    a stub stands for it now; `_kind`), stripped when sent."""

    open: Callable[[list[dict]], list[dict]]  # the opening for this first message (`build`)
    task: list[dict]
    window: int
    tool_tokens: int = 0  # the tool definitions, estimated
    scale: float = 1.0  # real tokens per estimated one, from the server's counts
    shrink: Callable[[int], bool] | None = None  # hide the topic's older turns down to this many tokens
    opening: list[dict] = field(default_factory=list)
    step_at: int = 0  # where the latest step's results start in `task`, as `admit` added them
    step: list[dict] = field(default_factory=list)  # those results as they came, before `admit`
    sent: int = 0  # messages in the last request the server counted
    sent_tokens: int = 0  # its prompt tokens, as the server counted them
    cuts: int = 0
    shrunk: bool = False  # `shrink` found nothing more to hide
    notes: list[str] = field(default_factory=list)  # what the model kept at each cut and at the step limit

    def __post_init__(self) -> None:
        self.opening = self.open(self.task[:1])

    def messages(self) -> list[dict]:
        return self.opening + [strip(m) for m in self.task[1:]]

    def add(self, message: dict) -> None:
        self.task.append(message)

    @property
    def ceiling(self) -> int:
        """What a prompt may hold: the window less the reply."""
        return max(self.window - REPLY_TOKENS, 0)

    def tokens(self) -> int:
        """The whole prompt now, every layer: the server's count of what it last read, and an estimate (scaled by
        what its counts have shown) of what was added since; all estimated before the first count and after a
        cut."""
        msgs = self.messages()
        if self.sent_tokens and 0 < self.sent <= len(msgs):
            return self.sent_tokens + math.ceil(estimate(msgs[self.sent :]) * self.scale)
        return math.ceil((estimate(msgs) + self.tool_tokens) * self.scale)

    def counted(self, prompt_tokens: int, sent: int) -> None:
        """The server read a request of `sent` messages and counted `prompt_tokens`."""
        if prompt_tokens <= 0:
            return
        estimated = estimate(self.messages()[:sent]) + self.tool_tokens
        if estimated > 0:
            self.scale = min(max(prompt_tokens / estimated, SCALE[0]), SCALE[1])
        self.sent, self.sent_tokens = sent, prompt_tokens

    def refused(self, prompt_tokens: int, window: int) -> None:
        """The server refused the prompt as too long: its counts, when it gave them, correct the estimate."""
        if window:
            self.window = min(self.window, window) if self.window else window
        self.sent = self.sent_tokens = 0
        estimated = estimate(self.messages()) + self.tool_tokens
        if prompt_tokens > 0 and estimated > 0:
            self.scale = min(max(prompt_tokens / estimated, self.scale), SCALE[1])
        elif estimated > 0:  # no count: the estimate was too low by at least what would have fit
            self.scale = min(max(self.scale * 1.25, (self.window + 1) / estimated), SCALE[1])

    def room(self) -> int:
        """What a step's results may still add: up to `CUT_AT` of what the prompt may hold."""
        return int(self.ceiling * CUT_AT) - self.tokens()

    def size(self, messages: list[dict]) -> int:
        """These messages' tokens, estimated and scaled by the server's counts."""
        return math.ceil(estimate([strip(m) for m in messages]) * self.scale)

    def can_cut(self) -> bool:
        """A cut could take something: an older result or screenshot, or older turns of the topic."""
        return bool(cuttable(self.task) or (self.shrink and not self.shrunk and self.turns_cost()))

    def turns_cost(self) -> int:
        """The topic's turns in the opening, estimated."""
        return estimate(self.opening[HEAD:-1])


def _units(task: list[dict]) -> list[list[int]]:
    """The run's results, each with the screenshots that came with it: indexes into `task`, oldest first."""
    units: list[list[int]] = []
    for i, m in enumerate(task):
        if m.get("role") == "tool":
            units.append([i])
        elif m.get("_kind") == "image" and units:
            units[-1].append(i)
    return units


def cuttable(task: list[dict]) -> list[list[int]]:
    """The results a cut would take: each stored one still whole, and each screenshot, from before the model's
    latest step (it hasn't read that step's results yet)."""
    last = max((i for i, m in enumerate(task) if m.get("role") == "assistant"), default=-1)
    out = []
    for unit in _units(task):
        if unit[0] > last:
            continue
        taken = [
            i for i in unit if not task[i].get("_cut") and (task[i].get("_handle") or task[i].get("_kind") == "image")
        ]
        if taken:
            out.append(taken)
    return out


def _stub(task: list[dict], units: list[list[int]], scale: float = 1.0, found: dict | None = None) -> list[str]:
    """In place: each result becomes its stub, each screenshot a line. The handles of the results stubbed.
    `found`: handle → what the notes' report found in it, for its stub."""
    handles = []
    for unit in units:
        for i in unit:
            m = task[i]
            if m.get("_kind") == "image":
                task[i] = {"role": "user", "content": SHOT_CUT, "_kind": "image", "_cut": True}
                continue
            content = m.get("content") or ""
            own = content[: -len(m["_skill"]) - 2] if m.get("_skill") else content  # the result, not its skill
            tokens = math.ceil(len(own) / CHARS_PER_TOKEN * scale)
            text = results.stub(m["_handle"], content, tokens, (found or {}).get(m["_handle"], ""))
            if m.get("_skill"):  # the skill added with it stays (SPEC §3.5.8-11)
                text += "\n\n" + m["_skill"]
            task[i] = {**m, "content": text, "_cut": True}
            handles.append(m["_handle"])
    return handles


def cut(prompt: Prompt, found: dict | None = None) -> dict:
    """Cut the prompt to `CUT_TO` of what it may hold (SPEC §4.2.7-10), in the log itself: every stored result
    and screenshot from before the model's latest step becomes a stub (its handle, its size, its first lines);
    then, if that isn't enough, the topic's older turns are hidden (`Prompt.shrink`). The latest step's results
    stay. `found`: handle → a finding, for its stub. What was cut: {"results": handles, "turns": bool}; empty when
    nothing could be."""
    target = int(prompt.ceiling * CUT_TO)
    units = cuttable(prompt.task)
    handles = _stub(prompt.task, units, prompt.scale, found)
    if units:  # the server's count was of the prompt before
        prompt.sent = prompt.sent_tokens = 0
    over = prompt.tokens() - target
    turns = False
    if over > 0 and prompt.shrink and not prompt.shrunk and prompt.turns_cost():
        turns = prompt.shrink(max(prompt.turns_cost() - math.ceil(over / prompt.scale), 0))
        prompt.shrunk = not turns
        if turns:
            prompt.opening = prompt.open(prompt.task[:1])
            prompt.sent = prompt.sent_tokens = 0
    if not (units or turns):
        return {}
    prompt.sent = prompt.sent_tokens = 0
    prompt.cuts += 1
    return {"results": handles, "turns": turns}


def unseen(prompt: Prompt, m: dict, room: int | None = None) -> dict:
    """A step's result as it enters the prompt when it doesn't fit the room left: a stored result, its handle and
    its size (`room`: a result read again, with the room there is); a screenshot, a line. Short results stay."""
    if m.get("_kind") == "image":
        return {"role": "user", "content": SHOT_CUT, "_kind": "image", "_cut": True}
    if not m.get("_handle"):
        return m
    tokens = prompt.size([m])
    text = results.unseen(m["_handle"], tokens, room)
    if m.get("_skill"):  # the skill added with it stays (SPEC §3.5.8-11)
        text += "\n\n" + m["_skill"]
    return {**m, "content": text, "_cut": True}


def admit(prompt: Prompt, step: list[dict], reserve: int = 0, read: bool = False) -> list[str]:
    """Add a step's results to the prompt (SPEC §4.2): in order, each whole while it fits the room left less
    `reserve`, else as its stub (`unseen`). After it the prompt is at or below `CUT_AT` of what it may hold,
    short results aside. `read`: the step read stored results again, so a stub gives the room. The handles not
    shown."""
    prompt.step_at, prompt.step = len(prompt.task), list(step)
    room = prompt.room() - reserve
    out = []
    for m in step:
        size = prompt.size([m])
        if size > room and (m.get("_handle") or m.get("_kind") == "image"):
            m = unseen(prompt, m, max(room, 0) if read else None)
            out += [m["_handle"]] if m.get("_handle") else []
            size = prompt.size([m])
        prompt.add(m)
        room -= size
    return out


def notes_of(reply: str) -> str:
    """The model's answer to `BEFORE_CUT` or `AT_LIMIT` as notes: "" for none. Its words, from what it read:
    untrusted like a page (neutralised here, and its addresses never count as shown, SPEC §5.2.24-32)."""
    text = markers.neutralise(str(reply or "").strip())
    if text.upper().strip(" .[]*") in ("", "NONE"):
        return ""
    return text if len(text) <= NOTES_CHARS else text[:NOTES_CHARS] + " …(cut)"


def _text(m: dict) -> str:
    """A message as plain text for the prompt view: images as [image], tool calls as → name(args)."""
    content = m.get("content")
    if isinstance(content, list):
        text = "\n".join(
            p.get("text", "") if p.get("type") == "text" else "[image]" for p in content if isinstance(p, dict)
        )
    else:
        text = str(content or "")
    calls = [c.get("function", {}) for c in m.get("tool_calls") or [] if isinstance(c, dict)]
    return "\n".join([text, *(f"→ {c.get('name', '')}({c.get('arguments', '')})" for c in calls)]).strip()


def prompt_record(msgs: list[dict], task_len: int, tools: list[str]) -> dict:
    """What the model was given at a request's start, for its full record (SPEC §7.4.37-39), each part labelled so
    the person sees what was in view, what was cut and what came from memory. The system prompt is the same on every
    request: its size only. The newest message is the task's first; anything before it after the topic's messages
    is the notes (`with_notes`)."""
    parts: list[dict] = []
    start = len(msgs) - task_len
    for i, m in enumerate(msgs):
        text, role = _text(m), m.get("role")
        if i == 0 and role == "system":
            parts.append({"label": "System prompt (the same on every request)", "chars": len(text), "text": ""})
            continue
        if i == 1 and text.startswith("<context>"):
            parts.append({"label": "Context: today, the person, what sha remembers", "text": text})
            continue
        if i == 2 and role == "assistant" and text == "Understood.":
            continue
        if text.startswith("[") and "earlier messages of this topic aren't shown here" in text.split("\n", 1)[0]:
            cut, _, text = text.partition("\n\n")
            parts.append({"label": "Cut here", "text": cut})
        if text.startswith("[sha's notes on this topic"):
            notes, sep, rest = text.partition("]\n\n")
            parts.append({"label": "sha's notes on this topic (memory)", "text": notes + "]"})
            text = rest if sep else ""
            if not text:
                continue
        label = (
            "This message"
            if i == start
            else {"user": "You", "assistant": "sha", "tool": "Tool result"}.get(str(role), str(role))
            if i < start
            else {"user": "This request", "assistant": "sha", "tool": "Tool result"}.get(str(role), str(role))
        )
        parts.append({"label": label, "text": text})
    for p in parts:
        p.setdefault("chars", len(p["text"]))
    return {"kind": "prompt", "messages": _sections(parts), "tools": tools, "tokens": estimate(msgs)}


_ALONE = ("System prompt", "Context", "Cut here", "sha's notes on this topic", "This message")

# The prompt bar's parts (SPEC §7.4.40-42), in its order, from the full record's sections.
PARTS = ("system", "tools", "context", "topic", "notes", "request")
_PART_OF = (
    ("System prompt", "system"),
    ("Context", "context"),
    ("The topic", "topic"),
    ("Cut here", "topic"),
    ("sha's notes", "notes"),
    ("This message", "request"),
    ("This request", "request"),
)


def prompt_parts(msgs: list[dict], task_len: int, tools: list[dict], total: int) -> list[list]:
    """What a model call held, by part, in tokens: estimated from each section's characters (and the tool
    definitions'), scaled to the call's real prompt tokens (`total`) so they add up to it."""
    est = dict.fromkeys(PARTS, 0.0)
    est["tools"] = len(json.dumps(tools, ensure_ascii=False)) / CHARS_PER_TOKEN
    for section in prompt_record(msgs, task_len, [])["messages"]:
        kind = next((k for prefix, k in _PART_OF if section["label"].startswith(prefix)), "request")
        est[kind] += section["chars"] / CHARS_PER_TOKEN
    whole = sum(est.values())
    scale = total / whole if total > 0 and whole > 0 else 1.0
    exact = {k: est[k] * scale for k in PARTS}
    parts = {k: int(v) for k, v in exact.items()}
    # Rounded each on its own they could miss the total by one: what's left goes to the largest remainders
    left = round(sum(exact.values())) - sum(parts.values())
    for k in sorted(PARTS, key=lambda k: exact[k] - parts[k], reverse=True)[: max(left, 0)]:
        parts[k] += 1
    return [[k, parts[k]] for k in PARTS if parts[k] > 0]


def _sections(parts: list[dict]) -> list[dict]:
    """The topic's messages grouped around the cut, so the prompt's shape shows at a glance (2026-12-03: one part per
    message and tool call buried "Cut here" among ~150 others): first exchange, cut, latest messages."""
    cut = any(p["label"] == "Cut here" for p in parts)
    out: list[dict] = []
    group: list[dict] = []
    seen_cut = seen_message = False

    def close() -> None:
        if not group:
            return
        name = (
            "This request's steps"
            if seen_message
            else "The topic's latest messages"
            if seen_cut
            else "The topic's first exchange"
            if cut
            else "The topic so far"
        )
        text = "\n\n".join(f"[{p['label']}]\n{p['text']}" for p in group)
        n = sum(p["label"] in ("You", "This request") for p in group)
        label = f"{name} ({n} message{'s' if n != 1 else ''} from the person)"
        out.append({"label": label, "text": text, "chars": len(text)})
        group.clear()

    for p in parts:
        if p["label"].startswith(_ALONE):
            close()
            seen_cut = seen_cut or p["label"] == "Cut here"
            out.append(p)
            seen_message = seen_message or p["label"] == "This message"
        else:
            group.append(p)
    close()
    return out


MAX_RECORD = 40  # lines of a request's record kept: the latest


STEP_CHARS = 2_000  # one step's thinking, words or arguments, in a later request's view of it
DETAILS_CHARS = 16_000  # one request's details, the newest steps kept


def did_note(record: object) -> str:
    """What an earlier request changed, after its answer (SPEC §4.2.25-29): a turn kept before its
    steps were (2026-11-29). Without it, a fact saved in a request that then ran out of steps looked still to do,
    and was asked twice more (2026-11-26)."""
    if not isinstance(record, list) or not record:
        return ""
    return "\n\n[sha's record of what this request did:\n" + "\n".join(f"- {d}" for d in record) + "]"


def _cut(text: object) -> str:
    text = str(text or "").strip()
    return text if len(text) <= STEP_CHARS else text[:STEP_CHARS] + " …(cut)"


def _arguments(args: object) -> str:
    """A call's arguments as JSON the chat template can read, each text cut and neutralised (a page's words may be
    in them)."""
    try:
        value = json.loads(str(args or "{}"))
    except ValueError:
        value = {}
    if not isinstance(value, dict):
        value = {}
    clean = {k: markers.neutralise(_cut(v)) if isinstance(v, str) else v for k, v in value.items()}
    out = json.dumps(clean, ensure_ascii=False)
    return out if len(out) <= STEP_CHARS * 2 else "{}"


NOT_KEPT = "[result not kept]"  # a result from before results were stored


def _result(step: dict) -> str:
    """A tool call's result as a later request sees it (SPEC §4.2.25-29): the stub of a stored one (its
    handle, which `result_read` still reads, and its first lines), a short one whole; from before results were
    kept, or a call that never returned, "[result not kept]" and an error's words. Then what the call changed
    (a change's own short result isn't kept: it only says the same, with advice for that moment)."""
    mine = [results.STUB.format(handle=step["handle"])] if step.get("handle") else []
    if step.get("handle"):
        lines = [_cut(step.get("gist"))]
    elif step.get("result"):
        lines = [_cut(step["result"])]
    elif step.get("did"):  # a change: what it did says it
        lines = []
    else:
        mine = [NOT_KEPT]
        lines = [f"failed: {_cut(step['error'])}"] if step.get("error") else []
    lines += [f"did: {d}" for d in step.get("did") or []]
    # The harness's own line as it is; what a page or a tool said can't pose as one
    return "\n".join([*mine, *(x for x in [markers.neutralise("\n".join(x for x in lines if x))] if x)])


def _calls(turn: dict, n: int) -> list[list[dict]]:
    """An earlier request's tool-calling model calls as chat messages (SPEC §4.2.25-29): each an assistant
    message with its calls, its thinking as its text, then one tool message per call (`_result`). Model calls
    without tool calls (the answer, a draft sent back) aren't in it."""
    groups: list[list[dict]] = []
    pending: list[dict] = []  # the tool messages of the latest group, in call order
    for k, step in enumerate(s for s in turn.get("steps") or [] if isinstance(s, dict)):
        if step.get("kind") == "model" and step.get("calls"):
            ids = [f"h{n}s{k}c{c}" for c in range(len(step["calls"]))]
            words = "\n\n".join(_cut(step.get(f)) for f in ("reasoning", "text") if step.get(f))
            pending = [{"role": "tool", "tool_call_id": i, "content": NOT_KEPT} for i in ids]
            calls = [
                {
                    "id": i,
                    "type": "function",
                    "function": {"name": c.get("name", ""), "arguments": _arguments(c.get("args"))},
                }
                for i, c in zip(ids, step["calls"], strict=True)
            ]
            groups.append([{"role": "assistant", "content": markers.neutralise(words), "tool_calls": calls}, *pending])
            pending = list(pending)
        elif step.get("kind") == "tool" and pending:
            pending.pop(0)["content"] = _result(step)
    kept, size = [], 0
    for g in reversed(groups):
        cost = len(json.dumps(g, ensure_ascii=False))
        if kept and size + cost > DETAILS_CHARS:
            break
        kept.insert(0, g)
        size += cost
    if len(kept) < len(groups):
        first = kept[0][1]
        first["content"] = f"[{len(groups) - len(kept)} earlier steps of this request not shown]\n" + first["content"]
    return kept


def turn_notes(turn: dict) -> list[dict]:
    """What the request's model kept at its cuts and at the step limit, as a later request sees it: one message of
    the harness's, before the answer."""
    text = str(turn.get("notes") or "").strip()
    return [{"role": "user", "content": TURN_NOTES.format(text=markers.neutralise(text))}] if text else []


def shown_turn(turn: dict, n: int) -> list[dict]:
    """One kept turn as later requests see it. An answer comes after its request's tool calls, the way the model
    made them, and alone in its own message: a "[sha's record …]" block written after the answer, in its message,
    was copied by the model into an answer the person saw (2026-11-29). Without the calls an answer has no trace of
    where it came from: asked "how did you find that out?" about a date found in an email, the model said it had
    made it up (2026-11-29). Its notes come before the answer (`turn_notes`): what a request that ran out of steps
    or was stopped had found. A turn kept before its steps were shows its record (`did_note`)."""
    if turn["role"] != "assistant":
        return [{"role": turn["role"], "content": turn["content"]}]
    if not turn.get("steps"):
        return [*turn_notes(turn), {"role": "assistant", "content": turn["content"] + did_note(turn.get("record"))}]
    calls = [m for g in _calls(turn, n) for m in g]
    return [*calls, *turn_notes(turn), {"role": "assistant", "content": turn["content"]}]


def cost(turns: list[dict]) -> int:
    """The kept turns' tokens as the model reads them, their tool calls included."""
    return estimate([m for i, t in enumerate(turns) for m in shown_turn(t, i)])


def strip(m: dict) -> dict:
    return {k: v for k, v in m.items() if not k.startswith("_")}


KEEP_TURNS = 30 * 86400  # a quiet topic's turns are kept this long; an active one's (scheduled, waiting) always


def record_turn(
    account: Account,
    topic: int,
    user_text: str,
    answer: str,
    record: list[str] | None = None,
    steps: list[dict] | None = None,
    notes: list[str] | None = None,
    quiet: bool = False,
) -> dict:
    """One exchange in topic `topic`. `record`: what the request changed (SPEC §4.2.25-29); `steps`:
    its model calls and tool calls (§4.2.25-29); `notes`: what its model kept at each cut and at the
    step limit (§4.2.15-19), the newest TURN_NOTES_CHARS; all shown with the answer to later requests in the
    topic. `quiet`: a `waiting` check's line (SPEC §4.1.14, §4.1.51, §4.1.54): the topic keeps only its newest
    one, so it replaces the one before (whose record, if any, stays)."""
    conv = account.load_context()
    if quiet:
        conv["turns"] = _without_quiet(conv["turns"], topic)
    now = time.time()
    stamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    kept = "\n\n".join(n for n in notes or [] if n)[-TURN_NOTES_CHARS:]
    conv["turns"].extend(
        [
            {
                "role": "user",
                "content": user_text,
                "ts": stamp,
                "t": now,
                "topic": topic,
                **({"quiet": True} if quiet else {}),
            },
            {
                "role": "assistant",
                "content": answer,
                "ts": stamp,
                "t": now,
                "topic": topic,
                **({"quiet": True} if quiet else {}),
                **({"record": record[-MAX_RECORD:]} if record else {}),
                **({"steps": steps} if steps else {}),
                **({"notes": kept} if kept else {}),
            },
        ]
    )
    live = {e["n"] for e in topics.active(account)} | {topic}
    conv["turns"] = [t for t in conv["turns"] if t.get("topic") in live or turn_time(t) >= now - KEEP_TURNS]
    account.save_context(conv)
    # Stored results last as long as turns that can name them (tools/results.py)
    results.prune(account, topic)
    results.sweep(account, {t["topic"] for t in conv["turns"] if isinstance(t.get("topic"), int)})
    return conv


def _without_quiet(turns: list[dict], topic: int) -> list[dict]:
    """The topic's turns without its quiet line: a quiet exchange goes; one that changed something keeps its
    record, with no line."""
    out = []
    for t in turns:
        if t.get("topic") != topic or not t.get("quiet"):
            out.append(t)
        elif t["role"] == "assistant" and t.get("record"):
            out.append({**{k: v for k, v in t.items() if k != "quiet"}, "content": ""})
        elif t["role"] == "user" and _keeps_record(turns, t):
            out.append({k: v for k, v in t.items() if k != "quiet"})
    return out


def _keeps_record(turns: list[dict], user: dict) -> bool:
    i = next(i for i, t in enumerate(turns) if t is user)
    after = turns[i + 1] if i + 1 < len(turns) else {}
    return after.get("topic") == user.get("topic") and after.get("quiet") and bool(after.get("record"))


def save_topic(account: Account, n: int, title: str, text: str, started: float = 0) -> None:
    """Topic n's memory entry, replacing its earlier one (SPEC §5.4)."""
    conv = account.load_context()
    entries = [e for e in conv["topics"] if e.get("n") != n]
    text = text.strip()[:TOPIC_CHARS]
    if text:
        entries.append({"id": f"t{n}", "n": n, "title": title, "text": text, "ts": started or time.time()})
    conv["topics"] = entries
    account.save_context(conv)


def topic_memory(account: Account, n: int) -> str:
    """Topic n's memory entry, "" if it has none."""
    return next((e["text"] for e in account.load_context()["topics"] if e.get("n") == n), "")


def forget_topic(account: Account, topic_id: str) -> bool:
    conv = account.load_context()
    kept = [e for e in conv["topics"] if e.get("id") != topic_id]
    if len(kept) == len(conv["topics"]):
        return False
    conv["topics"] = kept
    account.save_context(conv)
    return True
