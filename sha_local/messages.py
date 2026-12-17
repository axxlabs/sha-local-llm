# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Every text sha sends on its own (not written by the model). One place, so wording changes are one edit."""

import asyncio
import re

STOPPED = "Stopped."
NOTHING_TO_STOP = "Nothing is running."

# Why a run didn't complete (SPEC §3.3.1): one text, kept with the run and said in its topic (`not_done`), in a
# check's message (`check_failed`) and to the run above a sub-task
MODEL_DOWN = "the model isn't running"
MODEL_FAILED = "the model couldn't load on this computer. Choose another in Settings → Model"
TOO_LONG = "this topic is full for this model. Start a new topic"
SUB_TOO_LONG = "its context is full"
STEP_LIMIT = "it ran out of steps"
TREE_LIMIT = "its sub-tasks used all its steps"  # the tree's budget (SPEC §3.3)
FAILED = "something went wrong on this computer"
NO_REPORT = "it didn't say what it found"  # a wakeup that ended without `report`
NO_RESULT = "it gave no result"  # a sub-task's empty answer
SUB_STOPPED = "the user stopped it"
RESTARTED = "sha restarted"  # a run left on a topic by a process that ended (SPEC §3.3.52)


def not_done(why: str) -> str:
    """A run that didn't complete, as its topic says it."""
    return f"This didn't finish: {why}."


def remote_failed(provider: str, status: int | str | None) -> str:
    known = {
        None: f"{provider} can't be reached",
        "unverified": f"{provider} couldn't be verified",
        0: f"no {provider} API key. Add it in Settings → Model",
        401: f"{provider} refused the API key. Check it in Settings → Model",
        402: f"the {provider} account has no credit",
        429: f"{provider} is limiting requests. Try again later",
    }
    if status in known:
        return known[status]
    return f"{provider} is down" if status >= 500 else f"{provider} refused the request (HTTP {status})"


def load_failed(model: str, back: str) -> str:
    """A model tried from Settings → Model didn't load (SPEC §3.2); the app says the same in its own words."""
    return f"{model} couldn't load on this computer. Back on {back}."


RESTARTING = (
    "sha is restarting on your computer, so anything I was working on has stopped. Give it a minute, then ask again."
)
# Wrong-version mode stopped a request (SPEC §3.9): kept in its topic, read once the releases match again.
WRONG_VERSION = (
    "sha on the computer and its gateway were on different releases, so this stopped. Ask again once they match."
)

NOT_EDITABLE = "Cards can't be edited now, so that one was declined. Update the app, and tell me what to change."

HELP = """**sha** is a truly private personal assistant, and it runs on your own computer. Ask me anything: \
I look things up, read web pages, book things on websites (you sign in yourself in Browser, in the ⋯ menu, and I \
never see your password), search and write your email (once it's connected), keep checking on things \
for you in the background (a reply, a delivery, a price, or something to do at a time), and remember what matters \
about you.

Before anything leaves this computer with your words or data in it (typing into a website, an email), I'll show \
it to you with buttons: **Approve** or **Decline**.

Say **stop** to cancel what I'm doing. The sites my browser keeps and your background tasks are in the app's \
Settings and Tasks.

Source: {source}"""

# What sha writes for someone else is signed, in code (SPEC §3.4): on the card, so the person sees it. One
# signature per medium, and one way to tell it's already there.
SIGNATURES = {
    "email": "Written by sha\n- {name}'s Private AI Assistant",
    # A message on a site: plain (WhatsApp's italics showed as underscores elsewhere)
    "chat": "(Written by sha, {name}'s Private AI Assistant)",
    "event": "Created by sha (A Private AI Assistant)",  # read by guests too: no one's name
}
SEPARATORS = {"email": "\n\n", "chat": "\n", "event": "\n\n"}
# Not \b at the start: an older chat signature opens with "(_Written", and "_" is a word character.
ALREADY_SIGNED = re.compile(r"(?<![a-z])(?:written|created) by sha\b", re.I)


def signature(name: str, medium: str = "email") -> str:
    return SIGNATURES[medium].format(name=name)


def signed(text: str, name: str = "", medium: str = "email") -> str:
    """Text for someone else, ending with the signature (never twice)."""
    text = text.strip()
    if ALREADY_SIGNED.search(text):
        return text
    return f"{text}{SEPARATORS[medium]}{signature(name, medium)}".strip()


# A tool the model starts using, as a grey line in the chat (SPEC §7.4.37-39). None: not shown (the time,
# a message it sends mid-task, which shows itself).
TOOL_LABELS = {
    "web_search": "web search",
    "fetch_url": "web page",
    "skill_read": "skill",
    "create_scheduled_topic": "schedule",
    "topic_next_check": "schedule",
    "show_image": "image",
    "browser_hand_to_the_user": "hand-over",
    "current_time": None,
    "message_user": None,
    "for_each": "each item in turn",
    "web": "online",
    "private_read": "accounts",
    "private_write": "accounts",
    "delegate": "sub-task",
}
TOOL_GROUPS = (
    ("browser_", "browser"),
    ("email_", "email"),
    ("calendar_", "calendar"),
    ("topic_", "topics"),
    ("whatsapp_", "WhatsApp"),
)


def tool_label(name: str) -> str | None:
    if name in TOOL_LABELS:
        return TOOL_LABELS[name]
    return next((label for prefix, label in TOOL_GROUPS if name.startswith(prefix)), name.replace("_", " "))


# What every tool call did, as the person reads it in the chat (SPEC §7.4.34-36): one line per call,
# from the call itself, never the model's words. A call that changed something says it in its own words (its
# `did`); the others say what they looked at. Email and calendar reads never show what they found.
def _host(url: str) -> str:
    rest = str(url).split("://", 1)[-1]
    return rest[:80] + ("…" if len(rest) > 80 else "")


def _brief(text: str, limit: int = 80) -> str:
    """An instruction's first words, on one line; a list's, one after another."""
    text = " ".join(("; ".join(map(str, text)) if isinstance(text, list) else str(text)).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _topic(number) -> str:
    """A topic_search's topics, as the line says them."""
    n = str(number or "").strip().lstrip("#")
    return f"topic {n}" if n not in ("", "0") else "your topics"


def skill_line(name: str) -> str:
    """A skill read, by the model or added by sha for a site or tool (SPEC §3.5.8-11): its file's name."""
    return f"Read skill {name}.md"


CALL_WORDS = {
    "web_search": lambda a: f"Searched Google for “{a.get('query', '')}”",
    "fetch_url": lambda a: f"Read {_host(a.get('url', ''))}",
    "browser_navigate": lambda a: f"Opened {_host(a.get('url', ''))}",
    "whatsapp_chats": lambda a: "Looked at your WhatsApp chat list",
    "whatsapp_archived_chats": lambda a: "Looked at your archived WhatsApp chats",
    "whatsapp_read": lambda a: (
        f"Read {len(c)} WhatsApp chat{'s' * (len(c) != 1)}"
        if isinstance(c := a.get("chat"), list)
        else f"Read the WhatsApp chat “{c or ''}”"
    ),
    "browser_navigate_back": lambda a: "Went back a page",
    "browser_snapshot": lambda a: "Read the page",
    "browser_read_more": lambda a: "Read more of the page",
    "browser_take_screenshot": lambda a: "Looked at the page",
    "browser_wait_for": lambda a: "Waited for the page",
    "browser_hover": lambda a: "Pointed at something on the page",
    "browser_mouse_wheel": lambda a: "Scrolled the page",
    "browser_mouse_click_xy": lambda a: "Clicked on the page",
    "browser_press_key": lambda a: f"Pressed {a.get('key', 'a key')}",
    "show_image": lambda a: f"Sent you an image from {_host(a.get('url', ''))}",
    "email_search": lambda a: "Searched your email",
    "email_read": lambda a: "Read an email",
    "email_thread": lambda a: "Read an email conversation",
    "email_attachment": lambda a: f"Opened the attachment “{a.get('name', '')}”",
    "email_drafts": lambda a: "Looked at your drafts",
    "email_labels": lambda a: "Looked at your email labels",
    "calendar_list": lambda a: "Looked at your calendar",
    "current_time": lambda a: "Checked the time",
    "computer_state": lambda a: "Checked the computer",
    "skill_read": lambda a: skill_line(str(a.get("name", "")).strip().lower()),
    "topic_search": lambda a: f"Searched {_topic(a.get('number'))} for “{a.get('text', '')}”",
    "message_user": lambda a: "Sent you a message",
    "knowledge_search": lambda a: f"Searched the knowledge for “{a.get('text', '')}”",
    "topic_rename": lambda a: f"Renamed this topic to “{' '.join(str(a.get('title', '')).split())}”",
    "create_scheduled_topic": lambda a: f"Set this topic to check on its own: {a.get('waiting_for', '')}",
    "topic_stop": lambda a: "Stopped this topic checking on its own",
    "topic_next_check": lambda a: f"Moved the next check to {a.get('at', '')}",
    "report": lambda a: "Wrote the check's report",
    "browser_hand_to_the_user": lambda a: "Handed you the browser",
    "for_each": lambda a: f"Worked through {len(a.get('items') or [])} items, one at a time",
    "web": lambda a: f"Did online: {_brief(a.get('mission', ''))}",
    "private_read": lambda a: f"Read from your accounts: {_brief(a.get('mission', ''))}",
    "private_write": lambda a: f"Did in your accounts: {_brief(a.get('mission', ''))}",
    "delegate": lambda a: f"Did a sub-task: {_brief(a.get('mission', ''))}",
}


def each_start(of: int, word: str, width: int) -> str:
    """A `for_each` line, or a list of missions' (`word`), as its items start: all an app from before shows of it."""
    return f"Working through {of} {word}s, " + ("one at a time" if width == 1 else f"{width} at a time")


def each_one(n: int, of: int, word: str, item: str) -> str:
    return f"{word.capitalize()} {n} of {of}: {_brief(item)}"


def each_done(of: int, width: int) -> str:
    return f"Worked through {of} items, {width} at a time"


def each_progress(n: int, of: int, word: str) -> str:
    """A `for_each` line while its items run (SPEC §7.4.34-36)."""
    return f"Working through {of} {word}s: {word} {n} of {of}"


def each_stopped(done: int, of: int, word: str) -> str:
    """A `for_each` line when the request ended before its items did."""
    return f"Stopped after {done} of {of} {word}s"


def agent_start(name: str, mission: str) -> str:
    """An agent's line as it starts: its steps' lines go under it."""
    return f"{AGENT_WORKING[name]}: {_brief(mission)}"


AGENT_WORKING = {
    "web": "Working online",
    "private_read": "Reading your accounts",
    "private_write": "Changing your accounts",
    "delegate": "Working on a sub-task",
}
AGENT_STOPPED = {
    "web": "Online work stopped",
    "private_read": "Accounts reading stopped",
    "private_write": "Accounts changes stopped",
    "delegate": "Sub-task stopped",
}


ONGOING = {
    "Searched": "Searching",
    "Read": "Reading",
    "Opened": "Opening",
    "Looked": "Looking",
    "Went": "Going",
    "Waited": "Waiting",
    "Pointed": "Pointing",
    "Scrolled": "Scrolling",
    "Clicked": "Clicking",
    "Pressed": "Pressing",
    "Sent": "Sending",
    "Checked": "Checking",
    "Renamed": "Renaming",
    "Set": "Setting",
    "Stopped": "Stopping",
    "Moved": "Moving",
    "Wrote": "Writing",
    "Handed": "Handing",
    "Used": "Using",
}
SUB_TASK_TOOLS = ("for_each", *AGENT_WORKING)


def call_start(name: str, args: dict) -> str:
    """A call's line while it runs: its words with the verb in "-ing"; a sub-task's, its own start."""
    if name in AGENT_WORKING:
        return agent_start(name, args.get("mission", ""))
    if name == "for_each":
        items = args.get("items")
        return each_start(len(items) if isinstance(items, list) else 0, "item", 1)
    verb, _, rest = call_line(name, args, False).partition(" ")
    return f"{ONGOING.get(verb, verb)} {rest}"


THINKING = "Thinking"
THINKING_SHOWN_AFTER = 10  # seconds of one model call before it gets a line


def thought(seconds: float) -> str:
    """A model call's line at its end: the whole call, from its start on its seat to its reply."""
    m, s = divmod(round(seconds), 60)
    return f"Thought for {f'{m} min {s} s' if m else f'{s} s'}"


def cut_short(e: BaseException) -> str:
    """Why a line ended before its call did: the person's Stop, else the run's end (the model down, a restart)."""
    return "Stopped" if isinstance(e, asyncio.CancelledError) else "Didn't finish"


def call_line(name: str, args: dict, failed: bool) -> str:
    """The line for a call that didn't change anything (or didn't work)."""
    words = CALL_WORDS.get(name)
    try:
        line = words(args) if words else f"Used {tool_label(name) or name.replace('_', ' ')}"
    except Exception:
        line = f"Used {tool_label(name) or name.replace('_', ' ')}"
    return line + (" (didn't work)" if failed else "")


# Why a call didn't work, on its ✗ line's tip (SPEC §6.5.34, §7.4.122-124): from its result as the model read it,
# in one short line.
MAX_WHY = 80
DECLINED = "Declined"
_HTTP = re.compile(r"\bHTTP (\d{3})\b")
_TIMEOUT = re.compile(r"\btimed out\b|\btimeout\b|TimeoutError", re.I)


def failure_why(text: str, why: str = "") -> str:
    """The reason a failed call shows: the tool's own (`ToolResult.why`: a block, a declined card), else an HTTP
    status, a timeout, or the first sentence of its result; cut at MAX_WHY characters."""
    if not why:
        if m := _HTTP.search(text):
            why = f"HTTP {m.group(1)}"
        elif _TIMEOUT.search(text):
            why = "Timed out"
        else:
            first = text.strip().split("\n", 1)[0]
            why = re.split(r"(?<=[.!?])\s", first, maxsplit=1)[0].rstrip(".")
    why = " ".join(why.split())
    return why if len(why) <= MAX_WHY else why[: MAX_WHY - 1].rstrip() + "…"


# A wakeup that didn't finish (SPEC §4.1.20-22): said once in its topic, and once when it works again
CHECK_FAILED = "This topic's check didn't finish: {why}."
CHECK_AGAIN = " It tries again at its next time."
CHECK_WORKS = "This topic's checks work again."


def check_stopped(when: str, restarted: bool = False) -> str:
    """A scheduled run stopped before it ended (SPEC §4.1.20): said in its topic, with its next planned time."""
    return f"Check stopped{': sha restarted' if restarted else ''}." + (f" Next: {when}." if when else "")


def check_failed(why: str, again: bool) -> str:
    return CHECK_FAILED.format(why=why) + (CHECK_AGAIN if again else "")
