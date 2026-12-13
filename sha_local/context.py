# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""The model's context for one continuous chat (SPEC §4): what a prompt holds, and how it's kept within the window.

Layers, in this order:
  1. system prompt (byte-identical for every run of one kind and every account: its tools listed in it) + tool
     definitions
  2. the turns of the topic going on now: the person's messages and sha's final answers, each with its request's
     details (thinking, tool calls, the start of each long result, its notes)
  3. the current run: its tool calls and results

The person's messages and each run's first message start with a date line (`date_line`): the time of that message,
from what's stored with it, so a message reads the same in every later prompt and no "now" is in the prompt.

**A prompt is a log** (`Prompt`). A run's prompt is built once, when it starts (`build`), and from then on only
grows at its end: the model server reuses its work for the longest prefix shared with the request before, and
the hybrid models roll back only to a message's start, so one changed character in the middle costs the whole
prompt again. Nothing is recomputed per step: the topic's turns are as they were when the run started.

**One budget** covers every layer and the reply (`Prompt.tokens` against the window less `REPLY_TOKENS`),
counted from the server's own `prompt_tokens` for what it has read, with an estimate only for what was added
since. Past `CUT_AT` of it the prompt is cut (`cut`): rarely, deep (to `CUT_TO`), and in the stored log itself,
so it stays cut. A cut turns the run's older long results into stubs (a line and their start), then hides the
topic's older turns (`shrink_topic`, kept on the topic). Before it, the agent asks the model what the task still
needs from what goes (`BEFORE_CUT`), and keeps the answer as notes.

Older chat isn't in the context: the model finds it with topic_search when it needs it, with the rest of
the history (email, calendar too). A run's results leave the prompt when it ends; its answer stays, with its
thinking, its tool calls, the start of each long result and its notes.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

from . import dates, markers, topics
from .accounts import Account, turn_time
from .llm import REPLY_TOKENS
from .tools.scopes import PRIVATE_READ, PRIVATE_WRITE, TOPIC, WEB

PROMPTS = Path(__file__).parent / "prompts"
PROMPT_FILES = {TOPIC: "system.md", WEB: "web.md", PRIVATE_READ: "private_read.md", PRIVATE_WRITE: "private_write.md"}
CHARS_PER_TOKEN = 3.2
IMAGE_TOKENS = 1200
TURNS_BUDGET = 20_000  # tokens of the topic's turns, at most
TURNS_SHARE = 0.25  # and at most this share of the window
TURNS_KEEP = 0.5  # a topic past its budget is cut to this share of it: few cuts, each deep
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
MIN_CHARS = 400  # a result this long may be cut; a shorter one costs less whole than its stub
GIST_CHARS = 200  # of a result's first lines, in its stub
RESULT_CUT = "[sha: result cut{size}. Its start:]\n{start}"
RESULT_CUT_HERE = "\n[sha: result cut here, {tokens:,} tokens in all]"


class TooLong(Exception):
    """The prompt doesn't fit the window and nothing more can be cut from it."""


def system_prompt(tools: list[dict], side: str) -> str:
    """The side's prompt as written (`PROMPT_FILES`), with the side's skills and the run's
    tools listed where it puts them (SPEC §3.5): each tool as "name: description", in name order. Nothing in it from
    the time or the person, so it's the same for every run of one kind and every account."""
    fn = [t.get("function") or {} for t in tools]
    return _system(tuple(sorted(f"{f.get('name', '')}: {f.get('description', '')}" for f in fn)), side)


@cache
def _system(tools: tuple[str, ...], side: str) -> str:
    from . import skills

    text = (PROMPTS / PROMPT_FILES[side]).read_text().strip()
    return _listed(_listed(text, "skills", skills.listing(side).splitlines()), "tools", list(tools))


def _listed(text: str, name: str, lines: list[str]) -> str:
    """`{name}` on its own line in the prompt, as `lines`, each with that line's indent."""
    at = re.compile(rf"^([ \t]*)\{{{name}\}}[ \t]*$", re.M)
    return at.sub(lambda m: "\n".join(m[1] + line for line in lines), text)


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
        total += len(m.get("reasoning_content") or "") / CHARS_PER_TOKEN
        for call in m.get("tool_calls") or []:
            total += len(call["function"]["arguments"]) / CHARS_PER_TOKEN
    return int(total)


CUT = "[{count} earlier messages of this topic aren't shown here; topic_search {topic} finds them]\n\n"


def date_line(t: float, timezone: str) -> str:
    """A message's date line (SPEC §4.2.44-47): its date, weekday and time in the household's zone, also as tools
    take the date, so a search's dates aren't converted in the model's head (2026-11-29: three calendar searches
    went to 2025). From the time stored with the message, so it's the same in every later prompt; "" when none is
    known."""
    if not t:
        return ""
    when = dt.datetime.fromtimestamp(t, dates.tz(timezone))
    return (
        f"Date: {when.strftime('%d/%m/%Y %H:%M')} ({when.strftime('%Y-%m-%d')} in tools), a {when.strftime('%A')} "
        f"({timezone}).\n"
    )


def prefixed(message: dict, text: str) -> dict:
    """The message with `text` at its start, an image message's too; as it was when `text` is ""."""
    content = message.get("content")
    if not text or not isinstance(content, str | list):
        return message
    if isinstance(content, str):
        return {**message, "content": text + content}
    return {**message, "content": [{"type": "text", "text": text}, *content]}


def turns_budget(window: int = 0) -> int:
    """What the topic's turns may take of a window (0: no window known)."""
    return min(TURNS_BUDGET, int(window * TURNS_SHARE)) if window else TURNS_BUDGET


def shown_from(account: Account, topic: int) -> float:
    """Where the topic's shown turns start, after its first exchange (`fit_topic`): a turn's time, 0 for all."""
    try:
        return float((topics.get(account, topic) or {}).get("shown_from", 0) or 0)
    except (TypeError, ValueError):
        return 0.0


# The person's text as it's sent: in tags, nothing else around it (the person's call, 2026-12-08: the model kept to
# it better so). Always the same, whatever was typed.
PREFERENCES = "<preferences>\n{text}\n</preferences>"


def with_custom(text: str, msgs: list[dict]) -> list[dict]:
    """One of the person's texts (SPEC §3.5.19-38) once, at the start of the first user message: in
    `<preferences>` tags (`PREFERENCES`), a blank line, then the message, its date line first (SPEC §3.5.32-33).
    Your Prompt in a topic's run: its first turn, never cut (`_fit`), so it's the same message on every request of
    the topic, the newest message is only its date line and what was typed, and the prompt's start stays the same
    from one request to the next. Wakeups in a wakeup: its brief. Only in what the model is sent: the turns, the
    run's log and the transcript keep each message as written. Safety is code (the gate, the cards): neither can
    turn that off."""
    at = next((i for i, m in enumerate(msgs) if m.get("role") == "user"), None)
    if not text or at is None:
        return msgs
    block = PREFERENCES.format(text=text)
    content = msgs[at].get("content")
    blank = not content or (isinstance(content, str) and not content.strip())
    said = {**msgs[at], "content": block} if blank else prefixed(msgs[at], block + "\n\n")
    return [*msgs[:at], said, *msgs[at + 1 :]]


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


def topic_messages(
    turns: list[dict], topic: int, timezone: str, start: float = 0, budget: int | None = None
) -> list[dict]:
    """The turns of topic `topic` in view, as messages: its first exchange always (the goal and its limits, SPEC
    §4.1), then the shown ones. Where turns were left out, the first message after the gap says so before its date
    line, with how to read them (the harness's words, only when something was cut)."""
    first, rest, cut = _fit(turns, topic, start, budget)
    lead = [m for i, t in enumerate(first) for m in shown_turn(t, i, timezone)]
    more = [m for i, t in enumerate(rest, len(first)) for m in shown_turn(t, i, timezone)]
    if cut and more:
        more[0] = prefixed(more[0], CUT.format(count=cut, topic=topic))
    return lead + more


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
    account: Account, task: list[dict], timezone: str, at: float, tools: list[dict], topic: int = 0, window: int = 0
) -> list[dict]:
    """A run's prompt as it starts: the head (with the run's `tools`), the topic's turns, and `task` (its first
    message, sent at `at`, its date line's time). Built once per run (`Prompt`), never per step. `topic`: the topic
    the run works in: only its turns are shown (SPEC §4.1). `window`: the model's, which bounds the turns' budget."""
    turns = account.load_context()["turns"]
    shown = topic_messages(turns, topic, timezone, shown_from(account, topic), turns_budget(window))
    return head(tools, TOPIC) + with_custom(account.rules, shown + dated(task, at, timezone))


def dated(task: list[dict], at: float, timezone: str) -> list[dict]:
    """A run's first messages as sent: the first starts with its date line (SPEC §4.2.44)."""
    return [prefixed(strip(task[0]), date_line(at, timezone)), *map(strip, task[1:])]


def head(tools: list[dict], side: str) -> list[dict]:
    """What every prompt starts with: its side's system prompt, with the run's tools listed. A wakeup and a sub-task
    start with it too, with their own tools."""
    return [{"role": "system", "content": system_prompt(tools, side)}]


HEAD = 1  # messages in `head`


def preview(tools: list[dict], side: str, firsts: list[tuple[str, str, str]], timezone: str) -> list[dict]:
    """What the model receives, for one tab of the Prompt pane (SPEC §7.4): `head` with the side's `tools`, then each
    `(label, own text, words)` of `firsts` as the run's first message, the run's own words as placeholders. Nothing
    here calls the model."""
    now = time.time()
    return [
        {"label": "System prompt", "text": head(tools, side)[0]["content"]},
        *(
            {
                "label": label,
                "text": with_custom(own, dated([{"role": "user", "content": words}], now, timezone))[0]["content"],
            }
            for label, own, words in firsts
        ),
    ]


@dataclass
class Prompt:
    """One run's prompt, as a log (SPEC §4): `opening` (the head, the topic's turns, the run's first message),
    built once, then the run's own messages, only ever added at the end. `cut` is the one thing that changes
    what's already there.

    `task` holds the run's messages with the harness's own keys (`_name`: the tool's; `_cut`: a stub stands for it
    now; `_kind`; `_after`: a skill and a sub-task's step line added after a result), stripped when sent."""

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


def _own(m: dict) -> str:
    """A tool message's result, without what was added after it."""
    content = m.get("content") or ""
    return content[: -len(m["_after"]) - 2] if m.get("_after") else content


def _long(m: dict) -> bool:
    return m.get("role") == "tool" and len(_own(m)) >= MIN_CHARS


def gist(text: str) -> str:
    """A result's first lines, on one line: what its stub keeps of it."""
    return " ".join(" ".join(text.split("\n")[:3]).split())[:GIST_CHARS]


def stub(text: str, tokens: int = 0) -> str:
    """What stands in a prompt for a result that was cut: a line, its size when known, and its start."""
    return RESULT_CUT.format(size=f", {tokens:,} tokens" if tokens else "", start=gist(text))


def _with_after(m: dict, text: str) -> str:
    """What was added after a result stays: its skill (SPEC §3.5.8-11), a sub-task's step line."""
    return text + "\n\n" + m["_after"] if m.get("_after") else text


def cuttable(task: list[dict]) -> list[list[int]]:
    """The results a cut would take: each long one still whole, and each screenshot, from before the model's
    latest step (it hasn't read that step's results yet)."""
    last = max((i for i, m in enumerate(task) if m.get("role") == "assistant"), default=-1)
    out = []
    for unit in _units(task):
        if unit[0] > last:
            continue
        taken = [i for i in unit if not task[i].get("_cut") and (_long(task[i]) or task[i].get("_kind") == "image")]
        if taken:
            out.append(taken)
    return out


def _stub(task: list[dict], units: list[list[int]], scale: float = 1.0) -> list[str]:
    """In place: each result becomes its stub, each screenshot a line. The tool names of the results stubbed."""
    names = []
    for unit in units:
        for i in unit:
            m = task[i]
            if m.get("_kind") == "image":
                task[i] = {"role": "user", "content": SHOT_CUT, "_kind": "image", "_cut": True}
                continue
            own = _own(m)
            text = stub(own, math.ceil(len(own) / CHARS_PER_TOKEN * scale))
            task[i] = {**m, "content": _with_after(m, text), "_cut": True}
            names.append(m.get("_name", ""))
    return names


def cut(prompt: Prompt) -> dict:
    """Cut the prompt to `CUT_TO` of what it may hold (SPEC §4.2.7-10), in the log itself: every long result
    and screenshot from before the model's latest step becomes a stub (a line, its size, its start); then, if that
    isn't enough, the topic's older turns are hidden (`Prompt.shrink`). The latest step's results stay. What was
    cut: {"results": tool names, "turns": bool}; empty when nothing could be."""
    target = int(prompt.ceiling * CUT_TO)
    units = cuttable(prompt.task)
    names = _stub(prompt.task, units, prompt.scale)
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
    return {"results": names, "turns": turns}


def stubbed(prompt: Prompt, m: dict) -> dict:
    """A step's result as its stub, for the notes side call before a cut: a long result's start, a screenshot's
    line. Short results stay."""
    if m.get("_kind") == "image":
        return {"role": "user", "content": SHOT_CUT, "_kind": "image", "_cut": True}
    if not _long(m):
        return m
    return {**m, "content": _with_after(m, stub(_own(m), prompt.size([{"content": _own(m)}])))}


def _start(prompt: Prompt, m: dict, room: int) -> dict:
    """A long result too large for the room left: as much of its start as fits, at least its first lines, then a
    line that says where it was cut. Still a whole result to a later cut."""
    own = _own(m)
    tokens = prompt.size([{"content": own}])
    chars = max(int(room / prompt.scale * CHARS_PER_TOKEN) - len(_with_after(m, "")) - 60, GIST_CHARS)
    return {**m, "content": _with_after(m, own[:chars] + RESULT_CUT_HERE.format(tokens=tokens))}


def admit(prompt: Prompt, step: list[dict], reserve: int = 0) -> None:
    """Add a step's results to the prompt (SPEC §4.2): in order, each whole while it fits the room left less
    `reserve`, else its start (`_start`), a screenshot a line. After it the prompt is at or below `CUT_AT` of what
    it may hold, short results aside."""
    prompt.step_at, prompt.step = len(prompt.task), list(step)
    room = prompt.room() - reserve
    for m in step:
        size = prompt.size([m])
        if size > room and m.get("_kind") == "image":
            m = stubbed(prompt, m)
        elif size > room and _long(m):
            m = _start(prompt, m, room)
        size = prompt.size([m])
        prompt.add(m)
        room -= size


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
    return "\n".join(
        [m.get("reasoning_content") or "", text, *(f"→ {c.get('name', '')}({c.get('arguments', '')})" for c in calls)]
    ).strip()


def prompt_record(msgs: list[dict], task_len: int, tools: list[str]) -> dict:
    """What the model was given at a request's start, for its full record (SPEC §7.4.37-39), each part labelled so
    the person sees what was in view and what was cut. The system prompt is the same on every request: its size
    only. The newest message is the task's first."""
    parts: list[dict] = []
    start = len(msgs) - task_len
    for i, m in enumerate(msgs):
        text, role = _text(m), m.get("role")
        if i == 0 and role == "system":
            parts.append({"label": "System prompt (the same on every request)", "chars": len(text), "text": ""})
            continue
        if text.startswith("[") and "earlier messages of this topic aren't shown here" in text.split("\n", 1)[0]:
            cut, _, text = text.partition("\n\n")
            parts.append({"label": "Cut here", "text": cut})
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


_ALONE = ("System prompt", "Cut here", "This message")

# The prompt bar's parts (SPEC §7.4.40-42), in its order, from the full record's sections.
PARTS = ("system", "tools", "topic", "request")
_PART_OF = (
    ("System prompt", "system"),
    ("The topic", "topic"),
    ("Cut here", "topic"),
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
    steps were (2026-11-29). Without it, a change made in a request that then ran out of steps looked still to do,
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


NOT_KEPT = "[result not kept]"  # a call that never returned


def _result(step: dict) -> str:
    """A tool call's result as a later request sees it (SPEC §4.2.25-29): a long one's stub (a line and its start),
    a short one whole; a call that never returned, "[result not kept]" and an error's words. Then what the call
    changed (a change's own short result isn't kept: it only says the same, with advice for that moment)."""
    mine = [RESULT_CUT.format(size="", start="").rstrip()] if step.get("cut") else []
    if step.get("result"):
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


def shown_turn(turn: dict, n: int, timezone: str) -> list[dict]:
    """One kept turn as later requests see it. An answer comes after its request's tool calls, the way the model
    made them, and alone in its own message: a "[sha's record …]" block written after the answer, in its message,
    was copied by the model into an answer the person saw (2026-11-29). Without the calls an answer has no trace of
    where it came from: asked "how did you find that out?" about a date found in an email, the model said it had
    made it up (2026-11-29). Its notes come before the answer (`turn_notes`): what a request that ran out of steps
    or was stopped had found. A turn kept before its steps were shows its record (`did_note`). The person's message
    starts with its date line, from its stored time (SPEC §4.2.44-46)."""
    if turn["role"] != "assistant":
        return [{"role": turn["role"], "content": date_line(turn_time(turn), timezone) + turn["content"]}]
    if not turn.get("steps"):
        return [*turn_notes(turn), {"role": "assistant", "content": turn["content"] + did_note(turn.get("record"))}]
    calls = [m for g in _calls(turn, n) for m in g]
    return [*calls, *turn_notes(turn), {"role": "assistant", "content": turn["content"]}]


def cost(turns: list[dict]) -> int:
    """The kept turns' tokens as the model reads them, their tool calls and date lines included (a date line is as
    long in any zone, near enough)."""
    return estimate([m for i, t in enumerate(turns) for m in shown_turn(t, i, "UTC")])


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
    at: float = 0,
) -> dict:
    """One exchange in topic `topic`. `record`: what the request changed (SPEC §4.2.25-29); `steps`:
    its model calls and tool calls (§4.2.25-29); `notes`: what its model kept at each cut and at the
    step limit (§4.2.15-19), the newest TURN_NOTES_CHARS; all shown with the answer to later requests in the
    topic. `quiet`: a `waiting` check's line (SPEC §4.1.14, §4.1.51, §4.1.54): the topic keeps only its newest
    one, so it replaces the one before (whose record, if any, stays). `at`: when the person's message came, its date
    line's time (SPEC §4.2.44-46); now when not given."""
    conv = account.load_context()
    if quiet:
        conv["turns"] = _without_quiet(conv["turns"], topic)
    now = time.time()
    asked = at or now
    kept = "\n\n".join(n for n in notes or [] if n)[-TURN_NOTES_CHARS:]
    conv["turns"].extend(
        [
            {
                "role": "user",
                "content": user_text,
                "ts": dt.datetime.fromtimestamp(asked).strftime("%Y-%m-%d %H:%M"),
                "t": asked,
                "topic": topic,
                **({"quiet": True} if quiet else {}),
            },
            {
                "role": "assistant",
                "content": answer,
                "ts": dt.datetime.fromtimestamp(now).strftime("%Y-%m-%d %H:%M"),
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
