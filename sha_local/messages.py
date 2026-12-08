# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""Every text sha sends on its own (not written by the model). One place, so wording changes are one edit."""

import re

STOPPED = "Stopped."
NOTHING_TO_STOP = "Nothing is running."
MODEL_DOWN = "My language model isn't running right now, so I can't answer. Try again in a minute."
MODEL_FAILED = "My language model couldn't load on this computer. Choose another in Settings → Model."
# The prompt outgrew the model's window and nothing more could be cut from it (SPEC §3.3): not "model down"
TOO_LONG = "This is more than my model can hold at once. Ask for less, or start a new topic."


def load_failed(model: str, back: str) -> str:
    """A model tried from Settings → Model didn't load (SPEC §3.2); the app says the same in its own words."""
    return f"{model} couldn't load on this computer. Back on {back}."


FAILED = "Something went wrong while working on that, sorry. I've noted the error on the computer."
RESTARTING = (
    "sha is restarting on your computer, so anything I was working on has stopped. Give it a minute, then ask again."
)
# Wrong-version mode stopped a request (SPEC §3.9): kept in its topic, read once the releases match again.
WRONG_VERSION = (
    "sha on the computer and its gateway were on different releases, so this stopped. Ask again once they match."
)
TOO_MANY_STEPS = "I couldn't finish that within my step limit."
RUN_LOST = "This didn't finish: sha restarted."  # a run left on a topic by a process that ended (SPEC §3.3)
TREE_LIMIT = "I couldn't finish that: its sub-tasks used all the steps it had."  # the tree's budget (SPEC §3.3)

# Quick replies (SPEC §7.4.30-33): the model ends an answer with the replies the person may want to tap,
# one per line in <replies>…</replies>; the app shows them as buttons and a tap sends that text.
REPLIES = re.compile(r"<replies>(.*?)(?:</replies>|$)", re.I | re.S)
MAX_REPLIES = 4
MAX_REPLY = 60  # characters


def split_replies(text: str) -> tuple[str, list[str]]:
    """A message without its <replies> block (an unclosed one, cut short, too), and the replies it listed: a few
    short lines, bullets and numbers taken off, each once."""
    replies: list[str] = []
    for block in REPLIES.findall(text):
        for line in block.splitlines():
            line = re.sub(r"^\s*(?:[-*•]|\d+[.)])\s*", "", line).strip().strip('"“”').strip()
            if line and len(line) <= MAX_REPLY and line.lower() not in {r.lower() for r in replies}:
                replies.append(line)
    return REPLIES.sub("", text).rstrip(), replies[:MAX_REPLIES]


# Said in a topic when more of it left the model's view (SPEC §4.1.29-34).
CUT_NOTE = "Older messages here are out of sha's view now; it reads them again when it needs to."

EDIT_UNCLEAR = "I couldn't use those values. Check the card and tap Approve or Decline again."

HELP = """**sha** is a truly private personal assistant, and it runs on your own computer. Ask me anything: \
I look things up, read web pages, book things on websites (signing in when you want: you type your password on \
a card, and I never see it), search and write your email (once it's connected), keep checking on things \
for you in the background (a reply, a delivery, a price, or something to do at a time), and remember what matters \
about you.

Before anything leaves this computer with your words or data in it (typing into a website, an email) and before \
I save something about you, I'll show it to you with buttons: **Approve**, **Edit** or **Decline**.

Say **stop** to cancel what I'm doing. What I remember about you, the sites my browser keeps and your background \
tasks are in the app's Settings and Tasks.

Open source (AGPL-3.0): {source}"""

# What sha writes for someone else is signed, in code (SPEC §3.4): on the card, so the person sees it and can
# change it. One signature per medium, and one way to tell it's already there.
SIGNATURES = {
    "email": "Written by sha\n- {name}'s Private AI Assistant",
    # A message on a site: plain (WhatsApp's italics showed as underscores elsewhere)
    "chat": "(Written by sha, {name}'s Private AI Assistant)",
    "typed": "(Written by sha, {name}'s Private AI Assistant)",
    "event": "Created by sha (A Private AI Assistant)",  # read by guests too: no one's name
}
# "chat": a message pasted whole and sent by the site's Send button (tools/chat_send.py), so the signature goes on
# its own line. "typed": a message box typed key by key, where a new line is Enter and sends the text early
# (2026-12-04), so the signature follows a space.
SEPARATORS = {"email": "\n\n", "chat": "\n", "typed": " ", "event": "\n\n"}
# Not \b at the start: an older chat signature opens with "(_Written", and "_" is a word character.
ALREADY_SIGNED = re.compile(r"(?<![a-z])(?:written|created) by sha\b", re.I)


def signature(name: str, medium: str = "email") -> str:
    return SIGNATURES[medium].format(name=name)


def signed(text: str, name: str = "", medium: str = "email", limit: int | None = None) -> str:
    """Text for someone else, ending with the signature (never twice), within `limit` characters with the
    signature kept whole."""
    text = text.strip()
    if ALREADY_SIGNED.search(text):
        return text[:limit] if limit else text
    sig, sep = signature(name, medium), SEPARATORS[medium]
    if limit:
        text = text[: max(0, limit - len(sig) - len(sep))]
    return f"{text}{sep}{sig}".strip()


# A tool the model starts using, as a grey line in the chat (SPEC §7.4.37-39). None: not shown (the time,
# a message it sends mid-task, which shows itself).
TOOL_LABELS = {
    "web_search": "web search",
    "fetch_url": "web page",
    "conversation_search": "conversation history",
    "skill_read": "skill",
    "topic_read": "earlier topic",
    "create_scheduled_topic": "schedule",
    "topic_next_check": "schedule",
    "show_screenshot": "screenshot",
    "show_image": "image",
    "browser_login": "sign-in",
    "browser_human_check": "human check",
    "current_time": None,
    "message_user": None,
    "result_read": "earlier results",
    "for_each": "each item in turn",
    "delegate": "sub-task",
}
TOOL_GROUPS = (
    ("browser_", "browser"),
    ("email_", "email"),
    ("calendar_", "calendar"),
    ("memory_", "memory"),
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
    """An instruction's first words, on one line."""
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def skill_line(name: str) -> str:
    """A skill read, by the model or added by sha for a site or tool (SPEC §3.5.8-11): its file's name."""
    return f"Read skill {name}.md"


CALL_WORDS = {
    "web_search": lambda a: f"Searched Google for “{a.get('query', '')}”",
    "fetch_url": lambda a: f"Read {_host(a.get('url', ''))}",
    "browser_navigate": lambda a: f"Opened {_host(a.get('url', ''))}",
    "whatsapp_read": lambda a: f"Read the WhatsApp chat “{a.get('chat', '')}”",
    "browser_navigate_back": lambda a: "Went back a page",
    "browser_snapshot": lambda a: "Read the page",
    "browser_read_more": lambda a: "Read more of the page",
    "browser_take_screenshot": lambda a: "Looked at the page",
    "browser_find": lambda a: f"Looked for “{a.get('text', '')}” on the page",
    "browser_wait_for": lambda a: "Waited for the page",
    "browser_tabs": lambda a: "Looked at the browser's tabs",
    "browser_hover": lambda a: "Pointed at something on the page",
    "browser_mouse_wheel": lambda a: "Scrolled the page",
    "browser_mouse_click_xy": lambda a: "Clicked on the page",
    "browser_press_key": lambda a: f"Pressed {a.get('key', 'a key')}",
    "show_screenshot": lambda a: "Sent you a screenshot",
    "show_image": lambda a: f"Sent you an image from {_host(a.get('url', ''))}",
    "email_search": lambda a: "Searched your email",
    "email_read": lambda a: "Read an email",
    "calendar_list": lambda a: "Looked at your calendar",
    "conversation_search": lambda a: f"Searched our earlier conversation for “{a.get('query', '')}”",
    "current_time": lambda a: "Checked the time",
    "skill_read": lambda a: skill_line(str(a.get("name", "")).strip().lower()),
    "topic_read": lambda a: f"Read topic {str(a.get('number', '')).strip().lstrip('#')}",
    "message_user": lambda a: "Sent you a message",
    "topic_rename": lambda a: f"Renamed this topic to “{' '.join(str(a.get('title', '')).split())}”",
    "create_scheduled_topic": lambda a: f"Set this topic to check on its own: {a.get('waiting_for', '')}",
    "topic_stop": lambda a: "Stopped this topic checking on its own",
    "topic_next_check": lambda a: f"Moved the next check to {a.get('at', '')}",
    "report": lambda a: "Wrote the check's report",
    "browser_login": lambda a: "Signed in",
    "browser_human_check": lambda a: "Asked you to do a human check",
    "result_read": lambda a: f"Read result {str(a.get('id', '')).strip()} again",
    "for_each": lambda a: f"Worked through {len(a.get('items') or [])} items, one at a time",
    "delegate": lambda a: f"Did a sub-task: {_brief(a.get('instruction', ''))}",
}


def each_start(of: int) -> str:
    """A `for_each` line as its items start: all an app from before shows of it."""
    return f"Working through {of} items, one at a time"


def each_progress(n: int, of: int) -> str:
    """A `for_each` line while its items run (SPEC §7.4.34-36)."""
    return f"Working through {of} items: item {n} of {of}"


def each_stopped(done: int, of: int) -> str:
    """A `for_each` line when the request ended before its items did."""
    return f"Stopped after {done} of {of} items"


def delegate_start(instruction: str) -> str:
    """A `delegate` line as its sub-task starts: its steps' lines go under it."""
    return f"Working on a sub-task: {_brief(instruction)}"


DELEGATE_STOPPED = "Sub-task stopped"  # a `delegate` line when the request ended, or the person wrote, before it did


def call_line(name: str, args: dict, failed: bool) -> str:
    """The line for a call that didn't change anything (or didn't work)."""
    words = CALL_WORDS.get(name)
    try:
        line = words(args) if words else f"Used {tool_label(name) or name.replace('_', ' ')}"
    except Exception:
        line = f"Used {tool_label(name) or name.replace('_', ' ')}"
    return line + (" (didn't work)" if failed else "")


# Why a call didn't work, on its ✗ line's tip (SPEC §6.5.34, §7.4.122-124): from its result as the model read it
# (secrets already taken out), in one short line.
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


CHECK_WHY = {
    "model_down": "the model wasn't running",
    "model_failed": "the model didn't load",
    "too_long": "it didn't fit the model's window",
    "step_limit": "it ran out of steps",
    "tree_limit": "its sub-tasks used all its steps",
    "no_report": "it didn't say what it found",
}


def check_failed(reason: str, again: bool) -> str:
    why = CHECK_WHY.get(reason, "something went wrong on this computer")
    return CHECK_FAILED.format(why=why) + (CHECK_AGAIN if again else "")
