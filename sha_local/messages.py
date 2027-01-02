# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Every text sha sends on its own (not written by the model). One place, so wording changes are one edit."""

import asyncio
import re

STOPPED = "Stopped."
NOTHING_TO_STOP = "Nothing is running."

# Why a run didn't complete: one text, kept with the run and said in its topic (`not_done`), in a
# check's message (`check_failed`) and to the run above a sub-task
MODEL_DOWN = "the model isn't running"
MODEL_FAILED = "the local model couldn't load on this computer. Lower Requests at once in Settings"
TOO_LONG = "this topic is full for this model. Compress it to continue"
VOICE_FULL = "this topic is full. sha shortens it now. Say it again in a minute"
TOO_LARGE = "this topic is too large to compress. Start a new topic"
NO_GIST = "the model gave no gist"
NOT_FULL = "This topic is not full."
TOPIC_BUSY = "This topic is working."
ITEM_TOO_LONG = "the work on this item grew too large for the model"
STEP_LIMIT = "it ran out of steps"
STALLED = "it repeated its steps"
FAILED = "something went wrong on this computer"
STOPPED_BY_USER = "the user stopped it"
RESTARTED = "sha restarted"  # a run left on a topic by a process that ended
COMPRESSED = "sha shortened what it keeps in mind of this topic"


def not_done(why: str) -> str:
    """A run that didn't complete, as its topic says it."""
    return f"This didn't finish: {why}."


def remote_failed(provider: str, status: int | str | None) -> str:
    known = {
        None: f"{provider} can't be reached",
        "unverified": f"{provider} couldn't be verified",
        0: f"no {provider} API key. Add it in Settings",
        401: f"{provider} refused the API key. Check it in Settings",
        402: f"the {provider} account has no credit",
        429: f"{provider} is limiting requests. Try again later",
    }
    if status in known:
        return known[status]
    return f"{provider} is down" if status >= 500 else f"{provider} refused the request (HTTP {status})"


RESTARTING = (
    "sha is restarting on your computer, so anything I was working on has stopped. Give it a minute, then ask again."
)
# Wrong-version mode stopped a request: kept in its topic, read once the releases match again.
WRONG_VERSION = (
    "sha on the computer and its gateway were on different releases, so this stopped. Ask again once they match."
)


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

# What sha writes for someone else is signed, in code: on the card, so the person sees it. One
# signature per medium, and one way to tell it's already there.
SIGNATURES = {
    "email": "Written by sha\n- {name}'s Private AI Assistant",
    # A message on a site: plain (WhatsApp's italics showed as underscores elsewhere)
    "chat": "(Written by sha, {name}'s Private AI Assistant)",
    "event": "Created by sha (A Private AI Assistant)",  # read by guests too: no one's name
}
SEPARATORS = {"email": "\n\n", "chat": "\n", "event": "\n\n"}
# A line that opens with it, punctuation aside: an older chat signature opens with "(_Written".
ALREADY_SIGNED = re.compile(r"^[^a-z0-9]*(?:written|created) by sha\b", re.I | re.M)


def signature(name: str, medium: str = "email") -> str:
    return SIGNATURES[medium].format(name=name)


def signed(text: str, name: str = "", medium: str = "email") -> str:
    """Text for someone else, ending with the signature (never twice: one on its last lines counts)."""
    text = text.strip()
    ending = text.splitlines()[-len(SIGNATURES[medium].splitlines()) :]
    if ALREADY_SIGNED.search("\n".join(ending)):
        return text
    return f"{text}{SEPARATORS[medium]}{signature(name, medium)}".strip()


# A tool the model starts using, as a grey line in the chat. None: not shown (the time,
# a message it sends mid-task, which shows itself).
TOOL_LABELS = {
    "web_search": "web search",
    "skill_read": "skill",
    "create_scheduled_topic": "schedule",
    "topic_next_check": "schedule",
    "show_image": "image",
    "web_hand_to_user": "hand-over",
    "current_time": None,
    "message_user": None,
}
TOOL_GROUPS = (
    ("web_", "browser"),
    ("email_", "email"),
    ("calendar_", "calendar"),
    ("topic_", "topics"),
    ("whatsapp_", "WhatsApp"),
)


def tool_label(name: str) -> str | None:
    if name in TOOL_LABELS:
        return TOOL_LABELS[name]
    return next((label for prefix, label in TOOL_GROUPS if name.startswith(prefix)), name.replace("_", " "))


# What every tool call did, as the person reads it in the chat: one line per call,
# from the call itself, never the model's words. A call that changed something says it in its own words (its
# `did`); the others say what they looked at. Email and calendar reads never show what they found.
def _host(url: str) -> str:
    rest = str(url).split("://", 1)[-1]
    return rest[:80] + ("…" if len(rest) > 80 else "")


def _incognito(args: dict) -> str:
    return " in incognito" if args.get("incognito") is True else ""


def _brief(text: str, limit: int = 80) -> str:
    """An instruction's first words, on one line; a list's, one after another."""
    text = " ".join(("; ".join(map(str, text)) if isinstance(text, list) else str(text)).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _topic(number) -> str:
    """A topic_search's topics, as the line says them."""
    n = str(number or "").strip().lstrip("#")
    return f"topic {n}" if n not in ("", "0") else "your topics"


def skill_line(name: str) -> str:
    """A skill read, by the model or added by sha for a site or tool: its file's name."""
    return f"Read skill {name}.md"


ACT_WORDS = {
    "click": "Clicked on the page",
    "type": "Typed on the page",
    "type_enter": "Typed on the page",
    "select": "Chose on the page",
    "hover": "Pointed at something on the page",
    "press": "Pressed {value}",
    "scroll": "Scrolled the page",
    "back": "Went back a page",
    "wait": "Waited for the page",
    "accept": "Answered the page's pop-up",
    "dismiss": "Closed the page's pop-up",
}
CALL_WORDS = {
    "web_search": lambda a: f"Searched Google for “{a.get('query', '')}”{_incognito(a)}",
    "web_open": lambda a: f"Opened {_host(a.get('url', ''))}{_incognito(a)}",
    "whatsapp_chats": lambda a: "Looked at your WhatsApp chat list",
    "whatsapp_archived_chats": lambda a: "Looked at your archived WhatsApp chats",
    "whatsapp_read": lambda a: (
        f"Read {len(c)} WhatsApp chat{'s' * (len(c) != 1)}"
        if isinstance(c := a.get("chat"), list)
        else f"Read the WhatsApp chat “{c or ''}”"
    ),
    "web_page": lambda a: "Read the page",
    "web_article_text": lambda a: "Read the page's article",
    "web_find": lambda a: f"Looked for “{a.get('text', '')}” on the page",
    "web_act": lambda a: ACT_WORDS.get(a.get("action"), "Used the page").format(value=a.get("value") or "a key"),
    "web_fill": lambda a: "Filled in a form",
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
    "topic_read": lambda a: f"Read {_topic(a.get('number'))}",
    "message_user": lambda a: "Sent you a message",
    "knowledge_search": lambda a: f"Searched the knowledge for “{a.get('text', '')}”",
    "topic_rename": lambda a: f"Renamed this topic to “{' '.join(str(a.get('title', '')).split())}”",
    "topic_compress": lambda a: "Compressed this topic",
    "create_scheduled_topic": lambda a: f"Set this topic to check on its own: {a.get('waiting_for', '')}",
    "topic_stop": lambda a: "Stopped this topic checking on its own",
    "topic_pause": lambda a: "Paused this topic until you answer",
    "topic_next_check": lambda a: f"Moved the next check to {a.get('at', '')}",
    "report": lambda a: "Wrote the check's report",
    "web_hand_to_user": lambda a: "Handed you the browser",
    "work": lambda a: f"Worked on the web: {len(a.get('items') or [])} items",
    "work_wait": lambda a: "Waited for the web agents",
    "work_stop": lambda a: f"Stopped {_items(a.get('items'))}",
}


def _items(given) -> str:
    return f"items {', '.join(map(str, given))}" if given else "the web agents"


def checked(title: str) -> str:
    return f"Checked: {_brief(title)}"


def reading(line: str, pieces: int) -> str:
    return f"{line}: reading {pieces} pieces"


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
    "Typed": "Typing",
    "Chose": "Choosing",
    "Filled": "Filling",
    "Answered": "Answering",
    "Closed": "Closing",
    "Sent": "Sending",
    "Checked": "Checking",
    "Renamed": "Renaming",
    "Compressed": "Compressing",
    "Set": "Setting",
    "Stopped": "Stopping",
    "Moved": "Moving",
    "Wrote": "Writing",
    "Handed": "Handing",
    "Used": "Using",
}


def call_start(name: str, args: dict) -> str:
    verb, _, rest = call_line(name, args).partition(" ")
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


def call_line(name: str, args: dict) -> str:
    """The line for a call that didn't change anything (or didn't work)."""
    words = CALL_WORDS.get(name)
    try:
        return words(args) if words else f"Used {tool_label(name) or name.replace('_', ' ')}"
    except Exception:
        return f"Used {tool_label(name) or name.replace('_', ' ')}"


# Why a call didn't work, on its ✗ line's tip: from its result as the model read it,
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


# A wakeup that didn't finish: said once in its topic, and once when it works again
CHECK_FAILED = "This topic's check didn't finish: {why}."
CHECK_AGAIN = " It tries again at its next time."
CHECK_WORKS = "This topic's checks work again."
CHECK_HELD = "This topic's check waits: {why}."


def check_stopped(when: str, restarted: bool = False) -> str:
    """A scheduled run stopped before it ended: said in its topic, with its next planned time."""
    return f"Check stopped{': sha restarted' if restarted else ''}." + (f" Next: {when}." if when else "")


def check_failed(why: str, again: bool) -> str:
    return CHECK_FAILED.format(why=why) + (CHECK_AGAIN if again else "")
