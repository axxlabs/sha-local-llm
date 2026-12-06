# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""Building the model's context for one continuous chat (SPEC §4).

Layers, in this order:
  1. system prompt (static, byte-identical for every request and account) + tool definitions
  2. a <context> message: today's date, the person and their profile (approved facts)
  3. the turns of the topic going on now: the person's messages and sha's final answers, each with its request's
     details (thinking, tool calls, what it changed)
  4. the current task: its tool calls and results

Older chat isn't in the context: each topic leaves its memory entry (SPEC §5.4), which the model finds with
conversation_search when it needs it, with the rest of the history (email, calendar too). The approved facts
are always in view.

llama.cpp reuses its work for the longest prefix shared with an earlier request, so everything that changes
comes after everything that doesn't. The tool results of a task are dropped when the task ends; its final answer
stays, with its thinking and tool calls, and the full traffic remains in the transcript file.
"""

from __future__ import annotations

import datetime as dt
import json
import time
from functools import cache
from pathlib import Path

from . import dates, markers, topics
from .accounts import Account, turn_time
from .llm import REPLY_TOKENS
from .tools import memory
from .tools import notes as task_notes

PROMPTS = Path(__file__).parent / "prompts"
CHARS_PER_TOKEN = 3.2
IMAGE_TOKENS = 1200
TURNS_BUDGET = 20_000  # tokens of the topic's turns; a longer topic keeps its newest
TOPIC_CHARS = 1_200  # one topic's entry
TASK_SHARE = 0.6  # past this share of the context, older page snapshots in the task are cut (`pace`)
NOTICE_SHARE = 0.45  # past this share, the model is told older pages are cut next, so it notes what it needs
KEEP_PAGES = 2  # the newest page results always stay whole
PAGES = ("page", "image")
NOTICE = "[Older pages are cut next. Note what the task needs from them.]"
STUB = "[earlier page, cut; notes keep what was needed] "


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
    """The topics that go on without the person in them, so the model knows they exist (SPEC §4.1 "Context")."""
    lines = topics.context_lines(account)
    return ("Topics going on in the background:\n" + "\n".join(lines) + "\n\n") if lines else ""


CUT = "[{count} earlier messages of this topic aren't shown here; topic_read {topic} reads them]\n\n"
NOTES = "[sha's notes on this topic, covering what's cut above:\n{text}]\n\n"


def topic_notes(conv: dict, topic: int) -> str:
    """The topic's memory entry when part of it is cut (SPEC §4.1): the gist of what's out of view."""
    if not cut_count(conv.get("turns", []), topic):
        return ""
    entry = next((e for e in conv.get("topics", []) if e.get("n") == topic), None)
    text = str((entry or {}).get("text", "")).strip()
    return NOTES.format(text=text) if text else ""


def with_notes(task: list[dict], notes: str) -> list[dict]:
    """The notes at the head of the newest message, after everything cached (SPEC §4.1): only they are read anew."""
    if not notes or not task:
        return task
    first = task[0]
    if first.get("role") == "user" and isinstance(first.get("content"), str):
        return [{**first, "content": notes + first["content"]}, *task[1:]]
    return [{"role": "user", "content": notes.rstrip()}, *task]


def _fit(turns: list[dict], topic: int) -> tuple[list[dict], list[dict], int]:
    """Topic `topic`'s first exchange, the newest turns after it that fit the budget, and how many were cut."""
    mine = [t for t in turns if t.get("topic") == topic]
    if cost(mine) <= TURNS_BUDGET:
        return mine, [], 0
    first, rest = mine[:2], mine[2:]
    cut = 0
    while rest and cost(first + rest) > TURNS_BUDGET:
        rest, cut = rest[2:], cut + 2
    return first, rest, cut


def cut_count(turns: list[dict], topic: int) -> int:
    """How many of the topic's turns are out of view now (SPEC §4.1): the person is told when this grows."""
    return _fit(turns, topic)[2]


def topic_turns(turns: list[dict], topic: int) -> list[dict]:
    """The turns of topic `topic` within the budget: its first exchange always (the goal and its limits, SPEC §4.1),
    then the newest that fit. Where turns were left out, the first one after the gap says so, with how to read them
    (the harness's words, only when something was cut)."""
    first, rest, cut = _fit(turns, topic)
    if not cut or not rest:
        return first
    head = {**rest[0], "content": CUT.format(count=cut, topic=topic) + rest[0]["content"]}
    return [*first, head, *rest[1:]]


def build(
    account: Account,
    task: list[dict],
    timezone: str,
    household: str,
    now: dt.datetime | None = None,
    topic: int = 0,
    model: str = "",
    fresh: bool = False,
) -> list[dict]:
    """`topic`: the topic the run works in: only its turns are shown (SPEC §4.1). `fresh`: none (a wakeup starts
    fresh, from its schedule alone; 2026-12-01, the person's call)."""
    conv = {} if fresh else account.load_context()
    turns = topic_turns(conv.get("turns", []), topic) if conv else []
    head = [
        {"role": "system", "content": system_prompt(model)},
        {"role": "user", "content": context_block(account, timezone, household, now)},
        {"role": "assistant", "content": "Understood."},
    ]
    shown = [m for i, t in enumerate(turns) for m in shown_turn(t, i)]
    notes = topic_notes(conv, topic) if conv else ""
    return head + shown + with_notes([strip(m) for m in task], notes)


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
    """What the model was given at a request's start, for its Details (SPEC §7.4 "Details"), each part labelled so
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

# The prompt bar's parts (SPEC §7.4 "The prompt bar"), in its order, from Details' sections.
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
    return [[k, round(est[k] * scale)] for k in PARTS if round(est[k] * scale) > 0]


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
    """What an earlier request changed, after its answer (SPEC §4 "What a request did"): a turn kept before its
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


def _calls(turn: dict, n: int) -> list[list[dict]]:
    """An earlier request's tool-calling model calls as chat messages (SPEC §4 "Request details"): each an assistant
    message with its calls, its thinking as its text, then one tool message per call: "[result not kept]", with
    the error and what it changed. Model calls without tool calls (the answer, a draft sent back) aren't in it."""
    groups: list[list[dict]] = []
    pending: list[dict] = []  # the tool messages of the latest group, in call order
    for k, step in enumerate(s for s in turn.get("steps") or [] if isinstance(s, dict)):
        if step.get("kind") == "model" and step.get("calls"):
            ids = [f"h{n}s{k}c{c}" for c in range(len(step["calls"]))]
            words = "\n\n".join(_cut(step.get(f)) for f in ("reasoning", "text") if step.get(f))
            pending = [{"role": "tool", "tool_call_id": i, "content": "[result not kept]"} for i in ids]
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
            m = pending.pop(0)
            lines = [f"failed: {_cut(step['error'])}"] if step.get("error") else []
            lines += [f"did: {d}" for d in step.get("did") or []]
            if lines:
                m["content"] = "[result not kept]\n" + markers.neutralise("\n".join(lines))
    kept, size, full = [], 0, False
    for g in reversed(groups):
        cost = len(json.dumps(g, ensure_ascii=False))
        full = full or bool(kept and size + cost > DETAILS_CHARS)
        # A group with a note stays whatever the size: the notes are what the task kept of its pages (bounded,
        # tools/notes.py), so a request continued after the step limit or Stop still has them.
        if full and not any(c["function"]["name"] == task_notes.NAME for c in g[0]["tool_calls"]):
            continue
        kept.insert(0, g)
        size += cost
    if len(kept) < len(groups):
        first = kept[0][1]
        first["content"] = f"[{len(groups) - len(kept)} earlier steps of this request not shown]\n" + first["content"]
    return kept


def shown_turn(turn: dict, n: int) -> list[dict]:
    """One kept turn as later requests see it. An answer comes after its request's tool calls, the way the model
    made them, and alone in its own message: a "[sha's record …]" block written after the answer, in its message,
    was copied by the model into an answer the person saw (2026-11-29). Without the calls an answer has no trace of
    where it came from: asked "how did you find that out?" about a date found in an email, the model said it had
    made it up (2026-11-29). A turn kept before its steps were shows its record (`did_note`)."""
    if turn["role"] != "assistant":
        return [{"role": turn["role"], "content": turn["content"]}]
    if not turn.get("steps"):
        return [{"role": "assistant", "content": turn["content"] + did_note(turn.get("record"))}]
    return [m for g in _calls(turn, n) for m in g] + [{"role": "assistant", "content": turn["content"]}]


def cost(turns: list[dict]) -> int:
    """The kept turns' tokens as the model reads them, their tool calls included."""
    return estimate([m for i, t in enumerate(turns) for m in shown_turn(t, i)])


def pace(task: list[dict], state, window: int, prompt: int) -> bool:
    """Before a model call: cut older pages in the stored task, or say they're cut next (SPEC §4 "Tasks are
    episodes"). `state`: the run's TaskState; `prompt`: the tokens of the whole request as built now, tool
    definitions included. Returns whether `task` changed.

    Past TASK_SHARE of the window, every page and screenshot but the newest KEEP_PAGES becomes a stub, once, in the
    task itself: later pages stay whole and nothing earlier changes until the task crosses again, so between
    crossings the prompt only grows at its end. Re-stubbing the whole task every step slid the kept window with
    each new page, and the middle of the prompt changed every step; a model whose cache rolls back only to
    message starts read 12-20k tokens again each step. Stubbing just enough of the oldest did the same (~75k
    tokens a step on evri.com).

    A crossing waits until the model has had one call with the notice (NOTICE, past NOTICE_SHARE), so it can note
    what it needs first; not when that call wouldn't fit the window with its reply. One notice per crossing; a
    pass takes the notice out with the pages it cuts, so the task holds at most one."""
    whole = sum(m.get("_kind") in PAGES for m in task)
    size = estimate(task)
    changed = False
    if size > window * TASK_SHARE and whole > KEEP_PAGES and (state.notice_read or prompt + REPLY_TOKENS > window):
        stub_pages(task)
        state.noticed = state.notice_read = False
        state.stub_passes += 1
        size, whole, changed = estimate(task), KEEP_PAGES, True
    if not state.noticed and whole and size > window * NOTICE_SHARE:
        task.append({"role": "user", "content": NOTICE, "_kind": "notice"})
        state.noticed = changed = True
    return changed


def stub_pages(task: list[dict]) -> None:
    """In place: every page result and screenshot but the newest KEEP_PAGES becomes a one-line stub, and the
    notice goes. Notes (`note` calls) and everything else stay."""
    pages = [i for i, m in enumerate(task) if m.get("_kind") in PAGES]
    for i in pages[: max(0, len(pages) - KEEP_PAGES)]:
        m = task[i]
        if m.get("_kind") == "image":
            task[i] = {"role": "user", "content": "[an earlier screenshot, no longer shown]", "_kind": "stub"}
        else:
            first = (m.get("content") or "").splitlines()[:3]
            stub = STUB + " ".join(first)[:200]
            if m.get("_skill"):  # the skill added with it stays (SPEC §3.5 "Skills")
                stub += "\n\n" + m["_skill"]
            task[i] = {**m, "content": stub, "_kind": "stub"}
    task[:] = [m for m in task if m.get("_kind") != "notice"]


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
) -> dict:
    """One exchange in topic `topic`. `record`: what the request changed (SPEC §4 "What a request did"); `steps`:
    its model calls and tool calls (§4 "Request details"); both shown with the answer to later requests in the
    topic."""
    conv = account.load_context()
    now = time.time()
    stamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    conv["turns"].extend(
        [
            {"role": "user", "content": user_text, "ts": stamp, "t": now, "topic": topic},
            {
                "role": "assistant",
                "content": answer,
                "ts": stamp,
                "t": now,
                "topic": topic,
                **({"record": record[-MAX_RECORD:]} if record else {}),
                **({"steps": steps} if steps else {}),
            },
        ]
    )
    live = {e["n"] for e in topics.active(account)} | {topic}
    conv["turns"] = [t for t in conv["turns"] if t.get("topic") in live or turn_time(t) >= now - KEEP_TURNS]
    account.save_context(conv)
    return conv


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
