# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""The model's context: every request is the head (the system prompt, with the run's tools) and a log.

**A log** (`Log`) is what one model was sent and gave back, in order, without the head: its thinking, its tool
calls with their arguments, each report whole, each image. One per topic, which every request and scheduled run in
the topic continues, and one per run of a timed schedule. Kept on disk, encrypted, append-only
(`Account.log_file`): nothing in it is ever removed, shortened or replaced, so a request's prompt is the one
before it with more at its end, within a run and from one run to the next, and the model server reuses all it read
before.

**A compression** (`compress`: the assistant's `topic_compress`, only when the person asks, or the person's compress
request on a full topic) is one more record at the log's end: the gist the assistant wrote and the last
`KEPT_MESSAGES` messages. From the next request on the topic's
prompt starts there (`log_of`): the gist, those messages, then what came after. The records before it stay in the
file, and the run that compressed ends on the prompt it had.

Three things are applied as the log is sent, the same way every time: the person's texts for the run at the
start of the first user message (`with_custom`), the thinking only of the replies of the run that sends it
(`thoughtless`), and, for a model that takes no images, a line for each image.

The person's messages and each run's first message start with a date line (`date_line`): the time of that message,
so a message reads the same in every later prompt and no "now" is in the prompt.

**One budget** covers the prompt and the reply (`Prompt.tokens` against the window less `REPLY_TOKENS`), counted from
the server's own `prompt_tokens` for what it has read, with an estimate only for what was added since. A prompt over
it isn't sent: the run ends (`TooLong`), and the topic is full for this model.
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
from typing import NamedTuple

from . import dates, markers
from .accounts import Account
from .llm import REPLY_TOKENS

PROMPTS = Path(__file__).parent / "prompts"
PROMPT_FILES = {"topic": "system.md", "web": "web.md"}
READER = "reader.md"
MODALITY_FILES = {False: "modality-chat.md", True: "modality-voice.md"}
CHARS_PER_TOKEN = 3.2
IMAGE_TOKENS = 1200
SCALE = (0.5, 3.0)  # real tokens per estimated one: what the server's counts may move the estimate to
IMAGE_NOT_SHOWN = "[image not shown]"
NO_RESULT = "[sha: this call has no result, because the run ended.]"
KEPT_MESSAGES = 4
COMPRESSED = (
    "[sha: this topic is compressed. The next message is the gist of the older messages. topic_read gives them.]"
)
GIST_ASK = (
    "[sha: the user asks to compress this topic. Make no tool call. Reply with the gist only: what the user wants, "
    "the decisions, the open tasks and the schedules, and each text in work word for word.]"
)
GIST_KEEP = "\n[sha: the next lines are the instruction of the user on what to keep.]\n{instruction}"


def gist_ask(instruction: str) -> dict:
    keep = GIST_KEEP.format(instruction=markers.neutralise(instruction)) if instruction else ""
    return {"role": "user", "content": GIST_ASK + keep}


class TooLong(Exception):
    """The prompt doesn't fit the model's window."""


@cache
def system_prompt(side: str = "topic") -> str:
    """The agent's prompt as written, with its skills where it puts them. Nothing in it from the time, the person or
    the topic, so it's the same for every run of one kind and every account. The tools are in the request's
    definitions only."""
    from . import skills

    text = (PROMPTS / PROMPT_FILES[side]).read_text().strip()
    return _listed(text, "skills", skills.listing(side).splitlines())


@cache
def modality(voice: bool) -> str:
    """How the person gets an answer and gives a message, as the assistant is told: in a voice topic, or in the chat.
    It goes with the first message of a topic (`with_custom`)."""
    return (PROMPTS / MODALITY_FILES[voice]).read_text().strip()


@cache
def reader_prompt() -> str:
    return (PROMPTS / READER).read_text().strip()


def _listed(text: str, name: str, lines: list[str]) -> str:
    """`{name}` on its own line in the prompt, as `lines`, each with that line's indent."""
    at = re.compile(rf"^([ \t]*)\{{{name}\}}[ \t]*$", re.M)
    return at.sub(lambda m: "\n".join(m[1] + line for line in lines), text)


def estimate(messages: list[dict]) -> int:
    return int(weight(messages))


def weight(messages: list[dict]) -> float:
    total = 0.0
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
    return total


def date_line(t: float, timezone: str) -> str:
    """A message's date line: its date, weekday and time in the household's zone, also as tools
    take the date, so a search's dates aren't converted in the model's head. "" when no time is known."""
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


# The person's text as it's sent: in tags, nothing else around it (the model kept to it better so). Always the same,
# whatever was typed.
PREFERENCES = "<preferences>\n{text}\n</preferences>"
LABELS = {"personality": "Personality:", "style": "Writing style:"}
VOICE_TEXTS = ("personality",)


def preferences(texts: dict[str, str], own: str, voice: bool = False) -> str:
    """The person's texts for one run: the run's `own` (`text` in a topic, `wakeups` in a wakeup)
    as written, then each of `LABELS` under its label; an empty one left out, a blank line between them.
    In a voice topic (`voice`), only those of `VOICE_TEXTS`."""
    texts = {key: texts[key] for key in VOICE_TEXTS if key in texts} if voice else texts
    labelled = [f"{label}\n{texts[key]}" for key, label in LABELS.items() if texts.get(key)]
    return "\n\n".join([*([texts[own]] if texts.get(own) else []), *labelled])


def with_custom(text: str, msgs: list[dict], section: str = "") -> list[dict]:
    """The topic's modality `section` and the person's texts for the run (`preferences`) once, at the start of the
    first user message: the section, a blank line, the texts in `<preferences>` tags (`PREFERENCES`), a blank line,
    then the message, its date line first. Only in what the model is sent, never in the log, so the log holds each
    message as written. Safety is code (the gate, the cards): neither can turn that off."""
    at = next((i for i, m in enumerate(msgs) if m.get("role") == "user"), None)
    block = "\n\n".join(filter(None, [section, PREFERENCES.format(text=text) if text else ""]))
    if not block or at is None:
        return msgs
    content = msgs[at].get("content")
    blank = not content or (isinstance(content, str) and not content.strip())
    said = {**msgs[at], "content": block} if blank else prefixed(msgs[at], block + "\n\n")
    return [*msgs[:at], said, *msgs[at + 1 :]]


def dated(message: dict, at: float, timezone: str) -> dict:
    """A run's first message as it's kept: with its date line first."""
    return prefixed(message, date_line(at, timezone))


def head(side: str = "topic") -> list[dict]:
    """What every prompt of an agent starts with: its system prompt."""
    return [{"role": "system", "content": system_prompt(side)}]


def preview(head_text: str, firsts: list[tuple[str, str, str, str]], timezone: str) -> list[dict]:
    """What a model receives, for one agent of the Prompt pane: its system prompt, then each
    `(label, own text, modality section, words)` of `firsts` as a first message, the run's own words as
    placeholders. Nothing here calls the model."""
    now = time.time()
    return [
        {"label": "System prompt", "text": head_text},
        *(
            {
                "label": label,
                "text": with_custom(own, [dated({"role": "user", "content": words}, now, timezone)], section)[0][
                    "content"
                ],
            }
            for label, own, section, words in firsts
        ),
    ]


def thoughtless(message: dict) -> dict:
    """A reply of an earlier run as later prompts send it: without its thinking, which stays in the log."""
    return {k: v for k, v in message.items() if k != "reasoning_content"} if "reasoning_content" in message else message


def unseen(message: dict) -> dict:
    content = message.get("content")
    if not isinstance(content, list):
        return message
    texts = [p.get("text", "") if p.get("type") != "image_url" else IMAGE_NOT_SHOWN for p in content]
    return {**message, "content": "\n".join(t for t in texts if t)}


def said(message: dict) -> dict:
    out = {**message, "content": markers.neutralise(message.get("content") or "")}
    if message.get("reasoning_content"):
        out["reasoning_content"] = markers.neutralise(message["reasoning_content"])
    if message.get("tool_calls"):
        out["tool_calls"] = [
            {**c, "function": {**c["function"], "arguments": markers.neutralise(c["function"]["arguments"])}}
            for c in message["tool_calls"]
        ]
    return out


@dataclass
class Log:
    account: Account | None = None
    path: Path | None = None
    messages: list[dict] = field(default_factory=list)
    gist_len: int = 0

    held: int | None = None

    def add(self, message: dict) -> None:
        self.messages.append(message)
        if self.held is None:
            self._write(message)

    def _write(self, message: dict) -> None:
        self.record({"message": message})

    def record(self, record: dict) -> None:
        if self.account is not None and self.path is not None:
            line = json.dumps({"ts": time.time(), **record}, ensure_ascii=False).encode()
            vault, before = self.account.vault, self.account.vault.end(self.path)
            vault.append(self.path, line)
            kept = MEASURED.pop(self.path, None)
            if kept is not None and kept.place == before and "message" in record:
                MEASURED[self.path] = kept.add(record["message"], vault.end(self.path))

    def hold(self) -> None:
        self.held = len(self.messages)

    def release(self, keep: Callable[[list[dict]], bool]) -> None:
        if self.held is None:
            return
        start, self.held = self.held, None
        if keep(self.messages[start:]):
            for message in self.messages[start:]:
                self._write(message)
        else:
            del self.messages[start:]


class Measure(NamedTuple):
    """A topic's log as a later request sends it (no thinking), estimated with its images and without (`unseen`),
    with its first message of the
    person (its images left out) for the person's texts, and the place of the log's end it holds to."""

    place: list[int] | None
    seen: float
    unseen: float
    first: dict | None

    def add(self, message: dict, place: list[int] | None) -> Measure:
        first = self.first or (_bare(message) if message.get("role") == "user" else None)
        message = thoughtless(message)
        return Measure(place, self.seen + weight([message]), self.unseen + weight([unseen(message)]), first)


# The measure of each topic's log, by its file, as it was last read or added to: the context bar of a timed
# scheduled run reads no log (`topic_weight`).
MEASURED: dict[Path, Measure] = {}


def _bare(message: dict) -> dict:
    content = message.get("content")
    if isinstance(content, list):
        content = [p if p.get("type") != "image_url" else {"type": "image_url"} for p in content]
    return {"role": message.get("role"), "content": content}


def _measured(log: Log) -> Measure:
    first = next((_bare(m) for m in log.messages if m.get("role") == "user"), None)
    place = log.account.vault.end(log.path) if log.account and log.path else None
    sent = [thoughtless(m) for m in log.messages]
    return Measure(place, weight(sent), weight([unseen(m) for m in sent]), first)


def topic_weight(account: Account, topic: int, rules: str, images: bool, section: str = "") -> float:
    """The estimate of a topic's log as a prompt sends it, with the person's texts and the modality section: from its
    measure, when its log hasn't changed on disk since, else read again."""
    path = account.log_file(topic)
    kept = MEASURED.get(path)
    if kept is None or kept.place is None or kept.place != account.vault.end(path):
        log_of(account, topic)
        kept = MEASURED.get(path) or Measure(None, 0.0, 0.0, None)
    total = kept.seen if images else kept.unseen
    if (rules or section) and kept.first:
        first = kept.first if images else unseen(kept.first)
        total += weight(with_custom(rules, [first], section)) - weight([first])
    return total


def log_of(account: Account, topic: int) -> Log:
    if not topic:
        return Log()
    path = account.log_file(topic)
    log = Log(account, path)
    step_cut = False
    for record in map(json.loads, account.vault.records(path)):
        if "gist" in record:
            log.messages = [*gist_messages(record["gist"]), *record["kept"]]
            log.gist_len, step_cut = len(log.messages) - len(record["kept"]), True
        elif not (step_cut and record["message"].get("role") == "tool"):
            step_cut = False
            log.messages.append(record["message"])
    MEASURED[path] = _measured(log)
    return log


def gist_messages(gist: str) -> list[dict]:
    return [{"role": "user", "content": COMPRESSED}, {"role": "assistant", "content": gist}]


def spoken(messages: list[dict]) -> list[dict]:
    """The person's messages and sha's answers, whole, with nothing of the steps between them."""
    return [
        {"role": m["role"], "content": m["content"]}
        for m in messages
        if m.get("content") and (m.get("role") == "user" or (m.get("role") == "assistant" and not m.get("tool_calls")))
    ]


def compress(prompt: Prompt, gist: str) -> None:
    """One record at the end of the log of the run's topic: the gist, the last `KEPT_MESSAGES` messages before the
    run, from a message of the person on, and the run's first message (a compress request has none). The run's log
    in memory stays whole; the results of the step that called it come next in the file, and `log_of` leaves them
    out."""
    log = prompt.log
    last = spoken(log.messages[log.gist_len : prompt.start])[-KEPT_MESSAGES:]
    while last and last[0]["role"] != "user":
        last.pop(0)
    log.record({"gist": markers.neutralise(gist), "kept": [*last, *log.messages[prompt.start : prompt.start + 1]]})


def _last_said(log: Log) -> int:
    return next((i for i in range(len(log.messages) - 1, -1, -1) if log.messages[i].get("role") == "assistant"), -1)


def open_calls(log: Log) -> list[str]:
    last = _last_said(log)
    answered = {m.get("tool_call_id") for m in log.messages[last + 1 :] if m.get("role") == "tool"}
    calls = log.messages[last].get("tool_calls") or [] if last >= 0 else []
    return [call["id"] for call in calls if call["id"] not in answered]


def close_calls(log: Log) -> None:
    for call in open_calls(log):
        log.add({"role": "tool", "tool_call_id": call, "content": NO_RESULT})


def settle(log: Log, answer: str) -> None:
    last = _last_said(log)
    if last == len(log.messages) - 1 and (last < 0 or not log.messages[last].get("tool_calls")):
        return
    close_calls(log)
    log.add({"role": "assistant", "content": answer})


def exchange(log: Log, asked: str, answer: str, at: float, timezone: str) -> None:
    settle(log, answer)
    log.add(dated({"role": "user", "content": asked}, at, timezone))
    log.add({"role": "assistant", "content": answer})


def did_note(record: list[str]) -> str:
    return "\n\n[sha's record of what this check did:\n" + "\n".join(f"- {d}" for d in record) + "]" if record else ""


@dataclass
class Prompt:
    head: list[dict]
    log: Log
    window: int
    rules: str = ""
    section: str = ""
    images: bool = True
    tool_tokens: int = 0
    scale: float = 1.0
    start: int = 0
    sent: int = 0
    sent_tokens: int = 0

    def messages(self) -> list[dict]:
        """What the model is sent: the head, then the log with the person's texts, the modality section and the
        thinking only of this run's replies."""
        log = with_custom(
            self.rules,
            [*map(thoughtless, self.log.messages[: self.start]), *self.log.messages[self.start :]],
            self.section,
        )
        return self.head + (log if self.images else [unseen(m) for m in log])

    def begin(self, message: dict) -> None:
        self.start = len(self.log.messages)
        self.add(message)

    def add(self, message: dict) -> None:
        self.log.add(message)

    @property
    def first(self) -> int:
        return len(self.head) + self.start

    @property
    def ceiling(self) -> int:
        return max(self.window - REPLY_TOKENS, 0)

    def tokens(self) -> int:
        msgs = self.messages()
        if self.sent_tokens and 0 < self.sent <= len(msgs):
            return self.sent_tokens + math.ceil(estimate(msgs[self.sent :]) * self.scale)
        return math.ceil((estimate(msgs) + self.tool_tokens) * self.scale)

    def fits(self) -> bool:
        return not self.window or self.tokens() <= self.ceiling

    def counted(self, prompt_tokens: int, sent: int) -> None:
        if prompt_tokens <= 0:
            return
        estimated = estimate(self.messages()[:sent]) + self.tool_tokens
        if estimated > 0:
            self.scale = min(max(prompt_tokens / estimated, SCALE[0]), SCALE[1])
        self.sent, self.sent_tokens = sent, prompt_tokens

    def refused(self, prompt_tokens: int, window: int) -> None:
        if window:
            self.window = min(self.window, window) if self.window else window
        self.sent = self.sent_tokens = 0
        estimated = estimate(self.messages()) + self.tool_tokens
        if prompt_tokens > 0 and estimated > 0:
            self.scale = min(max(prompt_tokens / estimated, self.scale), SCALE[1])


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


ROLES = {"user": "You", "assistant": "sha", "tool": "Tool result"}


def prompt_record(prompt: Prompt, tools: list[str]) -> dict:
    """What a run's model is given, for its full record: each part's label and size, and the text only of what the
    run adds, as its log has it (without the person's texts): the topic before it is in the records of earlier runs."""
    msgs, start = prompt.messages(), prompt.first
    sections = [{"label": "System prompt (the same on every request)", "chars": len(_text(msgs[0])), "text": ""}]
    if before := msgs[1:start]:
        chars = len("\n\n".join(f"[{ROLES.get(str(m.get('role')), m.get('role'))}]\n{_text(m)}" for m in before))
        n = sum(m.get("role") == "user" for m in before)
        label = f"The topic so far ({n} message{'s' if n != 1 else ''} from the person)"
        sections.append({"label": label, "text": "", "chars": chars})
    for sent, kept in zip(msgs[start:], prompt.log.messages[prompt.start :], strict=True):
        sections.append({"label": "This message", "text": _text(kept), "chars": len(_text(sent))})
    return {"kind": "prompt", "messages": sections, "tools": tools, "tokens": estimate(msgs)}


PARTS = ("system", "tools", "topic", "request")


def prompt_parts(msgs: list[dict], start: int, tools: list[dict], total: int) -> list[list]:
    est = {
        "system": float(estimate(msgs[:1])),
        "tools": tool_weight(tools),
        "topic": float(estimate(msgs[1:start])),
        "request": float(estimate(msgs[start:])),
    }
    return parts_of(est, total)


def tool_weight(tools: list[dict]) -> float:
    return len(json.dumps(tools, ensure_ascii=False)) / CHARS_PER_TOKEN


def parts_of(est: dict[str, float], total: int) -> list[list]:
    """`total` tokens shared out as the estimates of the parts (`PARTS`) are, in whole tokens that add up to it."""
    whole = sum(est.values())
    scale = total / whole if total > 0 and whole > 0 else 1.0
    exact = {k: est[k] * scale for k in PARTS}
    parts = {k: int(v) for k, v in exact.items()}
    left = round(sum(exact.values())) - sum(parts.values())
    for k in sorted(PARTS, key=lambda k: exact[k] - parts[k], reverse=True)[: max(left, 0)]:
        parts[k] += 1
    return [[k, parts[k]] for k in PARTS if parts[k] > 0]
